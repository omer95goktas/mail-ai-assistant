import os
import io
import imaplib
import smtplib
import email
from email.header import decode_header, Header
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formatdate, make_msgid, parseaddr, formataddr
from pathlib import Path
import re
import html
import time
import logging
from bs4 import BeautifulSoup
import config

logger = logging.getLogger(__name__)

ATTACHMENTS_DIR = Path(config.BASE_DIR) / "data" / "attachments"
try:
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(ATTACHMENTS_DIR.parent, 0o700)
    os.chmod(ATTACHMENTS_DIR, 0o700)
except Exception:
    pass

def decode_mime_words(raw_header):
    if not raw_header:
        return ""
    decoded_fragments = []
    for fragment, charset in decode_header(raw_header):
        if isinstance(fragment, bytes):
            try:
                charset = charset or "utf-8"
                decoded_fragments.append(fragment.decode(charset, errors="replace"))
            except Exception:
                decoded_fragments.append(fragment.decode("utf-8", errors="replace"))
        else:
            decoded_fragments.append(str(fragment))
    return " ".join(decoded_fragments).strip()

def extract_body(msg) -> str:
    body_text = ""
    html_text = ""
    
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition", ""))
            
            if "attachment" in content_disposition:
                continue
                
            payload = part.get_payload(decode=True)
            if not payload:
                continue
                
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded_part = payload.decode(charset, errors="replace")
            except Exception:
                decoded_part = payload.decode("utf-8", errors="replace")
                
            if content_type == "text/plain":
                body_text += decoded_part + "\n"
            elif content_type == "text/html":
                html_text += decoded_part + "\n"
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except Exception:
                text = payload.decode("utf-8", errors="replace")
                
            if msg.get_content_type() == "text/html":
                html_text = text
            else:
                body_text = text

    if body_text.strip():
        return body_text.strip()
    elif html_text.strip():
        soup = BeautifulSoup(html_text, "html.parser")
        return soup.get_text(separator="\n", strip=True)
    return ""

def extract_body_and_attachments(msg, msg_id: str = "") -> tuple[str, list[dict]]:
    """
    Extracts plain/HTML body text AND parses all email attachments.
    For PDFs, extracts text via pypdf (up to 10 pages).
    Saves attachments to data/attachments/<msg_id>/ for download in Telegram.
    Returns: (body_text, attachments_list)
    """
    body_text = ""
    html_text = ""
    attachments = []

    safe_folder_name = re.sub(r"[^\w\-]", "_", msg_id)[:50] if msg_id else "general"
    msg_att_dir = ATTACHMENTS_DIR / safe_folder_name

    if msg.is_multipart():
        for part in msg.walk():
            content_type = (part.get_content_type() or "").lower()
            content_disposition = str(part.get("Content-Disposition", ""))
            raw_filename = part.get_filename()

            is_attachment = ("attachment" in content_disposition.lower()) or bool(raw_filename)

            if is_attachment:
                filename = decode_mime_words(raw_filename) if raw_filename else "ek_dosya"
                filename = os.path.basename(filename.replace("\\", "/"))
                filename = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "_", filename).replace("..", "_").strip(" .")
                filename = (filename[:120] if filename else "ek_dosya") or "ek_dosya"
                payload = part.get_payload(decode=True)
                if not payload:
                    continue

                size_bytes = len(payload)
                if size_bytes > 1024 * 1024:
                    size_str = f"{size_bytes / (1024 * 1024):.1f} MB"
                else:
                    size_str = f"{max(1, round(size_bytes / 1024))} KB"

                extracted_text = ""
                if "pdf" in content_type or filename.lower().endswith(".pdf"):
                    try:
                        from pypdf import PdfReader
                        reader = PdfReader(io.BytesIO(payload))
                        pages_text = []
                        for page in reader.pages[:10]:
                            t = page.extract_text()
                            if t:
                                pages_text.append(t.strip())
                        extracted_text = "\n".join(pages_text)[:4000]
                    except Exception as e:
                        logger.warning(f"PDF extract error for {filename}: {e}")
                elif "text/" in content_type or filename.lower().endswith((".txt", ".csv", ".json", ".log")):
                    try:
                        charset = part.get_content_charset() or "utf-8"
                        extracted_text = payload.decode(charset, errors="replace")[:3000]
                    except Exception:
                        pass

                file_path_str = None
                if size_bytes <= 25 * 1024 * 1024:
                    try:
                        msg_att_dir.mkdir(parents=True, exist_ok=True)
                        os.chmod(msg_att_dir, 0o700)
                        dest_file = (msg_att_dir / filename).resolve()
                        if dest_file.parent != msg_att_dir.resolve():
                            raise ValueError("Blocked path traversal in attachment filename")
                        dest_file.write_bytes(payload)
                        os.chmod(dest_file, 0o600)
                        file_path_str = str(dest_file)
                    except Exception as e_save:
                        logger.warning(f"Could not save attachment {filename}: {e_save}")

                attachments.append({
                    "filename": filename,
                    "content_type": content_type,
                    "size_bytes": size_bytes,
                    "size_str": size_str,
                    "extracted_text": extracted_text,
                    "file_path": file_path_str
                })
                continue

            payload = part.get_payload(decode=True)
            if not payload:
                continue

            charset = part.get_content_charset() or "utf-8"
            try:
                decoded_part = payload.decode(charset, errors="replace")
            except Exception:
                decoded_part = payload.decode("utf-8", errors="replace")

            if content_type == "text/plain":
                body_text += decoded_part + "\n"
            elif content_type == "text/html":
                html_text += decoded_part + "\n"
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except Exception:
                text = payload.decode("utf-8", errors="replace")

            if msg.get_content_type() == "text/html":
                html_text = text
            else:
                body_text = text

    final_body = ""
    if body_text.strip():
        final_body = body_text.strip()
    elif html_text.strip():
        soup = BeautifulSoup(html_text, "html.parser")
        final_body = soup.get_text(separator="\n", strip=True)

    return final_body, attachments

def is_mailing_list_or_ignored(msg) -> tuple[bool, str]:
    """
    Checks if an email is from a mailing list, Google Groups, bulk sender or blacklisted address.
    Returns (is_ignored: bool, reason: str).
    """
    # 1. Header checks for Mailing Lists
    list_headers = [
        "List-Id",
        "List-Post",
        "List-Unsubscribe",
        "Mailing-List",
        "List-Help",
        "List-Owner"
    ]
    for lh in list_headers:
        val = msg.get(lh)
        if val:
            return True, f"Mailing List başlığı tespit edildi ({lh}: {val[:50]})"

    # Precedence check (list, bulk, junk)
    precedence = str(msg.get("Precedence", "")).lower().strip()
    if precedence in ["list", "bulk", "junk"]:
        return True, f"Precedence={precedence} tespit edildi"

    # Auto-Submitted check
    auto_submitted = str(msg.get("Auto-Submitted", "")).lower().strip()
    if auto_submitted and auto_submitted != "no":
        return True, f"Auto-Submitted={auto_submitted} tespit edildi"

    # 2. Blacklist / Address checks (From, To, Cc, Reply-To)
    from_header = str(msg.get("From", "")).lower()
    to_header = str(msg.get("To", "")).lower()
    cc_header = str(msg.get("Cc", "")).lower()
    reply_to = str(msg.get("Reply-To", "")).lower()

    combined_addrs = f"{from_header} {to_header} {cc_header} {reply_to}"

    # Check ignored domains
    for domain in getattr(config, "IGNORED_DOMAINS", ["googlegroups.com", "yahoogroups.com"]):
        if domain in combined_addrs:
            return True, f"Yoksayılan alan adı tespit edildi: {domain}"

    # Check ignored senders/keywords
    for sender_pattern in getattr(config, "IGNORED_SENDERS", ["noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster"]):
        if sender_pattern in combined_addrs:
            return True, f"Kara liste gönderici eşleşti: {sender_pattern}"

    return False, ""

def test_account_connection(email_address: str, imap_server: str, imap_port: int,
                            smtp_server: str, smtp_port: int, app_password: str):
    # Test IMAP
    try:
        if imap_port == 993:
            imap_conn = imaplib.IMAP4_SSL(imap_server, imap_port, timeout=15)
        else:
            imap_conn = imaplib.IMAP4(imap_server, imap_port, timeout=15)
            imap_conn.starttls()
        imap_conn.login(email_address, app_password)
        imap_conn.logout()
    except Exception as e:
        return False, f"IMAP Bağlantı Hatası: {e}"

    # Test SMTP
    try:
        if smtp_port == 465:
            smtp_conn = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=15)
            smtp_conn.ehlo()
        else:
            smtp_conn = smtplib.SMTP(smtp_server, smtp_port, timeout=15)
            smtp_conn.ehlo()
            smtp_conn.starttls()
            smtp_conn.ehlo()
        smtp_conn.login(email_address, app_password)
        smtp_conn.quit()
    except Exception as e:
        return False, f"SMTP Bağlantı Hatası: {e}"

    return True, "Bağlantı başarılı."

def _imap_connect(account: dict, timeout: int = 20):
    imap_server = account["imap_server"]
    imap_port = int(account["imap_port"])
    if imap_port == 993:
        mail = imaplib.IMAP4_SSL(imap_server, imap_port, timeout=timeout)
    else:
        mail = imaplib.IMAP4(imap_server, imap_port, timeout=timeout)
        mail.starttls()
    mail.login(account["email_address"], account["app_password"])
    return mail

def _imap_close(mail):
    if not mail:
        return
    for fn in (mail.close, mail.logout):
        try:
            fn()
        except Exception:
            pass

def fetch_unseen_emails(account: dict):
    r"""
    Fetches UNSEEN emails using UID + BODY.PEEK (does NOT set \Seen).
    The caller must persist them to the durable queue first and THEN call
    mark_uids_seen(). This guarantees an e-mail is never lost if the process
    crashes, Gemini times out or Telegram is unreachable.
    Raises on connection/login errors so the caller can track IMAP health.
    """
    results = []
    mail = None
    try:
        mail = _imap_connect(account)
        mail.select("INBOX", readonly=False)

        # Only mails since the day the account was added: a fresh install must not
        # flood Telegram/Gemini with thousands of old unread mails.
        criteria = "UNSEEN"
        created = str(account.get("created_at") or "")[:10]
        if created:
            try:
                from datetime import datetime as _dt
                months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
                d = _dt.strptime(created, "%Y-%m-%d")
                criteria = f"(UNSEEN SINCE {d.day:02d}-{months[d.month - 1]}-{d.year})"
            except Exception:
                pass

        status, messages = mail.uid("search", None, criteria)
        if status != "OK" or not messages or not messages[0]:
            return results

        uids = messages[0].split()
        # Newest first, max 15 per cycle (rest is picked up next cycle)
        for uid in list(reversed(uids))[:15]:
            try:
                res, data = mail.uid("fetch", uid, "(BODY.PEEK[])")
                if res != "OK" or not data:
                    continue
                for response_part in data:
                    if not isinstance(response_part, tuple):
                        continue
                    msg = email.message_from_bytes(response_part[1])

                    msg_id = decode_mime_words(msg.get("Message-ID", "")).strip()
                    if not msg_id:
                        msg_id = f"uid-{uid.decode()}-{account['id']}"

                    sender = decode_mime_words(msg.get("From", "")).strip() or "(Bilinmeyen gönderen)"
                    subject = decode_mime_words(msg.get("Subject", "")).strip() or "(Konusuz)"
                    is_ignored, ignore_reason = is_mailing_list_or_ignored(msg)

                    # If account explicitly allows group / mailing list emails, do not ignore!
                    if is_ignored and account.get("ignore_groups", 1) == 0:
                        logger.info(f"Account {account.get('email_address')} allows group mails; processing as normal: '{subject}'")
                        is_ignored = False
                        ignore_reason = ""

                    group_key, group_name = None, None
                    if is_ignored:
                        try:
                            from group_assistant import extract_group_info
                            group_key, group_name = extract_group_info(msg)
                        except Exception as e_grp:
                            logger.warning(f"Group info extraction failed: {e_grp}")

                    body = ""
                    attachments = []
                    if not is_ignored or group_key:
                        try:
                            body, attachments = extract_body_and_attachments(msg, msg_id)
                        except Exception as e_body:
                            logger.warning(f"Body/attachments extraction failed for {msg_id}: {e_body}")
                            body = "(İçerik okunamadı)"

                    results.append({
                        "uid": uid.decode(),
                        "message_id": msg_id,
                        "sender": sender,
                        "subject": subject,
                        "body": body,
                        "attachments": attachments,
                        "is_ignored": is_ignored,
                        "ignore_reason": ignore_reason,
                        "group_key": group_key,
                        "group_name": group_name
                    })
            except Exception as e:
                logger.error(f"Error fetching UID {uid}: {e}")
    finally:
        _imap_close(mail)

    return results

def mark_uids_seen(account: dict, uids: list) -> bool:
    r"""Marks the given UIDs as \Seen in a single IMAP session."""
    if not uids:
        return True
    mail = None
    try:
        mail = _imap_connect(account)
        mail.select("INBOX", readonly=False)
        mail.uid("store", ",".join(uids), "+FLAGS", "(\\Seen)")
        return True
    except Exception as e:
        logger.warning(f"Could not mark UIDs {uids} as seen: {e}")
        return False
    finally:
        _imap_close(mail)

def mark_email_as_seen(account: dict, message_id: str):
    r"""
    Helper to mark an email as seen. Since fetch_unseen_emails marks emails
    as \Seen directly during the fetch cycle, this is a fast no-op fallback.
    """
    return True

def _signature_html(owner_name: str = None, closing: str = "Saygılarımla,") -> str:
    owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
    url = config.SIGNATURE_URL
    link = ""
    if url:
        host = config.site_host()
        link = (f'<br><a href="{html.escape(url)}" style="color: #1a73e8; text-decoration: underline;" '
                f'target="_blank" rel="noopener">{html.escape(host)}</a>')
    return (
        f'<p style="margin-top: 20px; margin-bottom: 0; line-height: 1.6;">'
        f'{html.escape(closing)}<br>'
        f'<strong>{html.escape(owner)} Kişisel Yapay Zekâ Asistanı</strong>'
        f'{link}'
        f'</p>'
    )


def _custom_signature_html(owner_name: str = None, closing: str = "Saygılarımla,") -> str:
    """
    Elle yazılan özel yanıtlar için imza:
    Saygılarımla / <Sahip Adı> / (Bu mesaj <Sahip Adı> tarafından doğrudan yazılmıştır.) / <site>
    Yapay zeka veya asistan adı KESİNLİKLE yer almaz.
    """
    owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
    url = config.SIGNATURE_URL
    link = ""
    if url:
        host = config.site_host()
        link = (f'<br><a href="{html.escape(url)}" style="color: #1a73e8; text-decoration: underline;" '
                f'target="_blank" rel="noopener">{html.escape(host)}</a>')
    note = f"Bu mesaj {owner} tarafından doğrudan yazılmıştır."
    note_line = f'<br><span style="color: #5f6368; font-size: 13px;"><em>{html.escape(note)}</em></span>' if note else ""
    return (
        f'<p style="margin-top: 20px; margin-bottom: 0; line-height: 1.6;">'
        f'{html.escape(closing)}<br>'
        f'<strong>{html.escape(owner)}</strong>'
        f'{note_line}'
        f'{link}'
        f'</p>'
    )


def format_signature_html(text: str, is_custom: bool = False, owner_name: str = None) -> tuple[str, str]:
    """
    Metnin sonundaki imzayı ayırır; (gövde_metni, imza_html) döndürür.
    is_custom=True ise asistan imzası yerine doğrudan sahibin özel imzası kullanılır.
    """
    owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
    lines = text.strip().splitlines()
    owner_clean = owner.replace("İ", "i").replace("I", "ı").lower()
    if is_custom:
        markers = [m for m in (
            owner_clean,
            "tarafından doğrudan",
            "tarafından yazılmıştır",
            "bizzat yazılmıştır",
        ) if m]
    else:
        markers = [m for m in (
            owner_clean,
            "yapay zekâ asistanı",
            "yapay zeka asistanı",
            "kişisel yapay zekâ",
            "onaylayan",
            "gemini",
        ) if m]

    idx_sig = -1
    for i in range(len(lines) - 1, max(-1, len(lines) - 8), -1):
        line_clean = lines[i].strip().replace("İ", "i").replace("I", "ı").lower()
        if any(m in line_clean for m in markers):
            idx_sig = i
            break

    if idx_sig == -1:
        sig_fn = _custom_signature_html if is_custom else _signature_html
        return text.strip(), sig_fn(owner)

    # İmzanın ilk satırını bul
    start = idx_sig
    while start - 1 >= 0:
        prev_clean = lines[start - 1].strip().replace("İ", "i").replace("I", "ı").lower()
        if any(m in prev_clean for m in markers):
            start -= 1
        else:
            break

    closing = "Saygılarımla,"
    body_lines = lines[:start]
    for j in range(start - 1, max(-1, start - 4), -1):
        prec = lines[j].strip()
        prec_clean = prec.replace("İ", "i").replace("I", "ı").lower()
        if any(prec_clean.startswith(w) for w in ["saygı", "iyi", "teşekkür", "kolay", "sevgi"]):
            closing = prec
            body_lines = lines[:j]
            break

    sig_fn = _custom_signature_html if is_custom else _signature_html
    return "\n".join(body_lines).strip(), sig_fn(closing)


def format_custom_reply_plain(text: str) -> str:
    """
    Düz metin (text/plain) olarak gidecek elle yazılmış yanıtı temiz imza ile tamamlar.
    """
    body_text, _ = format_signature_html(text, is_custom=True)
    note = getattr(config, "CUSTOM_REPLY_NOTE", f"Bu mesaj {config.OWNER_FULL_NAME} tarafından doğrudan yazılmıştır.")
    
    # Kapanış ifadesi tespiti
    lines = text.strip().splitlines()
    closing = "Saygılarımla,"
    for line in lines[-4:]:
        line_c = line.strip().replace("İ", "i").replace("I", "ı").lower()
        if any(line_c.startswith(w) for w in ["saygı", "iyi", "teşekkür", "kolay", "sevgi"]):
            closing = line.strip()
            break

    out_lines = [body_text.strip(), "", closing, config.OWNER_FULL_NAME]
    if note:
        out_lines.append(f"({note})")
    if config.SIGNATURE_URL:
        out_lines.append(config.SIGNATURE_URL)
    return "\n".join(out_lines).strip()


def convert_text_to_clean_html(text: str, is_custom: bool = False, owner_name: str = None) -> str:
    """
    Converts plain text reply into clean, spam-optimized HTML where no raw URLs appear naked.
    URLs are converted into semantic anchor text (e.g. Uygulama Vitrini, Google Play Mağazası),
    and signature matches:
    the configured assistant signature (or personal signature for custom replies).
    """
    body_text, sig_html = format_signature_html(text, is_custom=is_custom, owner_name=owner_name)
    body_escaped = html.escape(body_text)

    # 1. Replace known label + URL patterns (e.g. "Google Play: https://...")
    labeled_replacements = [
        (re.compile(r'(Google\s*Play(?:\s*Mağazası)?)\s*:\s*(https?://[^\s<]+)', re.IGNORECASE),
         r'<a href="\2" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">Google Play Mağazası</a>'),
        (re.compile(r'(Microsoft\s*Store)\s*:\s*(https?://[^\s<]+)', re.IGNORECASE),
         r'<a href="\2" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">Microsoft Store</a>'),
        (re.compile(r'(GitHub(?:\s*Deposu)?)\s*:\s*(https?://[^\s<]+)', re.IGNORECASE),
         r'<a href="\2" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">GitHub Deposu</a>'),
        (re.compile(r'(Doğrudan\s*İndirme(?:\s*Bağlantısı)?)\s*:\s*(https?://[^\s<]+)', re.IGNORECASE),
         r'<a href="\2" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">Doğrudan İndirme Bağlantısı</a>'),
        (re.compile(r'(Vitrin(?:\s*Detay\s*Sayfası|\s*Sitesi)?)\s*:\s*(https?://[^\s<]+)', re.IGNORECASE),
         r'<a href="\2" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">Uygulama Vitrini</a>'),
    ]

    for pat, repl in labeled_replacements:
        body_escaped = pat.sub(repl, body_escaped)

    # 2. Replace any remaining naked URLs not already in href
    def replace_naked_url(match):
        raw_url = match.group(0)
        url_lower = raw_url.lower()
        host = config.site_host().lower()
        if host and f"{host}/app/" in url_lower:
            anchor = "Uygulama Detay Sayfası"
        elif host and host in url_lower:
            anchor = host
        elif "play.google.com" in url_lower:
            anchor = "Google Play Mağazası"
        elif "apps.microsoft.com" in url_lower or "microsoft.com/store" in url_lower:
            anchor = "Microsoft Store"
        elif "github.com" in url_lower:
            anchor = "GitHub Deposu"
        elif url_lower.endswith((".apk", ".exe", ".zip", ".msi", ".dmg")):
            anchor = "İndirme Bağlantısı"
        else:
            anchor = "İlgili Bağlantı"
        return f'<a href="{raw_url}" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">{anchor}</a>'

    url_pattern = re.compile(r'(?<!href=")(https?://[^\s<"]+)')
    body_escaped = url_pattern.sub(replace_naked_url, body_escaped)

    # 3. Format paragraphs
    paragraphs = [p.strip() for p in body_escaped.split("\n\n") if p.strip()]
    formatted_paragraphs = []
    for p in paragraphs:
        lines = p.replace("\r\n", "\n").split("\n")
        formatted_paragraphs.append(f'<p style="margin-top: 0; margin-bottom: 12px; line-height: 1.6;">{"<br>".join(lines)}</p>')

    body_html = "\n".join(formatted_paragraphs)

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
body {{
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
    font-size: 14px;
    line-height: 1.6;
    color: #202124;
    background-color: #ffffff;
    margin: 0;
    padding: 12px;
}}
a {{
    color: #1a73e8;
    text-decoration: underline;
}}
</style>
</head>
<body>
<div>
{body_html}
{sig_html}
</div>
</body>
</html>"""

def send_reply_email(
    account: dict,
    to_email: str,
    subject: str,
    in_reply_to: str,
    draft_reply: str,
    is_custom: bool = False,
):
    """
    Sends email reply via SMTP with In-Reply-To, References, standard From header,
    Message-ID domain override, and MIMEMultipart alternative (text/plain + text/html).
    If is_custom=True, human personal signature is used instead of AI/Gemini signature.
    """
    smtp_server = account["smtp_server"]
    smtp_port = int(account["smtp_port"])
    email_address = account["email_address"]
    app_password = account["app_password"]

    def _clean_hdr(val: str) -> str:
        return re.sub(r"[\r\n\x00]+", " ", str(val or "")).strip()

    _, clean_to = parseaddr(_clean_hdr(to_email))
    if not clean_to:
        clean_to = _clean_hdr(to_email)

    reply_subj = _clean_hdr(subject)
    if in_reply_to and not reply_subj.lower().startswith("re:"):
        reply_subj = f"Re: {reply_subj}"

    # 1. Clean sender address and format standard From header
    _, sender_email = parseaddr(_clean_hdr(email_address))
    if not sender_email:
        sender_email = _clean_hdr(email_address)

    # 2. Override Message-ID domain to prevent @debian local hostname
    domain = sender_email.split("@")[-1] if "@" in sender_email else ""
    if not domain or domain.lower() in ["localhost", "debian"]:
        domain = None  # make_msgid falls back to the machine's FQDN

    sender_display_name = _clean_hdr(account.get("sender_name") or "") or _clean_hdr(config.MAIL_FROM_NAME)

    # 3. Create MIMEMultipart('alternative') with text/plain + text/html
    msg = MIMEMultipart("alternative")
    msg["From"] = formataddr((str(Header(sender_display_name, "utf-8")), sender_email))
    msg["Reply-To"] = sender_email
    msg["To"] = clean_to
    msg["Subject"] = reply_subj
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=domain)

    # 4. Strict thread header enforcement (In-Reply-To & References)
    if in_reply_to:
        ref_id = _clean_hdr(in_reply_to)
        if ref_id:
            if not ref_id.startswith("<"):
                ref_id = f"<{ref_id}"
            if not ref_id.endswith(">"):
                ref_id = f"{ref_id}>"
            msg["In-Reply-To"] = ref_id
            msg["References"] = ref_id
            logger.info(f"Thread headers set: In-Reply-To={ref_id}, References={ref_id}")

    # Attach text/plain
    plain_content = format_custom_reply_plain(draft_reply) if is_custom else draft_reply
    part_plain = MIMEText(plain_content, "plain", "utf-8")
    msg.attach(part_plain)

    # Attach text/html
    html_content = convert_text_to_clean_html(draft_reply, is_custom=is_custom, owner_name=sender_display_name)
    part_html = MIMEText(html_content, "html", "utf-8")
    msg.attach(part_html)

    last_err = None
    for attempt in range(1, 4):
        server = None
        stage = "connect"
        try:
            if smtp_port == 465:
                server = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=30)
                server.ehlo()
            else:
                server = smtplib.SMTP(smtp_server, smtp_port, timeout=30)
                server.ehlo()
                server.starttls()
                server.ehlo()

            stage = "login"
            server.login(email_address, app_password)
            stage = "send"
            refused = server.send_message(msg)
            if refused:
                return False, f"Alıcı reddedildi: {refused}"
            logger.info(f"Successfully sent reply to {clean_to} from {email_address} (Message-ID: {msg['Message-ID']})")
            return True, "E-posta başarıyla gönderildi."
        except smtplib.SMTPAuthenticationError as e:
            logger.error(f"SMTP auth failed: {e}")
            return False, f"SMTP kimlik doğrulama hatası (uygulama şifresi geçersiz olabilir): {e}"
        except smtplib.SMTPRecipientsRefused as e:
            return False, f"Alıcı adresi reddedildi: {e}"
        except Exception as e:
            last_err = e
            logger.warning(f"SMTP attempt {attempt} failed at stage '{stage}': {e}")
            # Never retry once DATA was transmitted -> avoids duplicate e-mails
            if stage == "send":
                return False, f"Gönderim sırasında bağlantı koptu (tekrar denenmedi, mükerrer gönderim riski): {e}"
            time.sleep(2 * attempt)
        finally:
            if server:
                try:
                    server.quit()
                except Exception:
                    pass

    logger.error(f"Failed to send email via SMTP {smtp_server}:{smtp_port}: {last_err}")
    return False, str(last_err)