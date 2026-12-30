import os
import sqlite3
import aiosqlite
from pathlib import Path
import config

def get_db():
    db_path = Path(config.DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return aiosqlite.connect(str(db_path), timeout=10.0)

async def init_db():
    db_file = Path(config.DB_PATH)
    db_dir = db_file.parent
    db_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db_dir, 0o700)
    except Exception:
        pass
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA busy_timeout = 5000")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email_address TEXT NOT NULL UNIQUE,
                imap_server TEXT NOT NULL,
                imap_port INTEGER NOT NULL DEFAULT 993,
                smtp_server TEXT NOT NULL,
                smtp_port INTEGER NOT NULL DEFAULT 587,
                app_password TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                check_interval_seconds INTEGER NOT NULL DEFAULT 60,
                mode TEXT NOT NULL DEFAULT 'full',
                ignore_groups INTEGER NOT NULL DEFAULT 1,
                sender_name TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        
        await db.execute("""
            CREATE TABLE IF NOT EXISTS pending_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                message_id TEXT,
                sender TEXT NOT NULL,
                subject TEXT,
                incoming_snippet TEXT,
                gemini_summary TEXT,
                draft_reply TEXT,
                status TEXT CHECK(status IN ('PENDING', 'SENT', 'CANCELLED')) DEFAULT 'PENDING',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS processed_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                message_id TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(account_id, message_id)
            );
        """)

        # --- MIGRATION: relax pending_replies status CHECK (SEEN/SENDING were rejected -> crash) ---
        cur = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='pending_replies'")
        row = await cur.fetchone()
        if row and "'SEEN'" not in (row[0] or ""):
            await db.commit()
            await db.execute("PRAGMA foreign_keys = OFF")
            await db.execute("""
                CREATE TABLE pending_replies_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    message_id TEXT,
                    sender TEXT NOT NULL,
                    subject TEXT,
                    incoming_snippet TEXT,
                    gemini_summary TEXT,
                    draft_reply TEXT,
                    status TEXT CHECK(status IN ('PENDING','SENDING','SENT','CANCELLED','SEEN')) DEFAULT 'PENDING',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("""
                INSERT INTO pending_replies_new (id, account_id, message_id, sender, subject, incoming_snippet,
                                                 gemini_summary, draft_reply, status, created_at)
                SELECT id, account_id, message_id, sender, subject, incoming_snippet,
                       gemini_summary, draft_reply, status, created_at FROM pending_replies
            """)
            await db.execute("DROP TABLE pending_replies")
            await db.execute("ALTER TABLE pending_replies_new RENAME TO pending_replies")
            await db.commit()
            await db.execute("PRAGMA foreign_keys = ON")

        # --- DURABLE INBOX QUEUE: no fetched e-mail can ever be lost ---
        await db.execute("""
            CREATE TABLE IF NOT EXISTS inbox_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                message_id TEXT NOT NULL,
                sender TEXT,
                subject TEXT,
                body TEXT,
                attachments_json TEXT,
                status TEXT DEFAULT 'QUEUED',
                attempts INTEGER DEFAULT 0,
                last_error TEXT,
                pending_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(account_id, message_id)
            );
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_queue_status ON inbox_queue(status)")

        # --- MIGRATIONS FOR V2 (account mode, ignore_groups, queue attachments) ---
        cur_acc = await db.execute("PRAGMA table_info(accounts)")
        acc_cols = {row["name"] for row in await cur_acc.fetchall()}
        if "mode" not in acc_cols:
            await db.execute("ALTER TABLE accounts ADD COLUMN mode TEXT NOT NULL DEFAULT 'full'")
        if "ignore_groups" not in acc_cols:
            await db.execute("ALTER TABLE accounts ADD COLUMN ignore_groups INTEGER NOT NULL DEFAULT 1")
        if "sender_name" not in acc_cols:
            await db.execute("ALTER TABLE accounts ADD COLUMN sender_name TEXT NOT NULL DEFAULT ''")

        cur_q = await db.execute("PRAGMA table_info(inbox_queue)")
        q_cols = {row["name"] for row in await cur_q.fetchall()}
        if "attachments_json" not in q_cols:
            await db.execute("ALTER TABLE inbox_queue ADD COLUMN attachments_json TEXT")

        # Recover rows stuck in SENDING (process died mid-send)
        await db.execute("UPDATE pending_replies SET status='PENDING' WHERE status='SENDING'")

        # Housekeeping: keep tables small forever
        await db.execute("DELETE FROM processed_messages WHERE created_at < datetime('now','-120 days')")
        await db.execute("DELETE FROM inbox_queue WHERE status='DONE' AND created_at < datetime('now','-30 days')")

        # Performance indexes
        await db.execute("CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_replies(status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_pending_account ON pending_replies(account_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_processed_acc_msg ON processed_messages(account_id, message_id)")

        # --- SETTINGS TABLE (In-chat dynamic configuration and multi-provider keys) ---
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        await db.commit()
    try:
        if Path(config.DB_PATH).exists():
            os.chmod(config.DB_PATH, 0o600)
    except Exception:
        pass

async def add_account(email_address: str, imap_server: str, imap_port: int,
                      smtp_server: str, smtp_port: int, app_password: str,
                      check_interval_seconds: int = 60, mode: str = "full",
                      ignore_groups: int = 1, sender_name: str = "") -> int:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            INSERT INTO accounts (email_address, imap_server, imap_port, smtp_server, smtp_port, app_password, check_interval_seconds, mode, ignore_groups, sender_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(email_address) DO UPDATE SET
                imap_server=excluded.imap_server,
                imap_port=excluded.imap_port,
                smtp_server=excluded.smtp_server,
                smtp_port=excluded.smtp_port,
                app_password=excluded.app_password,
                sender_name=CASE WHEN excluded.sender_name != '' THEN excluded.sender_name ELSE accounts.sender_name END,
                is_active=1
        """, (email_address, imap_server, imap_port, smtp_server, smtp_port, app_password, check_interval_seconds, mode, ignore_groups, sender_name.strip()))
        await db.commit()
        return cursor.lastrowid

async def get_accounts(active_only: bool = False):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if active_only:
            cursor = await db.execute("SELECT * FROM accounts WHERE is_active = 1")
        else:
            cursor = await db.execute("SELECT * FROM accounts ORDER BY id ASC")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

async def get_account(account_id: int):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

async def delete_account(account_id: int) -> bool:
    async with get_db() as db:
        cursor = await db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        await db.commit()
        return cursor.rowcount > 0

async def toggle_account(account_id: int, is_active: int) -> bool:
    async with get_db() as db:
        cursor = await db.execute("UPDATE accounts SET is_active = ? WHERE id = ?", (is_active, account_id))
        await db.commit()
        return cursor.rowcount > 0

async def update_account_mode(account_id: int, mode: str) -> bool:
    async with get_db() as db:
        cursor = await db.execute("UPDATE accounts SET mode = ? WHERE id = ?", (mode, account_id))
        await db.commit()
        return cursor.rowcount > 0

async def update_account_ignore_groups(account_id: int, ignore_groups: int) -> bool:
    async with get_db() as db:
        cursor = await db.execute("UPDATE accounts SET ignore_groups = ? WHERE id = ?", (ignore_groups, account_id))
        await db.commit()
        return cursor.rowcount > 0

async def update_account_sender_name(account_id: int, sender_name: str) -> bool:
    async with get_db() as db:
        cursor = await db.execute("UPDATE accounts SET sender_name = ? WHERE id = ?", (sender_name.strip(), account_id))
        await db.commit()
        return cursor.rowcount > 0

async def is_message_processed(account_id: int, message_id: str) -> bool:
    if not message_id:
        return False
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT 1 FROM processed_messages WHERE account_id = ? AND message_id = ?",
            (account_id, message_id)
        )
        return (await cursor.fetchone()) is not None

async def mark_message_processed(account_id: int, message_id: str):
    if not message_id:
        return
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO processed_messages (account_id, message_id) VALUES (?, ?)",
            (account_id, message_id)
        )
        await db.commit()

async def add_pending_reply(account_id: int, message_id: str, sender: str,
                              subject: str, incoming_snippet: str,
                              gemini_summary: str, draft_reply: str) -> int:
    async with get_db() as db:
        cursor = await db.execute("""
            INSERT INTO pending_replies (account_id, message_id, sender, subject, incoming_snippet, gemini_summary, draft_reply, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """, (account_id, message_id, sender, subject, incoming_snippet, gemini_summary, draft_reply))
        await db.commit()
        return cursor.lastrowid

async def get_pending_reply(reply_id: int):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT p.*, a.email_address, a.smtp_server, a.smtp_port, a.imap_server, a.imap_port, a.app_password, a.sender_name
            FROM pending_replies p
            JOIN accounts a ON p.account_id = a.id
            WHERE p.id = ?
        """, (reply_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

async def get_pending_list(limit: int = 10):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT p.*, a.email_address
            FROM pending_replies p
            JOIN accounts a ON p.account_id = a.id
            WHERE p.status = 'PENDING'
            ORDER BY p.id DESC
            LIMIT ?
        """, (limit,))
        return [dict(r) for r in await cursor.fetchall()]

async def get_pending_count() -> int:
    async with get_db() as db:
        cur = await db.execute("SELECT COUNT(*) FROM pending_replies WHERE status = 'PENDING'")
        row = await cur.fetchone()
        return row[0] if row else 0

async def clear_all_pending_replies() -> list[int]:
    """Marks all PENDING replies as SEEN (no reply needed) and returns the list of affected IDs."""
    async with get_db() as db:
        cur = await db.execute("SELECT id FROM pending_replies WHERE status = 'PENDING'")
        rows = await cur.fetchall()
        ids = [r[0] for r in rows]
        if ids:
            await db.execute("UPDATE pending_replies SET status = 'SEEN' WHERE status = 'PENDING'")
            await db.commit()
        return ids

async def restore_pending_replies(reply_ids: list[int]) -> int:
    """Restores previously bulk-cleared SEEN replies back to PENDING."""
    if not reply_ids:
        return 0
    placeholders = ",".join("?" for _ in reply_ids)
    async with get_db() as db:
        cur = await db.execute(
            f"UPDATE pending_replies SET status = 'PENDING' WHERE status = 'SEEN' AND id IN ({placeholders})",
            tuple(reply_ids)
        )
        await db.commit()
        return cur.rowcount

async def get_latest_pending_reply():
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT p.*, a.email_address, a.smtp_server, a.smtp_port, a.imap_server, a.imap_port, a.app_password
            FROM pending_replies p
            JOIN accounts a ON p.account_id = a.id
            WHERE p.status = 'PENDING'
            ORDER BY p.id DESC
            LIMIT 1
        """)
        row = await cursor.fetchone()
        return dict(row) if row else None

async def update_reply_status(reply_id: int, status: str) -> bool:
    async with get_db() as db:
        cursor = await db.execute("UPDATE pending_replies SET status = ? WHERE id = ?", (status, reply_id))
        await db.commit()
        return cursor.rowcount > 0

async def claim_reply_for_send(reply_id: int) -> bool:
    """Atomically PENDING -> SENDING. Returns False if already being sent/sent (prevents double send)."""
    async with get_db() as db:
        cursor = await db.execute(
            "UPDATE pending_replies SET status='SENDING' WHERE id=? AND status='PENDING'", (reply_id,)
        )
        await db.commit()
        return cursor.rowcount > 0

# ---------------- Durable inbox queue ----------------
async def enqueue_incoming(account_id: int, message_id: str, sender: str, subject: str, body: str, attachments_json: str = None) -> bool:
    async with get_db() as db:
        cursor = await db.execute("""
            INSERT OR IGNORE INTO inbox_queue (account_id, message_id, sender, subject, body, attachments_json)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (account_id, message_id, sender, subject, (body or "")[:20000], attachments_json))
        await db.commit()
        return cursor.rowcount > 0

async def get_queued_items(limit: int = 5):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT q.*, a.email_address, a.smtp_server, a.smtp_port, a.imap_server, a.imap_port, a.app_password, a.mode, a.ignore_groups, a.sender_name
            FROM inbox_queue q JOIN accounts a ON q.account_id = a.id
            WHERE q.status = 'QUEUED' ORDER BY q.id ASC LIMIT ?
        """, (limit,))
        return [dict(r) for r in await cursor.fetchall()]

async def get_queue_item_by_id(queue_id: int):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT q.*, a.email_address, a.smtp_server, a.smtp_port, a.imap_server, a.imap_port, a.app_password, a.mode, a.ignore_groups, a.sender_name
            FROM inbox_queue q JOIN accounts a ON q.account_id = a.id
            WHERE q.id = ?
        """, (queue_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

async def set_queue_pending_id(queue_id: int, pending_id: int):
    async with get_db() as db:
        await db.execute("UPDATE inbox_queue SET pending_id=? WHERE id=?", (pending_id, queue_id))
        await db.commit()

async def mark_queue_done(queue_id: int):
    async with get_db() as db:
        await db.execute("UPDATE inbox_queue SET status='DONE' WHERE id=?", (queue_id,))
        await db.commit()

async def mark_queue_failed_attempt(queue_id: int, error: str) -> int:
    async with get_db() as db:
        await db.execute(
            "UPDATE inbox_queue SET attempts = attempts + 1, last_error = ? WHERE id = ?",
            ((error or "")[:500], queue_id)
        )
        await db.commit()
        cur = await db.execute("SELECT attempts FROM inbox_queue WHERE id=?", (queue_id,))
        row = await cur.fetchone()
        return row[0] if row else 0

async def count_queued() -> int:
    async with get_db() as db:
        cur = await db.execute("SELECT COUNT(*) FROM inbox_queue WHERE status='QUEUED'")
        return (await cur.fetchone())[0]

async def update_pending_draft(reply_id: int, new_draft: str) -> bool:
    async with get_db() as db:
        cursor = await db.execute("UPDATE pending_replies SET draft_reply = ? WHERE id = ?", (new_draft, reply_id))
        await db.commit()
        return cursor.rowcount > 0

async def get_cancelled_replies(limit: int = 10):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("""
            SELECT p.*, a.email_address
            FROM pending_replies p
            JOIN accounts a ON p.account_id = a.id
            WHERE p.status = 'CANCELLED'
            ORDER BY p.id DESC
            LIMIT ?
        """, (limit,))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

async def get_stats():
    async with get_db() as db:
        cur_total_acc = await db.execute("SELECT COUNT(*) FROM accounts")
        total_acc = (await cur_total_acc.fetchone())[0]

        cur_active_acc = await db.execute("SELECT COUNT(*) FROM accounts WHERE is_active = 1")
        active_acc = (await cur_active_acc.fetchone())[0]

        cur_pending = await db.execute("SELECT COUNT(*) FROM pending_replies WHERE status = 'PENDING'")
        pending_cnt = (await cur_pending.fetchone())[0]

        cur_sent = await db.execute("SELECT COUNT(*) FROM pending_replies WHERE status = 'SENT'")
        sent_cnt = (await cur_sent.fetchone())[0]

        cur_cancelled = await db.execute("SELECT COUNT(*) FROM pending_replies WHERE status = 'CANCELLED'")
        cancelled_cnt = (await cur_cancelled.fetchone())[0]

        cur_processed = await db.execute("SELECT COUNT(*) FROM processed_messages")
        processed_cnt = (await cur_processed.fetchone())[0]

        db_file = Path(config.DB_PATH)
        db_size_kb = (db_file.stat().st_size / 1024) if db_file.exists() else 0

        return {
            "total_accounts": total_acc,
            "active_accounts": active_acc,
            "pending_count": pending_cnt,
            "sent_count": sent_cnt,
            "cancelled_count": cancelled_cnt,
            "processed_count": processed_cnt,
            "db_size_kb": round(db_size_kb, 2)
        }

# --- SETTINGS MANAGEMENT (ASYNC & SYNC) ---

async def get_setting(key: str, default: str = None) -> str | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default

async def set_setting(key: str, value: str):
    async with get_db() as db:
        await db.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
        """, (key, str(value)))
        await db.commit()

async def get_all_settings() -> dict:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT key, value FROM settings")
        rows = await cur.fetchall()
        return {r["key"]: r["value"] for r in rows}

async def delete_setting(key: str):
    async with get_db() as db:
        await db.execute("DELETE FROM settings WHERE key = ?", (key,))
        await db.commit()

def get_setting_sync(key: str, default: str = None) -> str | None:
    db_path = str(Path(config.DB_PATH))
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cur.fetchone()
        conn.close()
        return row["value"] if row else default
    except Exception:
        return default

def get_all_settings_sync() -> dict:
    db_path = str(Path(config.DB_PATH))
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT key, value FROM settings")
        rows = cur.fetchall()
        res = {r["key"]: r["value"] for r in rows}
        conn.close()
        return res
    except Exception:
        return {}
