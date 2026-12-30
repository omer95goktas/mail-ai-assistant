import os
import json
import html
import asyncio
import logging
import psutil
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut, RetryAfter, Conflict
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

import config
import database
import mail_service
from ai_service import AIService, PROVIDERS, mask_key, test_provider_credentials, get_provider_models
import app_catalog
import group_assistant

logger = logging.getLogger(__name__)

# Global AI Service instance

def get_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Alt sabit sohbet klavyesi."""
    return ReplyKeyboardMarkup(
        [
            ["⚙️ Ayarlar", "📊 Durum"],
            ["📬 Hesaplar", "📥 Bekleyenler"],
            ["⚡ Kontrol Et", "ℹ️ Yardım"]
        ],
        resize_keyboard=True
    )

ai_service = AIService()

# Conversation states for /hesap_ekle
STATE_EMAIL, STATE_NAME, STATE_IMAP, STATE_SMTP, STATE_PASSWORD = range(5)

def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        admin_id = getattr(config, "TELEGRAM_ADMIN_CHAT_ID", 0)
        user_id = update.effective_user.id if update.effective_user else None
        chat_id = update.effective_chat.id if update.effective_chat else None
        if not admin_id or (user_id != admin_id and chat_id != admin_id):
            logger.warning(f"Unauthorized access blocked from user={user_id}, chat={chat_id}")
            if update.callback_query:
                try:
                    await update.callback_query.answer("⛔ Yetkisiz erişim.", show_alert=True)
                except Exception:
                    pass
            elif update.effective_message:
                await update.effective_message.reply_text("⛔ Yetkisiz erişim. Bu bot yalnızca yöneticisine yanıt verir.")
            return
        return await func(update, context, *args, **kwargs)
    return wrapper

def safe_html_truncate(text: str, max_chars: int = 3800) -> str:
    """Safely limits text length to prevent Telegram 4096 char limit errors."""
    if not text or len(text) <= max_chars:
        return text or ""
    return text[:max_chars - 40] + "\n\n<i>[Uzunluk sınırı nedeniyle kısaltıldı]</i>"

def get_approval_keyboard(pending_id: int, attachments: list = None, queue_id: int = None) -> InlineKeyboardMarkup:
    """
    Returns the interactive approval keyboard:
    [✅ Onayla] | [✍️ Kendim Yaz]
    [🔄 Yeniden Üret] | [👁️ Okundu Yap]
    And optional attachment download buttons.
    """
    keyboard = [
        [
            InlineKeyboardButton("✅ Onayla", callback_data=f"send:{pending_id}"),
            InlineKeyboardButton("✍️ Kendim Yaz", callback_data=f"custom:{pending_id}")
        ],
        [
            InlineKeyboardButton("🔄 Yeniden Üret", callback_data=f"regen:{pending_id}"),
            InlineKeyboardButton("👁️ Okundu Yap", callback_data=f"mark_seen:{pending_id}")
        ]
    ]
    if attachments and queue_id:
        for idx, a in enumerate(attachments[:3]):
            if a.get("file_path") and os.path.exists(a["file_path"]):
                btn_name = a.get("filename") or "Ek Dosya"
                if len(btn_name) > 24:
                    btn_name = btn_name[:21] + "..."
                keyboard.append([InlineKeyboardButton(f"📎 {btn_name} İndir", callback_data=f"dl_q:{queue_id}:{idx}")])
    return InlineKeyboardMarkup(keyboard)

# ===================== RELIABILITY HELPERS =====================
import re as _re

# Only one mail cycle at a time (background loop + /kontrol_et can't race)
_CYCLE_LOCK = asyncio.Lock()

# IMAP health tracking per account -> alert admin once on persistent failure
_IMAP_FAILS: dict = {}
_IMAP_ALERTED: set = set()
IMAP_ALERT_THRESHOLD = 10  # ~5 min at 30s interval

def _account_from_pending(p: dict) -> dict:
    return {
        "id": p["account_id"],
        "email_address": p["email_address"],
        "smtp_server": p["smtp_server"],
        "smtp_port": p["smtp_port"],
        "imap_server": p.get("imap_server"),
        "imap_port": p.get("imap_port"),
        "app_password": p.get("app_password"),
        "mode": p.get("mode", "full"),
        "ignore_groups": p.get("ignore_groups", 1),
        "sender_name": p.get("sender_name", ""),
    }

async def send_pending_safely(pending: dict, body: str, is_custom: bool = False):
    """
    Atomic, double-click-proof send. PENDING -> SENDING -> SENT (or back to PENDING on failure).
    If is_custom=True, human personal signature is used instead of AI assistant signature.
    """
    if not await database.claim_reply_for_send(pending["id"]):
        return False, "Bu e-posta zaten gönderiliyor veya gönderilmiş (mükerrer gönderim engellendi)."
    ok, err = False, "Bilinmeyen hata"
    try:
        ok, err = await asyncio.wait_for(
            asyncio.to_thread(
                mail_service.send_reply_email,
                _account_from_pending(pending),
                pending["sender"],
                pending["subject"] or "Re:",
                pending["message_id"],
                body,
                is_custom,
            ),
            timeout=150,
        )
    except Exception as e:
        ok, err = False, f"{type(e).__name__}: {e}"
        logger.error(f"send_pending_safely error for ID {pending['id']}: {err}", exc_info=True)
    finally:
        await database.update_reply_status(pending["id"], "SENT" if ok else "PENDING")
    return ok, err

def _strip_html(text: str) -> str:
    return html.unescape(_re.sub(r"<[^>]+>", "", text or ""))

async def safe_send_message(bot, text: str, reply_markup=None, retries: int = 3):
    """
    Sends to admin with HTML; if Telegram rejects the HTML (400) falls back to plain text.
    Retries on network errors. Raises only if every attempt failed.
    """
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return await bot.send_message(
                chat_id=config.TELEGRAM_ADMIN_CHAT_ID, text=text,
                parse_mode=ParseMode.HTML, reply_markup=reply_markup,
            )
        except BadRequest as e:
            logger.warning(f"HTML rejected by Telegram ({e}); sending as plain text.")
            plain = _strip_html(text)[:4000]
            return await bot.send_message(
                chat_id=config.TELEGRAM_ADMIN_CHAT_ID, text=plain, reply_markup=reply_markup,
            )
        except (NetworkError, TimedOut, RetryAfter) as e:
            last_exc = e
            wait = getattr(e, "retry_after", None) or 2 * attempt
            try:
                wait = float(wait.total_seconds()) if hasattr(wait, "total_seconds") else float(wait)
            except Exception:
                wait = 2 * attempt
            logger.warning(f"Telegram send attempt {attempt} failed: {e}; retrying in {wait}s")
            await asyncio.sleep(wait)
    raise last_exc

async def global_error_handler(update, context: ContextTypes.DEFAULT_TYPE):
    """Never let a handler exception go unnoticed; tell the admin what failed."""
    logger.error("Unhandled exception in handler", exc_info=context.error)
    try:
        if isinstance(context.error, (NetworkError, TimedOut, Conflict)) and not isinstance(context.error, BadRequest):
            return  # transient, PTB retries polling itself
        await context.bot.send_message(
            chat_id=config.TELEGRAM_ADMIN_CHAT_ID,
            text=f"⚠️ İşlem sırasında beklenmeyen bir hata oluştu, sistem çalışmaya devam ediyor.\n"
                 f"Hata: {type(context.error).__name__}: {str(context.error)[:300]}",
        )
    except Exception:
        pass

DISCLAIMER_TEXT = """⚖️ <b>Yasal Bilgilendirme ve Sorumluluk Reddi</b>
━━━━━━━━━━━━━━━━━━━━
Bu asistan, kullanıcının belirlediği bağımsız 3. taraf yapay zekâ sağlayıcılarının (Google Gemini, Groq, OpenAI, Anthropic, DeepSeek vb.) API altyapısını kullanarak e-posta analizi, özetleme ve yanıt taslağı hazırlama hizmeti sunar.

<b>1. Üçüncü Taraf API Hizmetleri:</b>
Kullanılan yapay zekâ modelleri bağımsız sağlayıcılar tarafından işletilmektedir. Sağlayıcıların API kota aşımları, fiyatlandırma politikaları, hizmet kesintileri veya model yanıt gecikmelerinden bu yazılım ve geliştiricisi sorumlu tutulamaz.

<b>2. Maliyet ve Ücretlendirme:</b>
Google Gemini ve Groq gibi sağlayıcılar tamamen ücretsiz kullanım kotaları sunmaktadır. OpenAI, Anthropic gibi ücretli API servislerinin kullanımından doğacak her türlü maliyet tamamen kullanıcıya aittir.

<b>3. İçerik Doğruluğu ve Nihai Onay:</b>
Yapay zekâ modelleri tarafından üretilen e-posta özetleri ve yanıt taslakları tavsiye niteliğindedir. E-postalar kullanıcı onayı olmadan (otomatik katalog yanıtları hariç) gönderilmez. Gönderilen tüm içeriğin nihai kontrolü ve hukuki sorumluluğu kullanıcıya aittir.

<b>4. Veri Güvenliği:</b>
API anahtarlarınız ve e-posta şifreleriniz yalnızca yerel sunucunuzdaki veritabanında saklanır; üçüncü şahıslara veya geliştiriciye iletilmez. Telegram üzerinden gönderdiğiniz hassas API anahtarı mesajları işlem anında sohbetten otomatik olarak silinir."""

@admin_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    has_api_key = bool(ai_service.api_key)
    if not has_api_key:
        setup_alert = """⚠️ <b>ÖNEMLİ: Yapay Zekâ API Anahtarı Henüz Ayarlanmadı</b>
━━━━━━━━━━━━━━━━━━━━
Asistanın e-postaları analiz edebilmesi ve yanıt taslağı hazırlayabilmesi için bir yapay zekâ servisine bağlanması gerekir.

Sunucuya girmeden, doğrudan buradan 1 dakikada kurmak için lütfen aşağıdaki butona dokunun:"""
        setup_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🚀 Hızlı Kurulum Sihirbazını Başlat", callback_data="wizard:start")]
        ])
        await update.effective_message.reply_text(setup_alert, parse_mode=ParseMode.HTML, reply_markup=setup_kb)

    msg1 = f"""👋 <b>Yapay Zekâ E-posta Asistanı — Yardım</b>

Gelen kutunuzu {config.CHECK_INTERVAL} saniyede bir tarar. Kişisel e-postalara yapay zekâ ile taslak hazırlar, grup e-postalarını okundu sayıp arşivler ve size özet verir. Bana komut yerine <b>normal cümlelerle de yazabilirsiniz.</b>

📩 <b>1. Kişisel e-postalar</b>
Her yeni e-posta özet ve önerilen yanıtla gelir. Altındaki butonlar:
• <b>✅ Onayla</b>: Taslağı karşı tarafa gönderir.
• <b>✍️ Kendim Yaz</b>: Sizin yazacağınız metni gönderir (vazgeçmek için /iptal).
• <b>🔄 Yeniden Üret</b>: Farklı üslupla yeni taslak hazırlar.
• <b>👁️ Okundu Yap</b>: Yanıt göndermeden kapatır.
Uygulama indirme linki soran e-postalara otomatik yanıt verilir ve size rapor gelir.
Hızlı yazılı komutlar: <b>gönder</b>, <b>okundu yap</b>, <b>yeniden üret</b> (en son bekleyen taslağa uygulanır).

📚 <b>2. Grup e-postaları (Google Grupları vb.)</b>
Okundu olarak işaretlenir, arşivlenir. Her grubun bir modu vardır:
• <b>📰 Özet</b> (varsayılan): 3 saatte bir madde madde özet gelir.
• <b>⚡ Anlık</b>: Her ileti hemen size gelir.
• <b>🔕 Sessiz</b>: Hiç bildirim gelmez, sadece arşivlenir.
Modu özetlerin altındaki butonlarla, /gruplar ile veya yazarak değiştirebilirsiniz.

🔔 <b>3. Anahtar kelime alarmı</b>
Adınız veya uygulamalarınızın adı herhangi bir grupta geçerse (sessiz gruplar dahil) anında haber verilir.

🌙 <b>4. Sessiz saatler</b>: 00:00–08:00 arası özet gönderilmez, birikenler sabah gelir.
☀️ <b>5. Sabah raporu</b>: Her sabah 08:00'den sonra son 24 saatin özeti gelir.
🔍 <b>6. Arşivde soru</b>: Grup e-postaları hakkında soru sorabilirsiniz."""

    msg2 = """💬 <b>Bana yazabileceğiniz örnek cümleler</b>
• “Duyurular grubundan bana mail atma”
• “Destek grubundan gelenleri hemen bildir”
• “Haber grubunu özete al”
• “Hangi gruplardan mail geliyor?”
• “Şimdi bir özet ver”
• “Özetleri 6 saatte bir gönder”
• “Sessiz saatler 23 ile 9 arası olsun”
• “Proje adımı da takip et: Örnek Uygulama”
• “Dün destek grubunda hangi sorunlar konuşuldu?”

📌 <b>Komutlar</b>
• /kurulum — Adım adım yapay zekâ kurulum sihirbazı
• /ayarlar — Yapay zekâ sağlayıcı ve model yönetimi
• /bekleyenler — Onay bekleyen taslaklar (tek tuşla sıfırlama destekli)
• /bekleyenleri_sifirla — Bekleyen tüm taslakları yanıtlamadan sıfırla
• /gruplar — Gruplar ve modları (butonlu)
• /ozet — Grup özetini şimdi gönder
• /kelimeler — Takip edilen anahtar kelimeler
• /rapor — Günlük raporu şimdi göster
• /kontrol_et — Gelen kutusunu hemen tara
• /durum — Sistem ve yapay zekâ durumu
• /iptaller — İptal edilen yanıtlar, <code>/geri_al &lt;id&gt;</code> ile geri alınır
• /hesaplar, /hesap_ekle, <code>/hesap_sil &lt;id&gt;</code> — E-posta hesapları
• /vitrin — Uygulama kataloğu (tanımlıysa)
• /hakkinda — Geliştirici, sistem ve sorumluluk reddi
• /iptal — Yazma/düzenleme modundan çık
• /yardim — Bu sayfa

🛡️ Sistem kendini izler: çökerse otomatik ayağa kalkar, e-postalar kalıcı kuyrukta tutulur, her gün veritabanı yedeği alınır."""

    help_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🚀 Kurulum Sihirbazı", callback_data="wizard:start"),
            InlineKeyboardButton("⚙️ Sistem Ayarları", callback_data="settings:main")
        ],
        [InlineKeyboardButton("ℹ️ Geliştirici ve Sistem Hakkında", callback_data="about:show")]
    ])
    await update.effective_message.reply_text(msg1, parse_mode=ParseMode.HTML, reply_markup=get_main_reply_keyboard())
    await update.effective_message.reply_text(msg2, parse_mode=ParseMode.HTML, reply_markup=help_kb)


@admin_only
async def cmd_hakkinda(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dev_name = getattr(config, "DEV_NAME", "Ömer Göktaş")
    dev_website = getattr(config, "DEV_WEBSITE", "https://omergoktas.net")
    dev_showcase = getattr(config, "DEV_SHOWCASE", "https://apps.omergoktas.net")
    dev_email = getattr(config, "DEV_EMAIL", "mail@omergoktas.net")

    text = f"""🤖 <b>Yapay Zekâ E-posta Asistanı</b>
━━━━━━━━━━━━━━━━━━━━
Bu asistan; gelen kutunuzu otomatik denetleyen, kişisel e-postalara yapay zekâ ile onaylı yanıt taslakları üreten, e-posta gruplarını okundu sayıp arşivleyen ve periyodik özetler sunan otonom bir sistemdir.

👨‍💻 <b>Geliştirici:</b> {html.escape(dev_name)}
💡 <i>"Paylaşılmayan bilgi, bilgi değildir."</i>

🌐 <b>Kişisel Site:</b> {html.escape(dev_website)}
📱 <b>Uygulama Vitrini:</b> {html.escape(dev_showcase)}
✉️ <b>İletişim:</b> <code>{html.escape(dev_email)}</code>

Aşağıdaki butonları kullanarak web sitelerine doğrudan gidebilir veya iletişim e-postasını kopyalayabilirsiniz:"""

    site_btn_text = dev_website.replace("https://", "").replace("http://", "").rstrip("/")
    showcase_btn_text = dev_showcase.replace("https://", "").replace("http://", "").rstrip("/")

    keyboard = [
        [
            InlineKeyboardButton(f"🌐 {site_btn_text}", url=dev_website),
            InlineKeyboardButton(f"📱 {showcase_btn_text}", url=dev_showcase),
        ],
        [
            InlineKeyboardButton(f"✉️ {dev_email}", callback_data="about:email"),
            InlineKeyboardButton("⚖️ Sorumluluk Reddi", callback_data="about:disclaimer"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    if update.callback_query:
        await update.callback_query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    else:
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


@admin_only
async def handle_about_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    dev_email = getattr(config, "DEV_EMAIL", "mail@omergoktas.net")
    if data == "about:email":
        await query.answer(f"📧 {dev_email}", show_alert=True)
        await query.message.reply_text(
            f"📬 <b>Geliştirici İletişim E-postası:</b>\n"
            f"<code>{html.escape(dev_email)}</code>\n\n"
            "<i>(Adresin üzerine dokunarak kolayca kopyalayabilirsiniz.)</i>",
            parse_mode=ParseMode.HTML
        )
    elif data == "about:disclaimer":
        await query.answer()
        await query.message.reply_text(DISCLAIMER_TEXT, parse_mode=ParseMode.HTML)
    elif data == "about:show":
        await query.answer()
        await cmd_hakkinda(update, context)


# --- KURULUM SİHİRBAZI (/kurulum) ---

@admin_only
async def cmd_kurulum(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Adım adım yapay zekâ ve asistan kurulum sihirbazı."""
    text = """🚀 <b>Yapay Zekâ E-posta Asistanı Kurulum Sihirbazı</b>
━━━━━━━━━━━━━━━━━━━━
Hoş geldiniz! Bu sihirbaz sayesinde sunucuda hiçbir kod düzenlemeden, asistanınızı doğrudan Telegram üzerinden birkaç adımda çalışır hale getirebilirsiniz.

⚖️ <b>Önemli Bilgilendirme:</b>
Bu asistan bağımsız yapay zekâ sağlayıcıları (Google Gemini, Groq, OpenAI, Anthropic, DeepSeek) aracılığıyla çalışır. Sağlayıcı kotaları, model yanıtları ve olası harici maliyetler kullanıcının sorumluluğundadır.

💡 <i>Tavsiye: Ücretli aboneliğiniz yoksa tamamen ücretsiz API kotaları sunan Google Gemini veya Groq'u tercih edebilirsiniz.</i>

Kuruluma başlamak için aşağıdaki butona dokunun:"""

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Okudum, Kabul Ediyorum ve Başla", callback_data="wizard:step_prov")],
        [InlineKeyboardButton("⚖️ Tam Sorumluluk Reddi Metni", callback_data="wizard:disclaimer_full")]
    ])
    if update.callback_query:
        await update.callback_query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@admin_only
async def handle_wizard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    await query.answer()

    if data == "wizard:start":
        await cmd_kurulum(update, context)

    elif data == "wizard:disclaimer_full":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Okudum, Kabul Ediyorum ve Devam Et", callback_data="wizard:step_prov")]
        ])
        await query.message.reply_text(DISCLAIMER_TEXT, parse_mode=ParseMode.HTML, reply_markup=kb)

    elif data == "wizard:step_prov":
        await database.set_setting("disclaimer_accepted", "1")
        text = """🤖 <b>1. Adım: Yapay Zekâ Sağlayıcınızı Seçin</b>
━━━━━━━━━━━━━━━━━━━━
Asistanınızın e-postaları analiz etmesi ve yanıt taslakları hazırlaması için kullanılacak servisi seçin:

• <b>Google Gemini</b>: Zengin Türkçe desteği (Ücretsiz kota var)
• <b>Groq</b>: Ultra hızlı Llama 3.3 modeli (Tamamen ücretsiz ve yüksek limit)
• <b>OpenAI</b>: ChatGPT modelleri (GPT-4o / GPT-4o-mini - Ücretli API)
• <b>DeepSeek</b>: Yüksek zekâ ve ekonomik modeller
• <b>Claude</b>: Anthropic modelleri (Claude 3.5 Sonnet / Haiku)

Lütfen kullanmak istediğiniz sağlayıcıya dokunun:"""

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🤖 Google Gemini (Önerilen / Ücretsiz)", callback_data="wizard:prov:gemini")],
            [InlineKeyboardButton("⚡ Groq (Llama 3.3 / Ücretsiz)", callback_data="wizard:prov:groq")],
            [InlineKeyboardButton("🧠 OpenAI (ChatGPT API)", callback_data="wizard:prov:openai")],
            [InlineKeyboardButton("🔮 DeepSeek API", callback_data="wizard:prov:deepseek")],
            [InlineKeyboardButton("🎭 Anthropic Claude", callback_data="wizard:prov:claude")],
            [InlineKeyboardButton("❌ İptal Et", callback_data="wizard:cancel")]
        ])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    elif data.startswith("wizard:prov:"):
        prov = data.split(":", 2)[2]
        p_info = PROVIDERS.get(prov)
        if not p_info:
            await query.message.reply_text("Geçersiz sağlayıcı.")
            return

        context.user_data["awaiting_api_key_provider"] = prov
        context.user_data["is_in_wizard"] = True

        text = f"""🔑 <b>{p_info['name']} API Anahtarınızı Girin</b>
━━━━━━━━━━━━━━━━━━━━
Asistanın bağlanabilmesi için {p_info['name']} API anahtarına ihtiyaç vardır.

🌐 <b>API Anahtarınızı buradan alabilirsiniz:</b>
{p_info['doc_url']}

Lütfen aldığınız API anahtarını kopyalayıp bu sohbete <b>mesaj olarak gönderin</b>.

🔒 <i>Güvenlik Notu: Gönderdiğiniz mesaj işlendikten sonra güvenlik amacıyla sohbetten otomatik olarak silinecektir.</i>"""

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ İptal Et", callback_data="wizard:cancel")]
        ])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    elif data == "wizard:cancel":
        context.user_data.pop("awaiting_api_key_provider", None)
        context.user_data.pop("is_in_wizard", None)
        await query.message.reply_text("❌ Kurulum sihirbazı iptal edildi.")

    elif data.startswith("wizard:set_model:"):
        model_name = data.split(":", 2)[2]
        await database.set_setting("ai_model", model_name)
        ai_service.model = model_name

        accs = await database.get_accounts(active_only=True)
        p_name = PROVIDERS.get(ai_service.provider, {}).get("name", ai_service.provider)

        if not accs:
            text = f"""🎉 <b>Yapay Zekâ Kurulumu Başarıyla Tamamlandı!</b>
━━━━━━━━━━━━━━━━━━━━
• <b>Aktif Sağlayıcı:</b> {p_name}
• <b>Aktif Model:</b> <code>{html.escape(model_name)}</code>

Son adım olarak e-postalarınızı takip edebilmek için bir e-posta hesabı ekleyin."""
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("📧 İlk E-posta Hesabını Ekle (/hesap_ekle)", callback_data="wizard:info_acc")]
            ])
            await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            text = f"""🎉 <b>Kurulum Başarıyla Tamamlandı!</b>
━━━━━━━━━━━━━━━━━━━━
• <b>Aktif Sağlayıcı:</b> {p_name}
• <b>Aktif Model:</b> <code>{html.escape(model_name)}</code>

Kayıtlı {len(accs)} e-posta hesabınız taranmaya devam ediyor. İstediğiniz zaman /ayarlar ile modelinizi veya sağlayıcınızı değiştirebilirsiniz."""
            await query.message.reply_text(text, parse_mode=ParseMode.HTML)

    elif data == "wizard:info_acc":
        await query.message.reply_text(
            "📬 E-posta hesabınızı eklemek için lütfen /hesap_ekle komutuna dokunun."
        )


# --- MERKEZİ HİYERARŞİK AYARLAR VE KONTROL PANELİ (/ayarlar) ---

@admin_only
async def cmd_ayarlar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Merkezi hiyerarşik sistem ve asistan kontrol paneli."""
    settings = await database.get_all_settings()
    cur_prov = settings.get("ai_provider") or ai_service.provider
    cur_model = settings.get("ai_model") or ai_service.model
    p_info = PROVIDERS.get(cur_prov, PROVIDERS["gemini"])

    accounts = await database.get_accounts()
    active_acc = sum(1 for a in accounts if a.get("is_active"))
    total_acc = len(accounts)

    pending_count = await database.get_pending_count()

    cpu_p = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory()

    text = f"""⚙️ <b>Sistem ve Asistan Kontrol Paneli</b>
━━━━━━━━━━━━━━━━━━━━
🤖 <b>Yapay Zekâ:</b> {p_info['badge']} {p_info['name']} (<code>{html.escape(cur_model)}</code>)
📬 <b>E-posta Hesapları:</b> {active_acc} aktif / {total_acc} toplam
⏳ <b>Bekleyen Onay:</b> {pending_count} adet
🖥️ <b>Sunucu Kaynakları:</b> CPU: %{cpu_p} | RAM: %{mem.percent}

Aşağıdaki kategorilerden işlem yapmak istediğiniz bölüme dokunun:"""

    kb_rows = [
        [InlineKeyboardButton("🧠 Yapay Zekâ ve Model Ayarları", callback_data="settings:cat_ai")],
        [InlineKeyboardButton("📬 E-posta Hesap Yönetimi", callback_data="settings:cat_acc")],
        [InlineKeyboardButton("📊 Canlı Sistem ve Sunucu Durumu", callback_data="settings:cat_status")],
        [InlineKeyboardButton("👥 Grup ve Tarama Ayarları", callback_data="settings:cat_groups")],
        [InlineKeyboardButton("ℹ️ Hakkında ve Yasal Sorumluluk", callback_data="settings:cat_about")],
    ]
    if pending_count > 0:
        kb_rows.append([
            InlineKeyboardButton(f"📥 Bekleyenler ({pending_count})", callback_data="bulk_pending:list"),
            InlineKeyboardButton("🧹 Tümünü Sıfırla", callback_data="bulk_pending:clear_all")
        ])
    kb_rows.append([InlineKeyboardButton("🔄 Paneli Yenile", callback_data="settings:main")])
    kb = InlineKeyboardMarkup(kb_rows)

    if update.callback_query:
        await update.callback_query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@admin_only
async def handle_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""

    if data == "settings:main":
        await query.answer()
        await cmd_ayarlar(update, context)

    # --- KATEGORİ 1: YAPAY ZEKÂ VE MODEL AYARLARI ---
    elif data == "settings:cat_ai":
        await query.answer()
        settings = await database.get_all_settings()
        cur_prov = settings.get("ai_provider") or ai_service.provider
        cur_model = settings.get("ai_model") or ai_service.model
        cur_key = settings.get(f"{cur_prov}_api_key") or ai_service.api_key
        fb_prov = settings.get("fallback_provider")
        p_info = PROVIDERS.get(cur_prov, PROVIDERS["gemini"])
        fb_info = PROVIDERS.get(fb_prov, {}).get("name", "Kapalı") if fb_prov else "Kapalı"

        text = f"""🧠 <b>Yapay Zekâ ve Model Ayarları</b>
━━━━━━━━━━━━━━━━━━━━
🤖 <b>Aktif Sağlayıcı:</b> {p_info['badge']} {p_info['name']}
📋 <b>Aktif Model:</b> <code>{html.escape(cur_model)}</code>
🔑 <b>API Anahtarı:</b> <code>{mask_key(cur_key)}</code>
🔄 <b>Yedek Sağlayıcı (Fallback):</b> {fb_info}

Değiştirmek istediğiniz ayara dokunun:"""

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🤖 Sağlayıcı Değiştir", callback_data="settings:prov_menu")],
            [InlineKeyboardButton("📋 Model Seç / Değiştir", callback_data="settings:model_menu")],
            [InlineKeyboardButton("🔑 API Anahtarı Gir / Güncelle", callback_data="settings:key_menu")],
            [InlineKeyboardButton("🔄 Yedek Sağlayıcı (Fallback) Ayarla", callback_data="settings:fb_menu")],
            [InlineKeyboardButton("🔙 Ana Ayarlar Paneline Dön", callback_data="settings:main")]
        ])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    # --- KATEGORİ 2: E-POSTA HESAP YÖNETİMİ ---
    elif data == "settings:cat_acc":
        await query.answer()
        accounts = await database.get_accounts()
        total = len(accounts)
        active = sum(1 for a in accounts if a.get("is_active"))

        lines = []
        for a in accounts:
            st = "🟢 Aktif" if a.get("is_active") else "🔴 Pasif"
            mode = a.get("reply_mode", "CONFIRM")
            mode_str = "Onaylı" if mode == "CONFIRM" else ("Otomatik" if mode == "AUTO" else "Sadece İncele")
            grp = a.get("group_mode", "DIGEST")
            lines.append(f"• <b>{html.escape(a['email_address'])}</b>\n  └ {st} | Yanıt: {mode_str} | Grup: {grp}")

        acc_summary = "\n".join(lines) if lines else "<i>Henüz kayıtlı hesap yok.</i>"

        text = f"""📬 <b>E-posta Hesap Yönetimi</b>
━━━━━━━━━━━━━━━━━━━━
<b>Kayıtlı Hesaplar ({active}/{total} Aktif):</b>
{acc_summary}

Yapmak istediğiniz işlemi seçin:"""

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Hesapları Listele ve Düzenle", callback_data="settings:act_hesaplar")],
            [InlineKeyboardButton("➕ Yeni Hesap Ekle", callback_data="settings:acc_add")],
            [InlineKeyboardButton("⚡ Şimdi Gelen Kutusunu Tara", callback_data="settings:act_kontrol")],
            [InlineKeyboardButton("🔙 Ana Ayarlar Paneline Dön", callback_data="settings:main")]
        ])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    # --- KATEGORİ 3: DETAYLI SİSTEM DURUMU ---
    elif data == "settings:cat_status":
        await query.answer()
        stats = await database.get_stats()
        cpu_percent = psutil.cpu_percent(interval=0.2)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage('/')
        apps_count = len(app_catalog.get_published_apps())

        text = f"""📊 <b>Canlı Sistem ve Sunucu Durumu</b>
━━━━━━━━━━━━━━━━━━━━
🤖 <b>Bot Durumu:</b> 🟢 Aktif ve Çalışıyor
🧠 <b>Yapay Zekâ:</b> {PROVIDERS.get(ai_service.provider, {}).get('badge', '🤖')} {PROVIDERS.get(ai_service.provider, {}).get('name', ai_service.provider)} (<code>{ai_service.model}</code>)
📱 <b>Vitrin Uygulamaları:</b> {apps_count} adet yayında
💾 <b>Veritabanı:</b> {stats['db_size_kb']} KB (SQLite WAL Modu)
📧 <b>Hesaplar:</b> {stats['active_accounts']} aktif / {stats['total_accounts']} toplam
⏳ <b>Bekleyen Onaylar:</b> {stats['pending_count']} adet
✅ <b>Gönderilen Yanıtlar:</b> {stats['sent_count']} adet
❌ <b>İptal Edilenler:</b> {stats['cancelled_count']} adet
📬 <b>Kayıtlı İleti Kimlikleri:</b> {stats['processed_count']} adet

🖥️ <b>Sunucu Kaynakları:</b>
• CPU Kullanımı: %{cpu_percent}
• RAM: %{mem.percent} ({round(mem.used / (1024**2), 1)} MB / {round(mem.total / (1024**2), 1)} MB)
• Disk: %{disk.percent} (Boş: {round(disk.free / (1024**3), 1)} GB)
• Otomatik Kontrol Aralığı: {config.CHECK_INTERVAL} saniye"""

        st_rows = []
        if stats['pending_count'] > 0:
            st_rows.append([
                InlineKeyboardButton(f"📥 Bekleyenler ({stats['pending_count']})", callback_data="bulk_pending:list"),
                InlineKeyboardButton("🧹 Bekleyenleri Sıfırla", callback_data="bulk_pending:clear_all")
            ])
        st_rows.append([InlineKeyboardButton("🔄 Durumu Tazele", callback_data="settings:cat_status")])
        st_rows.append([InlineKeyboardButton("🔙 Ana Ayarlar Paneline Dön", callback_data="settings:main")])
        kb = InlineKeyboardMarkup(st_rows)
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    # --- KATEGORİ 4: GRUP VE TARAMA AYARLARI ---
    elif data == "settings:cat_groups":
        await query.answer()
        text = """👥 <b>Grup ve Tarama Tercihleri</b>
━━━━━━━━━━━━━━━━━━━━
Grup e-postalarının bildirim modlarını, takip edilen anahtar kelimeleri veya günlük raporu buradan yönetebilirsiniz:"""

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📚 Gruplar ve Modları", callback_data="settings:act_gruplar")],
            [InlineKeyboardButton("🔔 Takip Edilen Anahtar Kelimeler", callback_data="settings:act_kelimeler")],
            [InlineKeyboardButton("☀️ Günlük Raporu Göster", callback_data="settings:act_rapor")],
            [InlineKeyboardButton("🔙 Ana Ayarlar Paneline Dön", callback_data="settings:main")]
        ])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    # --- KATEGORİ 5: HAKKINDA VE YASAL BİLGİLER ---
    elif data == "settings:cat_about":
        await query.answer()
        text = """ℹ️ <b>Geliştirici, Sistem ve Yasal Bilgiler</b>
━━━━━━━━━━━━━━━━━━━━
Geliştirici iletişim bilgileri, uygulama vitrini ve yapay zekâ kullanımına dair sorumluluk reddi metni:"""

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("👨‍💻 Geliştirici ve Sistem Bilgisi", callback_data="settings:act_hakkinda")],
            [InlineKeyboardButton("⚖️ Yasal Sorumluluk Reddi", callback_data="settings:disclaimer")],
            [InlineKeyboardButton("🔙 Ana Ayarlar Paneline Dön", callback_data="settings:main")]
        ])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    # --- YARDIMCI AKSİYON TETİKLEYİCİLERİ ---
    elif data == "settings:act_hesaplar":
        await query.answer()
        await cmd_hesaplar(update, context)

    elif data == "settings:act_kontrol":
        await query.answer()
        await cmd_kontrol_et(update, context)

    elif data == "settings:act_gruplar":
        await query.answer()
        await cmd_gruplar(update, context)

    elif data == "settings:act_kelimeler":
        await query.answer()
        await cmd_kelimeler(update, context)

    elif data == "settings:act_rapor":
        await query.answer()
        await cmd_rapor(update, context)

    elif data == "settings:act_hakkinda":
        await query.answer()
        await cmd_hakkinda(update, context)

    elif data == "settings:disclaimer":
        await query.answer()
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Ayarlara Dön", callback_data="settings:cat_about")]])
        await query.message.reply_text(DISCLAIMER_TEXT, parse_mode=ParseMode.HTML, reply_markup=kb)

    elif data == "settings:reload":
        ai_service.reload()
        await query.answer("🔄 Ayarlar yenilendi!", show_alert=True)
        await cmd_ayarlar(update, context)

    # --- AI ALT MENÜLERİ (SAĞLAYICI, MODEL, ANAHTAR, FALLBACK) ---
    elif data == "settings:prov_menu":
        await query.answer()
        text = """🤖 <b>Aktif Yapay Zekâ Sağlayıcısını Değiştir</b>
━━━━━━━━━━━━━━━━━━━━
Kullanmak istediğiniz yeni sağlayıcıyı seçin:"""
        kb = [
            [InlineKeyboardButton(f"{info['badge']} {info['name']}", callback_data=f"settings:set_prov:{pid}")]
            for pid, info in PROVIDERS.items()
        ]
        kb.append([InlineKeyboardButton("🔙 Yapay Zekâ Ayarlarına Dön", callback_data="settings:cat_ai")])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("settings:set_prov:"):
        new_prov = data.split(":", 2)[2]
        if new_prov in PROVIDERS:
            await database.set_setting("ai_provider", new_prov)
            def_m = PROVIDERS[new_prov]["default_model"]
            await database.set_setting("ai_model", def_m)
            ai_service.reload()

            existing_key = await database.get_setting(f"{new_prov}_api_key")
            if not existing_key and not getattr(config, PROVIDERS[new_prov]["api_key_env"], None):
                context.user_data["awaiting_api_key_provider"] = new_prov
                context.user_data["is_in_wizard"] = False
                await query.answer("Sağlayıcı seçildi!", show_alert=True)
                p_info = PROVIDERS[new_prov]
                await query.message.reply_text(
                    f"⚠️ <b>{p_info['name']}</b> için henüz API anahtarı tanımlanmamış.\n\n"
                    f"Anahtar almak için: {p_info['doc_url']}\n\n"
                    "Lütfen aldığınız API anahtarını mesaj olarak buraya gönderin "
                    "(mesajınız işlendikten sonra güvenlik için otomatik silinecektir):",
                    parse_mode=ParseMode.HTML
                )
            else:
                await query.answer(f"Aktif sağlayıcı {PROVIDERS[new_prov]['name']} yapıldı!", show_alert=True)
                await cmd_ayarlar(update, context)

    elif data == "settings:model_menu":
        await query.answer("Modeller sorgulanıyor...")
        wait_msg = await query.message.reply_text("⏳ <i>Kullanılabilir modeller listeleniyor...</i>", parse_mode=ParseMode.HTML)

        cur_prov = ai_service.provider
        cur_key = ai_service.api_key
        models = await asyncio.to_thread(get_provider_models, cur_prov, cur_key)

        try:
            await wait_msg.delete()
        except Exception:
            pass

        text = f"""📋 <b>{PROVIDERS.get(cur_prov, {}).get('name', cur_prov)} Modelleri</b>
━━━━━━━━━━━━━━━━━━━━
Mevcut model: <code>{html.escape(ai_service.model)}</code>

Kullanmak istediğiniz modele dokunun:"""

        kb = []
        row = []
        for m in models[:14]:
            row.append(InlineKeyboardButton(m, callback_data=f"settings:set_model:{m}"))
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
        kb.append([InlineKeyboardButton("🔙 Yapay Zekâ Ayarlarına Dön", callback_data="settings:cat_ai")])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("settings:set_model:"):
        model_name = data.split(":", 2)[2]
        await database.set_setting("ai_model", model_name)
        ai_service.model = model_name
        await query.answer(f"Model seçildi: {model_name}", show_alert=True)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Yapay Zekâ Ayarlarına Dön", callback_data="settings:cat_ai")]])
        await query.message.reply_text(f"✅ <b>Aktif Model Güncellendi:</b> <code>{html.escape(model_name)}</code>", parse_mode=ParseMode.HTML, reply_markup=kb)

    elif data == "settings:key_menu":
        await query.answer()
        settings = await database.get_all_settings()
        text = """🔑 <b>API Anahtarı Yönetimi</b>
━━━━━━━━━━━━━━━━━━━━
Anahtarını girmek veya güncellemek istediğiniz sağlayıcıya dokunun:"""

        kb = []
        for pid, p_info in PROVIDERS.items():
            k_val = settings.get(f"{pid}_api_key") or getattr(config, p_info["api_key_env"], "")
            kb.append([InlineKeyboardButton(f"{p_info['badge']} {p_info['name']}: {mask_key(k_val)}", callback_data=f"settings:input_key:{pid}")])
        kb.append([InlineKeyboardButton("🔙 Yapay Zekâ Ayarlarına Dön", callback_data="settings:cat_ai")])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("settings:input_key:"):
        prov = data.split(":", 2)[2]
        p_info = PROVIDERS.get(prov)
        if not p_info:
            await query.answer("Geçersiz sağlayıcı.")
            return
        await query.answer()
        context.user_data["awaiting_api_key_provider"] = prov
        context.user_data["is_in_wizard"] = False
        text = f"""🔑 <b>{p_info['name']} API Anahtarını Güncelle</b>
━━━━━━━━━━━━━━━━━━━━
🌐 Anahtar alma adresi:
{p_info['doc_url']}

Lütfen yeni API anahtarını sohbete mesaj olarak gönderin.
🔒 <i>Gönderdiğiniz mesaj güvenlik için işlendikten sonra hemen silinecektir.</i>
Vazgeçmek için /iptal yazabilirsiniz."""

        await query.message.reply_text(text, parse_mode=ParseMode.HTML)

    elif data == "settings:fb_menu":
        await query.answer()
        settings = await database.get_all_settings()
        cur_fb = settings.get("fallback_provider") or "Kapalı"
        text = f"""🔄 <b>Yedek Sağlayıcı (Fallback) Seçimi</b>
━━━━━━━━━━━━━━━━━━━━
Birincil yapay zekâ sağlayıcısı geçici olarak yanıt vermediğinde (örneğin aşırı yoğunluk/503 durumunda) devreye girecek yedek sağlayıcıyı belirleyin.

Mevcut durum: <b>{cur_fb}</b>"""

        kb = [
            [InlineKeyboardButton("❌ Yedek Sağlayıcıyı Kaldır", callback_data="settings:set_fb:none")]
        ]
        for pid, p_info in PROVIDERS.items():
            if pid != ai_service.provider:
                kb.append([InlineKeyboardButton(f"{p_info['badge']} {p_info['name']}", callback_data=f"settings:set_fb:{pid}")])
        kb.append([InlineKeyboardButton("🔙 Yapay Zekâ Ayarlarına Dön", callback_data="settings:cat_ai")])
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("settings:set_fb:"):
        fb_p = data.split(":", 2)[2]
        if fb_p == "none":
            await database.delete_setting("fallback_provider")
            ai_service.fallback_provider = None
            await query.answer("Yedek sağlayıcı kaldırıldı.", show_alert=True)
        else:
            await database.set_setting("fallback_provider", fb_p)
            ai_service.fallback_provider = fb_p
            await query.answer(f"Yedek sağlayıcı: {fb_p}", show_alert=True)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Yapay Zekâ Ayarlarına Dön", callback_data="settings:cat_ai")]])
        await query.message.reply_text(f"🔄 <b>Yedek Sağlayıcı Ayarlandı:</b> {fb_p}", parse_mode=ParseMode.HTML, reply_markup=kb)


@admin_only
async def cmd_vitrin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    apps = app_catalog.get_published_apps(force_refresh=True)
    if not apps:
        await update.message.reply_text("📭 Uygulama kataloğu tanımlı değil veya boş. (.env içinde CATALOG_JSON_PATH ayarlanabilir.)")
        return

    text = f"📱 <b>Uygulama Kataloğu{(' (' + html.escape(config.CATALOG_SITE_URL) + ')') if config.CATALOG_SITE_URL else ''}:</b>\n━━━━━━━━━━━━━━━━━━━━\n"
    for a in apps:
        platforms = a.get("platforms") or "Tümü"
        version = a.get("version") or "1.0.0"
        text += (
            f"• <b>{html.escape(a['title'])}</b> (v{html.escape(version)} - {html.escape(platforms)})\n"
            f"  Detay: {a.get('showcase_url') or '-'}\n\n"
        )
    text += "<i>Not: Katalog her sorguda güncel olarak okunur.</i>"
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

def format_account_card(acc: dict) -> str:
    status_icon = "🟢 Aktif (Taranıyor)" if acc.get("is_active", 1) else "🔴 Pasif (Durduruldu)"
    is_rep = (acc.get("mode") == "report_only")
    mode_label = "📋 Sadece Raporla ve Okundu Yap" if is_rep else "🤖 Tam Asistan (Yanıt Taslaklı)"
    grp_allowed = (acc.get("ignore_groups", 1) == 0)
    grp_label = "🔔 Açık (Grup mailleri işlenir)" if grp_allowed else "🔕 Kapalı (Filtrelenir)"
    sender_name = (acc.get("sender_name") or "").strip() or config.OWNER_FULL_NAME
    return (
        f"📧 <b>E-posta:</b> <code>{html.escape(acc['email_address'])}</code>\n"
        f"👤 <b>Hesap Sahibi / Gönderici:</b> {html.escape(sender_name)}\n"
        f"• <b>Durum:</b> {status_icon}\n"
        f"• <b>Çalışma Modu:</b> {mode_label}\n"
        f"• <b>Grup Bildirimi:</b> {grp_label}\n"
        f"• <b>IMAP:</b> <code>{html.escape(acc['imap_server'])}:{acc['imap_port']}</code> | <b>SMTP:</b> <code>{html.escape(acc['smtp_server'])}:{acc['smtp_port']}</code>"
    )

def get_account_keyboard(acc: dict) -> InlineKeyboardMarkup:
    acc_id = acc["id"]
    is_active = acc.get("is_active", 1)
    status_btn = "🔴 Pasife Al" if is_active else "🟢 Aktif Et"
    is_rep = (acc.get("mode") == "report_only")
    mode_btn = "🔄 Moda Geç: 🤖 Tam Asistan" if is_rep else "🔄 Moda Geç: 📋 Sadece Raporla"
    grp_allowed = (acc.get("ignore_groups", 1) == 0)
    grp_btn = "🔕 Grupları Filtrele" if grp_allowed else "🔔 Grup Maillerini Aç"

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(mode_btn, callback_data=f"btn_mode:{acc_id}")],
        [
            InlineKeyboardButton(status_btn, callback_data=f"btn_status:{acc_id}"),
            InlineKeyboardButton(grp_btn, callback_data=f"btn_grp:{acc_id}")
        ],
        [
            InlineKeyboardButton("✏️ İsim Değiştir", callback_data=f"btn_name:{acc_id}"),
            InlineKeyboardButton("🗑️ Hesabı Sil", callback_data=f"btn_del:{acc_id}")
        ]
    ])

@admin_only
async def cmd_hesaplar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    accounts = await database.get_accounts()
    if not accounts:
        await msg_target.reply_text(
            "📭 Henüz kayıtlı e-posta hesabı bulunmuyor.\n"
            "Yeni hesap eklemek için /hesap_ekle komutunu kullanabilirsiniz.",
            parse_mode=ParseMode.HTML
        )
        return

    await msg_target.reply_text("📋 <b>Kayıtlı E-posta Hesapları ve Ayarları:</b>\n<i>Aşağıdaki butonlara dokunarak modu, durumu veya grup ayarını anında değiştirebilirsiniz.</i>", parse_mode=ParseMode.HTML)
    for acc in accounts:
        await msg_target.reply_text(
            text=format_account_card(acc),
            parse_mode=ParseMode.HTML,
            reply_markup=get_account_keyboard(acc)
        )
    await msg_target.reply_text("➕ Yeni bir hesap eklemek için: /hesap_ekle")

@admin_only
async def cmd_mod_degis(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    acc_id = None
    if args and args[0].isdigit():
        acc_id = int(args[0])
    elif update.message.text.startswith("/mod_degis_"):
        part = update.message.text.split("_")[-1]
        if part.isdigit():
            acc_id = int(part)

    if not acc_id:
        await update.message.reply_text("Kullanım: <code>/mod_degis &lt;hesap_id&gt;</code> (Örn: <code>/mod_degis 1</code>)", parse_mode=ParseMode.HTML)
        return

    acc = await database.get_account(acc_id)
    if not acc:
        await update.message.reply_text(f"❌ ID {acc_id} olan hesap bulunamadı.")
        return

    current_mode = acc.get("mode", "full")
    new_mode = "report_only" if current_mode == "full" else "full"
    await database.update_account_mode(acc_id, new_mode)

    if new_mode == "report_only":
        msg = (
            f"✅ <b>Hesap Modu Güncellendi:</b>\n"
            f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
            f"<b>Yeni Mod:</b> 📋 <b>Sadece Raporla ve Okundu Yap</b>\n\n"
            f"<i>Bu hesaba gelen mailler yalnızca özetlenip okundu işaretlenecektir; gereksiz yanıt taslağı üretilmeyecektir.</i>"
        )
    else:
        msg = (
            f"✅ <b>Hesap Modu Güncellendi:</b>\n"
            f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
            f"<b>Yeni Mod:</b> 🤖 <b>Tam Asistan Modu</b>\n\n"
            f"<i>Bu hesaba gelen özel maillere yapay zekâ yanıt taslağı hazırlayacak ve onay butonları sunacaktır.</i>"
        )
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    durum_kb = None
    if stats['pending_count'] > 0:
        durum_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"📥 Bekleyenleri Gör ({stats['pending_count']})", callback_data="bulk_pending:list"),
            InlineKeyboardButton("🧹 Tümünü Sıfırla", callback_data="bulk_pending:clear_all")
        ]])
    await msg_target.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=durum_kb)

@admin_only
async def cmd_grup_degis(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    acc_id = None
    if args and args[0].isdigit():
        acc_id = int(args[0])
    elif update.message.text.startswith("/grup_degis_"):
        part = update.message.text.split("_")[-1]
        if part.isdigit():
            acc_id = int(part)

    if not acc_id:
        await update.message.reply_text("Kullanım: <code>/grup_degis &lt;hesap_id&gt;</code> (Örn: <code>/grup_degis 1</code>)", parse_mode=ParseMode.HTML)
        return

    acc = await database.get_account(acc_id)
    if not acc:
        await update.message.reply_text(f"❌ ID {acc_id} olan hesap bulunamadı.")
        return

    current_val = acc.get("ignore_groups", 1)
    new_val = 0 if current_val == 1 else 1
    await database.update_account_ignore_groups(acc_id, new_val)

    if new_val == 0:
        desc = "🔔 <b>Açık</b>\n<i>Grup/bülten e-postaları filtrelenmeyecek, normal gelen e-posta gibi anında işlenecektir.</i>"
    else:
        desc = "🔕 <b>Kapalı (Filtreleniyor)</b>\n<i>Grup/bülten e-postaları bireysel gelen kutusunu meşgul etmeyecek; /gruplar altında toplanacaktır.</i>"

    await update.message.reply_text(
        f"✅ <b>Grup Bildirimi Ayarı Güncellendi:</b>\n"
        f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
        f"<b>Durum:</b> {desc}",
        parse_mode=ParseMode.HTML
    )

@admin_only
async def cmd_durum_degis(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    part = text.split("_")[-1]
    if not part.isdigit():
        await update.message.reply_text("Geçersiz hesap ID'si.")
        return
    acc_id = int(part)
    acc = await database.get_account(acc_id)
    if not acc:
        await update.message.reply_text(f"ID {acc_id} olan hesap bulunamadı.")
        return
    new_status = 0 if acc["is_active"] else 1
    await database.toggle_account(acc_id, new_status)
    status_str = "🟢 Aktif" if new_status else "🔴 Pasif"
    await update.message.reply_text(f"Hesap <code>{acc['email_address']}</code> durumu güncellendi: {status_str}", parse_mode=ParseMode.HTML)

@admin_only
async def cmd_hesap_sil(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    acc_id = None
    if args and args[0].isdigit():
        acc_id = int(args[0])
    elif update.message.text.startswith("/hesap_sil_"):
        part = update.message.text.split("_")[-1]
        if part.isdigit():
            acc_id = int(part)

    if not acc_id:
        await update.message.reply_text("Kullanım: <code>/hesap_sil &lt;id&gt;</code> (Örn: <code>/hesap_sil 1</code>)", parse_mode=ParseMode.HTML)
        return

    acc = await database.get_account(acc_id)
    if not acc:
        await update.message.reply_text(f"❌ ID {acc_id} olan hesap bulunamadı.", parse_mode=ParseMode.HTML)
        return

    await database.delete_account(acc_id)
    await update.message.reply_text(f"🗑️ <b>{html.escape(acc['email_address'])}</b> hesabı veritabanından silindi.", parse_mode=ParseMode.HTML)

@admin_only
async def cmd_isim_degistir(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text(
            "ℹ️ <b>Kullanım:</b> <code>/isim_degistir &lt;hesap_id&gt; &lt;Yeni Ad Soyad&gt;</code>\n"
            "<b>Örnek:</b> <code>/isim_degistir 1 Ömer Göktaş</code>\n\n"
            "Hesap ID'lerini görmek için: /hesaplar",
            parse_mode=ParseMode.HTML
        )
        return

    acc_id = int(args[0])
    new_name = " ".join(args[1:]).strip()
    acc = await database.get_account(acc_id)
    if not acc:
        await update.message.reply_text(f"❌ ID {acc_id} olan bir hesap bulunamadı.", parse_mode=ParseMode.HTML)
        return

    await database.update_account_sender_name(acc_id, new_name)
    await update.message.reply_text(
        f"✅ <b>Hesap Sahibi Adı Güncellendi!</b>\n\n"
        f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
        f"<b>Yeni İsim:</b> <b>{html.escape(new_name)}</b>\n\n"
        f"<i>Asistan artık bu hesap için yanıt verirken bu ismi kullanacaktır.</i>",
        parse_mode=ParseMode.HTML
    )

@admin_only
async def cmd_durum(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stats = await database.get_stats()
    cpu_percent = psutil.cpu_percent(interval=0.3)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage('/')
    apps_count = len(app_catalog.get_published_apps())

    msg = (
        "📊 <b>Sistem ve Asistan Durumu</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🤖 <b>Bot Durumu:</b> 🟢 Aktif ve Çalışıyor\n"
        f"🧠 <b>Yapay Zekâ:</b> {PROVIDERS.get(ai_service.provider, {}).get('badge', '🤖')} {PROVIDERS.get(ai_service.provider, {}).get('name', ai_service.provider)} (<code>{ai_service.model}</code>)\n"
        f"📱 <b>Vitrin Uygulamaları:</b> {apps_count} adet yayında\n"
        f"💾 <b>Veritabanı:</b> {stats['db_size_kb']} KB (SQLite WAL Modu)\n"
        f"📧 <b>Hesaplar:</b> {stats['active_accounts']} aktif / {stats['total_accounts']} toplam\n"
        f"⏳ <b>Bekleyen Onaylar:</b> {stats['pending_count']} adet\n"
        f"✅ <b>Gönderilen Yanıtlar:</b> {stats['sent_count']} adet\n"
        f"❌ <b>İptal Edilenler:</b> {stats['cancelled_count']} adet\n"
        f"📬 <b>Kayıtlı İleti Kimlikleri:</b> {stats['processed_count']} adet\n\n"
        "🖥️ <b>Sunucu Kaynakları:</b>\n"
        f"• CPU Kullanımı: %{cpu_percent}\n"
        f"• RAM: %{mem.percent} ({round(mem.used / (1024**2), 1)} MB / {round(mem.total / (1024**2), 1)} MB)\n"
        f"• Disk: %{disk.percent} (Boş: {round(disk.free / (1024**3), 1)} GB)\n"
        f"• Otomatik Kontrol Aralığı: {config.CHECK_INTERVAL} saniye"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

# ConversationHandler for /hesap_ekle
@admin_only
async def start_hesap_ekle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_acc"] = {}
    msg = (
        "➕ <b>Yeni E-posta Hesabı Ekleme Sihirbazı</b>\n\n"
        "Lütfen eklemek istediğiniz e-posta adresini giriniz:\n"
        "<i>(İşlemi iptal etmek için istediğiniz zaman /iptal yazabilirsiniz)</i>"
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(msg, parse_mode=ParseMode.HTML)
    else:
        await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
    return STATE_EMAIL

@admin_only
async def step_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email_text = update.message.text.strip().lower()
    if "@" not in email_text or "." not in email_text:
        await update.message.reply_text("❌ Lütfen geçerli bir e-posta adresi giriniz (Örn: ornek@gmail.com):")
        return STATE_EMAIL

    context.user_data["new_acc"]["email"] = email_text

    msg = (
        f"📧 E-posta: <code>{html.escape(email_text)}</code> kaydedildi.\n\n"
        f"👤 <b>Hesap Sahibinin Adı Soyadı:</b>\n"
        f"(Örn: <code>{html.escape(config.OWNER_FULL_NAME)}</code>)\n\n"
        f"<i>Asistanın e-postalarda temsil edeceği isimdir.\n"
        f"Giden yanıtlarda 'Ben [Ad Soyad]'ın kişisel yapay zekâ asistanıyım' şeklinde kullanılacaktır.</i>\n\n"
        f"Varsayılan adı ({config.OWNER_FULL_NAME}) kullanmak için <b>varsayilan</b> veya <b>gec</b> yazabilirsiniz:"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
    return STATE_NAME

@admin_only
async def step_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if text.lower() in ["varsayilan", "varsayılan", "gec", "geç", "-", ""]:
        sender_name = config.OWNER_FULL_NAME
    else:
        sender_name = text

    context.user_data["new_acc"]["sender_name"] = sender_name
    email_text = context.user_data["new_acc"]["email"]

    default_imap = "imap.gmail.com:993"
    default_smtp = "smtp.gmail.com:587"
    if "outlook" in email_text or "hotmail" in email_text:
        default_imap = "outlook.office365.com:993"
        default_smtp = "smtp.office365.com:587"
    elif "yandex" in email_text:
        default_imap = "imap.yandex.com:993"
        default_smtp = "smtp.yandex.com:465"

    context.user_data["new_acc"]["default_imap"] = default_imap
    context.user_data["new_acc"]["default_smtp"] = default_smtp

    msg = (
        f"👤 Hesap Sahibi: <b>{html.escape(sender_name)}</b>\n\n"
        f"📥 <b>IMAP Sunucu ve Port</b> bilgisini giriniz.\n"
        f"Önerilen varsayılan: <code>{default_imap}</code>\n\n"
        f"Önerileni kullanmak için <b>varsayilan</b> veya <b>gec</b> yazabilirsiniz, "
        f"farklıysa <code>sunucu:port</code> formatında yazınız:"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
    return STATE_IMAP

@admin_only
async def step_imap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    default_imap = context.user_data["new_acc"].get("default_imap", "imap.gmail.com:993")
    
    if text.lower() in ["varsayilan", "varsayılan", "gec", "geç", "ok", "yes"]:
        target = default_imap
    else:
        target = text

    if ":" in target:
        server, port = target.split(":", 1)
        port = int(port.strip()) if port.strip().isdigit() else 993
    else:
        server = target.strip()
        port = 993

    context.user_data["new_acc"]["imap_server"] = server
    context.user_data["new_acc"]["imap_port"] = port

    default_smtp = context.user_data["new_acc"].get("default_smtp", "smtp.gmail.com:587")
    msg = (
        f"📥 IMAP: <code>{html.escape(server)}:{port}</code> olarak ayarlandı.\n\n"
        f"📤 <b>SMTP Sunucu ve Port</b> bilgisini giriniz.\n"
        f"Önerilen varsayılan: <code>{default_smtp}</code>\n\n"
        f"Önerileni kullanmak için <b>varsayilan</b> veya <b>gec</b> yazabilirsiniz, "
        f"farklıysa <code>sunucu:port</code> formatında yazınız:"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
    return STATE_SMTP

@admin_only
async def step_smtp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    default_smtp = context.user_data["new_acc"].get("default_smtp", "smtp.gmail.com:587")
    
    if text.lower() in ["varsayilan", "varsayılan", "gec", "geç", "ok", "yes"]:
        target = default_smtp
    else:
        target = text

    if ":" in target:
        server, port = target.split(":", 1)
        port = int(port.strip()) if port.strip().isdigit() else 587
    else:
        server = target.strip()
        port = 587

    context.user_data["new_acc"]["smtp_server"] = server
    context.user_data["new_acc"]["smtp_port"] = port

    msg = (
        f"📤 SMTP: <code>{html.escape(server)}:{port}</code> olarak ayarlandı.\n\n"
        f"🔑 Lütfen e-posta sağlayıcınızdan aldığınız <b>Uygulama Şifresini (App Password)</b> giriniz:\n\n"
        f"<i>Not: Gmail için Google Hesabı -> Güvenlik -> 2 Adımlı Doğrulama -> Uygulama Şifreleri bölümünden 16 haneli bir şifre üretmelisiniz.</i>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
    return STATE_PASSWORD

@admin_only
async def step_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    password = update.message.text.strip().replace(" ", "")
    # Güvenlik: şifrenin yazıldığı mesajı sohbetten sil
    try:
        await update.message.delete()
        await update.effective_chat.send_message("🔒 Güvenliğiniz için şifrenizi içeren mesaj sohbetten silindi.")
    except Exception:
        await update.effective_chat.send_message("⚠️ Şifre mesajı otomatik silinemedi; lütfen elle silin.")
    acc_data = context.user_data.get("new_acc", {})
    email_addr = acc_data.get("email")
    imap_server = acc_data.get("imap_server")
    imap_port = acc_data.get("imap_port")
    smtp_server = acc_data.get("smtp_server")
    smtp_port = acc_data.get("smtp_port")

    await update.effective_chat.send_message("⏳ <i>Bağlantı ayarları test ediliyor, lütfen bekleyiniz...</i>", parse_mode=ParseMode.HTML)

    ok, err_msg = await asyncio.to_thread(
        mail_service.test_account_connection,
        email_addr, imap_server, imap_port, smtp_server, smtp_port, password
    )

    if not ok:
        await update.effective_chat.send_message(
            f"❌ <b>Bağlantı Başarısız Oldu!</b>\n\n"
            f"<code>{html.escape(err_msg)}</code>\n\n"
            f"Lütfen şifrenizi kontrol edip tekrar giriniz veya vazgeçmek için /iptal yazınız.",
            parse_mode=ParseMode.HTML
        )
        return STATE_PASSWORD

    sender_name = acc_data.get("sender_name", "")
    acc_id = await database.add_account(
        email_address=email_addr,
        imap_server=imap_server,
        imap_port=imap_port,
        smtp_server=smtp_server,
        smtp_port=smtp_port,
        app_password=password,
        check_interval_seconds=config.CHECK_INTERVAL,
        mode="full",
        sender_name=sender_name
    )

    context.user_data.clear()

    mode_keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🤖 Tam Asistan Modu", callback_data=f"set_mode:{acc_id}:full"),
            InlineKeyboardButton("📋 Sadece Raporla ve Okundu Yap", callback_data=f"set_mode:{acc_id}:report_only")
        ]
    ])

    await update.effective_chat.send_message(
        f"✅ <b>Hesap Başarıyla Eklendi ve Doğrulandı!</b>\n\n"
        f"• <b>E-posta:</b> <code>{html.escape(email_addr)}</code>\n"
        f"• <b>Hesap Sahibi:</b> <b>{html.escape(sender_name or config.OWNER_FULL_NAME)}</b>\n"
        f"• <b>IMAP:</b> <code>{html.escape(imap_server)}:{imap_port}</code>\n"
        f"• <b>SMTP:</b> <code>{html.escape(smtp_server)}:{smtp_port}</code>\n\n"
        f"🎯 <b>Şimdi bu hesap için çalışma modunu seçiniz:</b>\n"
        f"• <b>Tam Asistan:</b> Gelen maillere yanıt taslağı hazırlar, onay butonları sunar.\n"
        f"• <b>Sadece Raporla:</b> Maili özetler, Telegram'a iletir ve sunucuda okundu yapar.",
        parse_mode=ParseMode.HTML,
        reply_markup=mode_keyboard
    )
    return ConversationHandler.END

@admin_only
async def cancel_hesap_ekle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("❌ Hesap ekleme işlemi iptal edildi.")
    return ConversationHandler.END

# Inline button callback handler
@admin_only
async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data

    if not data or ":" not in data:
        await query.answer("Geçersiz işlem.")
        return

    action, reply_id_str = data.split(":", 1)

    if action == "dl_q":
        # Format: dl_q:<queue_id>:<idx>
        parts = reply_id_str.split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            q_id = int(parts[0])
            idx = int(parts[1])
            item = await database.get_queue_item_by_id(q_id)
            if item and item.get("attachments_json"):
                try:
                    import json as _json
                    atts = _json.loads(item["attachments_json"])
                    if 0 <= idx < len(atts):
                        att = atts[idx]
                        fpath = att.get("file_path")
                        if fpath and os.path.exists(fpath):
                            await query.answer("📎 Dosya gönderiliyor...")
                            with open(fpath, "rb") as f:
                                await context.bot.send_document(
                                    chat_id=query.message.chat_id,
                                    document=f,
                                    filename=att["filename"],
                                    caption=f"📎 <b>{html.escape(att['filename'])}</b> ({att.get('size_str', '')})",
                                    parse_mode=ParseMode.HTML
                                )
                            return
                except Exception as e_dl:
                    logger.error(f"Download attachment error: {e_dl}")
        await query.answer("Dosya sunucuda bulunamadı veya süresi dolmuş.", show_alert=True)
        return

    # --- HESAP YÖNETİMİ BUTONLARI ---
    if action == "set_mode":
        parts = reply_id_str.split(":")
        if len(parts) == 2 and parts[0].isdigit():
            acc_id = int(parts[0])
            mode = parts[1]
            await database.update_account_mode(acc_id, mode)
            mode_label = "📋 Sadece Raporla ve Okundu Yap" if mode == "report_only" else "🤖 Tam Asistan Modu"
            await query.answer(f"Seçildi: {mode_label}", show_alert=True)
            acc = await database.get_account(acc_id)
            if acc:
                await query.edit_message_text(
                    text=format_account_card(acc) + f"\n\n🎯 <b>Çalışma Modu Belirlendi:</b> {mode_label}\n<i>İstediğiniz zaman aşağıdaki butonlardan değiştirebilirsiniz.</i>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_account_keyboard(acc)
                )
            return

    if action == "btn_mode":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            if acc:
                current_mode = acc.get("mode", "full")
                new_mode = "report_only" if current_mode == "full" else "full"
                await database.update_account_mode(acc_id, new_mode)
                acc["mode"] = new_mode
                mode_label = "📋 Sadece Raporla ve Okundu Yap" if new_mode == "report_only" else "🤖 Tam Asistan Modu"
                await query.answer(f"Yeni Mod: {mode_label}", show_alert=False)
                await query.edit_message_text(
                    text=format_account_card(acc),
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_account_keyboard(acc)
                )
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=f"⚙️ <b>Çalışma Modu Güncellendi ve Kaydedildi:</b>\n"
                         f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
                         f"<b>Yeni Mod:</b> {mode_label}",
                    parse_mode=ParseMode.HTML
                )
                return

    if action == "btn_status":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            if acc:
                new_status = 0 if acc.get("is_active", 1) else 1
                await database.toggle_account(acc_id, new_status)
                acc["is_active"] = new_status
                status_label = "🟢 Aktif (Taranıyor)" if new_status else "🔴 Pasif (Durduruldu)"
                await query.answer(status_label, show_alert=False)
                await query.edit_message_text(
                    text=format_account_card(acc),
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_account_keyboard(acc)
                )
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=f"⚙️ <b>Hesap Durumu Değiştirildi ve Kaydedildi:</b>\n"
                         f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
                         f"<b>Yeni Durum:</b> {status_label}",
                    parse_mode=ParseMode.HTML
                )
                return

    if action == "btn_grp":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            if acc:
                new_val = 0 if acc.get("ignore_groups", 1) == 1 else 1
                await database.update_account_ignore_groups(acc_id, new_val)
                acc["ignore_groups"] = new_val
                grp_label = "🔔 Grup Mailleri Açık (İşlenecek)" if new_val == 0 else "🔕 Grup Mailleri Filtreleniyor"
                await query.answer(grp_label, show_alert=False)
                await query.edit_message_text(
                    text=format_account_card(acc),
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_account_keyboard(acc)
                )
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=f"⚙️ <b>Grup Bildirim Ayarı Güncellendi ve Kaydedildi:</b>\n"
                         f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
                         f"<b>Yeni Durum:</b> {grp_label}",
                    parse_mode=ParseMode.HTML
                )
                return

    if action == "btn_del":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            if acc:
                confirm_kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("⚠️ Evet, Hesabı Sil", callback_data=f"confirm_del:{acc_id}"),
                        InlineKeyboardButton("❌ Vazgeç", callback_data=f"cancel_del:{acc_id}")
                    ]
                ])
                await query.edit_message_text(
                    text=f"⚠️ <b>Hesap Silme Onayı</b>\n\n<code>{html.escape(acc['email_address'])}</code> hesabını silmek istediğinize emin misiniz?",
                    parse_mode=ParseMode.HTML,
                    reply_markup=confirm_kb
                )
                return

    if action == "cancel_del":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            if acc:
                await query.answer("Silme iptal edildi.")
                await query.edit_message_text(
                    text=format_account_card(acc),
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_account_keyboard(acc)
                )
                return

    if action == "btn_name":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            if acc:
                current_name = (acc.get("sender_name") or "").strip() or config.OWNER_FULL_NAME
                context.user_data["editing_sender_name_account_id"] = acc_id
                await query.answer("İsim değiştirme modu aktif", show_alert=False)
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=f"✏️ <b>Hesap Sahibi / Gönderici Adı Güncelleme</b>\n\n"
                         f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
                         f"<b>Mevcut İsim:</b> <b>{html.escape(current_name)}</b>\n\n"
                         f"Lütfen bu hesap için kullanılacak yeni ad ve soyadı yazıp gönderiniz:\n"
                         f"<i>(Örn: <code>Ömer Göktaş</code> - Vazgeçmek için /iptal yazabilirsiniz)</i>",
                    parse_mode=ParseMode.HTML
                )
                return

    if action == "confirm_del":
        if reply_id_str.isdigit():
            acc_id = int(reply_id_str)
            acc = await database.get_account(acc_id)
            email_addr = acc["email_address"] if acc else f"ID {acc_id}"
            await database.delete_account(acc_id)
            await query.answer("Hesap silindi.", show_alert=True)
            await query.edit_message_text(
                text=f"🗑️ <code>{html.escape(email_addr)}</code> hesabı ve bağlantılı verileri başarıyla silindi.",
                parse_mode=ParseMode.HTML,
                reply_markup=None
            )
            return

    if not reply_id_str.isdigit():
        await query.answer("Geçersiz ID.")
        return

    reply_id = int(reply_id_str)
    pending = await database.get_pending_reply(reply_id)

    if not pending:
        await query.answer("Bu kayıt veritabanında bulunamadı.")
        return

    if action == "restore":
        if pending["status"] != "CANCELLED":
            status_tr = "Gönderilmiş" if pending["status"] == "SENT" else "Zaten Beklemede"
            await query.answer(f"Bu kayıt iptal edilmiş durumda değil ({status_tr}).", show_alert=True)
            return

        await database.update_reply_status(reply_id, "PENDING")
        await query.answer("↩️ İptal geri alındı, onay kuyruğuna eklendi!", show_alert=True)

        restore_text = (
            f"↩️ <b>E-posta Onay Kuyruğuna Geri Alındı!</b> (Hesap: <code>{html.escape(pending['email_address'])}</code>)\n"
            f"<b>Kimden:</b> {html.escape(pending['sender'])}\n"
            f"<b>Konu:</b> {html.escape(pending['subject'])}\n\n"
            f"📌 <b>Özet:</b>\n{html.escape(pending['gemini_summary'])}\n\n"
            f"✍️ <b>Önerilen Yanıt:</b>\n{html.escape(safe_html_truncate(pending['draft_reply'], 2500))}"
        )
        try:
            await query.edit_message_text(
                text=restore_text,
                parse_mode=ParseMode.HTML,
                reply_markup=get_approval_keyboard(reply_id)
            )
        except Exception as e:
            logger.error(f"Error updating message after restore: {e}")
        return

    if pending["status"] != "PENDING":
        status_tr = {"SENT": "Gönderilmiş", "SEEN": "Okundu işaretlenmiş",
                     "SENDING": "Şu anda gönderiliyor", "CANCELLED": "İptal Edilmiş"}.get(pending["status"], pending["status"])
        await query.answer(f"Bu e-posta zaten işlem görmüş ({status_tr}).", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if action == "send":
        await query.answer("E-posta gönderiliyor...")
        account = {
            "id": pending["account_id"],
            "email_address": pending["email_address"],
            "smtp_server": pending["smtp_server"],
            "smtp_port": pending["smtp_port"],
            "imap_server": pending["imap_server"],
            "imap_port": pending["imap_port"],
            "app_password": pending["app_password"]
        }

        sent_ok, err_str = await send_pending_safely(pending, pending["draft_reply"])


        if sent_ok:
            await asyncio.to_thread(mail_service.mark_email_as_seen, account, pending["message_id"])
            await database.update_reply_status(reply_id, "SENT")

            orig_escaped = html.escape(query.message.text or "")
            updated_text = (
                f"{orig_escaped}\n\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ <b>YANIT GÖNDERİLDİ</b>\n"
                f"🗓️ <i>{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</i>"
            )
            try:
                await query.edit_message_text(text=updated_text, parse_mode=ParseMode.HTML, reply_markup=None)
            except Exception as e_edit:
                logger.error(f"Could not edit message: {e_edit}")
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass

            # ALWAYS send a new message in chat for screen readers and push notification
            await query.message.reply_text(
                f"✅ <b>E-posta Başarıyla Gönderildi!</b>\n\n"
                f"<b>Alıcı:</b> {html.escape(pending['sender'])}\n"
                f"<b>Konu:</b> {html.escape(pending['subject'] or 'Re:')}\n"
                f"<b>Gönderen Hesap:</b> <code>{html.escape(pending['email_address'])}</code>\n"
                f"🕒 <i>{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</i>",
                parse_mode=ParseMode.HTML
            )
            try:
                await query.answer("✅ E-posta başarıyla gönderildi!", show_alert=True)
            except Exception:
                pass
        else:
            await query.message.reply_text(
                f"❌ <b>Gönderim Hatası:</b>\n<code>{html.escape(err_str)}</code>",
                parse_mode=ParseMode.HTML
            )

    elif action == "regen":
        await query.answer("🔄 Yeni yanıt taslağı üretiliyor, lütfen bekleyiniz...")
        ai_service = AIService()
        new_draft = await asyncio.to_thread(
            ai_service.regenerate_reply,
            pending["sender"],
            pending["subject"],
            pending["incoming_snippet"] or "",
            pending["draft_reply"] or "",
            pending.get("sender_name")
        )

        await database.update_pending_draft(reply_id, new_draft)

        time_str = datetime.now().strftime('%H:%M:%S')
        updated_text = (
            f"📩 <b>Yeni E-posta!</b> (Hesap: <code>{html.escape(pending['email_address'])}</code>)\n"
            f"<b>Kimden:</b> {html.escape(pending['sender'])}\n"
            f"<b>Konu:</b> {html.escape(pending['subject'])}\n\n"
            f"📌 <b>Özet:</b>\n{html.escape(pending['gemini_summary'])}\n\n"
            f"✍️ <b>Önerilen Yanıt (Farklı Tonla Yenilendi - {time_str}):</b>\n{html.escape(safe_html_truncate(new_draft, 2500))}"
        )

        try:
            await query.edit_message_text(
                text=updated_text,
                parse_mode=ParseMode.HTML,
                reply_markup=get_approval_keyboard(reply_id)
            )
        except Exception as e:
            logger.error(f"Error updating message after regen: {e}")

        await query.message.reply_text(
            f"🔄 <b>ID {reply_id} İçin Yeni Yanıt Taslağı Hazırlandı!</b>\n\n"
            f"Yukarıdaki bildirim mesajı yenilenen taslakla güncellendi. Yeni taslağı inceleyip onaylayabilirsiniz.",
            parse_mode=ParseMode.HTML
        )
        try:
            await query.answer("🔄 Yeni yanıt taslağı hazırlandı!", show_alert=True)
        except Exception:
            pass

    elif action == "custom":
        await query.answer()
        context.user_data["custom_reply_id"] = reply_id
        context.user_data["custom_chat_id"] = query.message.chat_id
        context.user_data["custom_message_id"] = query.message.message_id

        prompt_msg = (
            f"✍️ <b>Özel Yanıt Yazma Modu (ID: {reply_id})</b>\n\n"
            f"<b>Alıcı:</b> {html.escape(pending['sender'])}\n"
            f"<b>Konu:</b> {html.escape(pending['subject'] or 'Re:')}\n\n"
            "Lütfen göndermek istediğiniz yanıt metnini doğrudan buraya yazınız.\n"
            f"Yazdığınız metin <code>{html.escape(pending['email_address'])}</code> adresinden karşı tarafa iletilecektir.\n\n"
            "<i>İptal etmek için /iptal yazabilirsiniz.</i>"
        )
        await query.message.reply_text(prompt_msg, parse_mode=ParseMode.HTML)

    elif action == "mark_seen":
        await query.answer("Okundu olarak işaretleniyor...")
        account = {
            "id": pending["account_id"],
            "email_address": pending["email_address"],
            "imap_server": pending["imap_server"],
            "imap_port": pending["imap_port"],
            "app_password": pending["app_password"]
        }
        await asyncio.to_thread(mail_service.mark_email_as_seen, account, pending["message_id"])
        await database.update_reply_status(reply_id, "SEEN")

        orig_escaped = html.escape(query.message.text or "")
        updated_text = (
            f"{orig_escaped}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👁️ <b>OKUNDU OLARAK İŞARETLENDİ</b>\n"
            f"🗓️ <i>{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</i>\n"
            f"<i>(Herhangi bir yanıt gönderilmedi)</i>"
        )
        try:
            await query.edit_message_text(text=updated_text, parse_mode=ParseMode.HTML, reply_markup=None)
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass

        await query.message.reply_text(
            f"👁️ <b>E-posta Okundu Olarak İşaretlendi.</b>\n\n"
            f"<b>Gönderen:</b> {html.escape(pending['sender'])}\n"
            f"<b>Konu:</b> {html.escape(pending['subject'])}\n"
            f"<i>(Herhangi bir yanıt gönderilmedi)</i>",
            parse_mode=ParseMode.HTML
        )
        try:
            await query.answer("👁️ Okundu olarak işaretlendi!", show_alert=True)
        except Exception:
            pass

    elif action == "edit":
        await query.answer()
        context.user_data["editing_reply_id"] = reply_id
        context.user_data["editing_chat_id"] = query.message.chat_id
        context.user_data["editing_message_id"] = query.message.message_id

        prompt_msg = (
            f"✍️ <b>Taslak Düzenleme Modu (ID: {reply_id})</b>\n\n"
            "Lütfen bu e-posta yanıtına eklemek veya değiştirmek istediğiniz talimatı yazınız:\n"
            "<i>(Örn: 'Haftaya çarşamba saat 14:00'te görüşelim de' veya 'Fiyat teklifi sor')</i>\n\n"
            "İptal etmek için /iptal yazabilirsiniz."
        )
        await query.message.reply_text(prompt_msg, parse_mode=ParseMode.HTML)

    elif action == "cancel":
        await query.answer("Yanıt iptal edildi.")
        await database.update_reply_status(reply_id, "CANCELLED")

        orig_escaped = html.escape(query.message.text or "")
        updated_text = (
            f"{orig_escaped}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"❌ <b>YANIT İPTAL EDİLDİ</b>\n"
            f"🗓️ <i>{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</i>\n"
            f"<i>(Yanlışlıkla iptal ettiyseniz aşağıdaki butona basarak geri alabilirsiniz)</i>"
        )
        restore_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("↩️ İptali Geri Al (Yeniden Aç)", callback_data=f"restore:{reply_id}")]
        ])
        try:
            await query.edit_message_text(text=updated_text, parse_mode=ParseMode.HTML, reply_markup=restore_markup)
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=restore_markup)
            except Exception:
                pass
            await query.message.reply_text(
                f"❌ <b>ID {reply_id} yanıtı iptal edildi.</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=restore_markup
            )

# Message handler for custom manual reply or drafting instructions
@admin_only
async def handle_user_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Check natural button clicks from the persistent bottom keyboard
    raw_text = (update.message.text or "").strip().lower()
    if raw_text in ["⚙️ ayarlar", "ayarlar", "ayar"]:
        await cmd_ayarlar(update, context)
        return
    elif raw_text in ["📊 durum", "durum"]:
        await cmd_durum(update, context)
        return
    elif raw_text in ["📬 hesaplar", "hesaplar"]:
        await cmd_hesaplar(update, context)
        return
    elif raw_text in ["📥 bekleyenler", "bekleyenler"]:
        await cmd_bekleyenler(update, context)
        return
    elif raw_text in ["⚡ kontrol et", "kontrol et", "kontrol"]:
        await cmd_kontrol_et(update, context)
        return
    elif raw_text in ["ℹ️ yardım", "yardım", "yardim"]:
        await cmd_start(update, context)
        return

    # 0.5 PRIORITY: Entering / Updating AI API Key
    prov = context.user_data.get("awaiting_api_key_provider")
    if prov:
        try:
            await update.message.delete()
        except Exception:
            pass

        key_input = (update.message.text or "").strip()
        if key_input.lower() in ["/iptal", "iptal"]:
            context.user_data.pop("awaiting_api_key_provider", None)
            context.user_data.pop("is_in_wizard", None)
            await update.message.reply_text("❌ API anahtarı girişi iptal edildi.")
            return

        p_info = PROVIDERS.get(prov, {})
        p_name = p_info.get("name", prov)

        wait_msg = await update.message.reply_text(
            f"⏳ <b>{p_name}</b> API anahtarı test ediliyor ve modeller sorgulanıyor...",
            parse_mode=ParseMode.HTML
        )

        ok, msg, models = await asyncio.to_thread(test_provider_credentials, prov, key_input)
        if not ok:
            try:
                await wait_msg.delete()
            except Exception:
                pass
            await update.message.reply_text(
                f"❌ <b>API Anahtarı Doğrulanamadı!</b>\n\n"
                f"<b>Hata:</b> <i>{html.escape(msg)}</i>\n\n"
                "Lütfen anahtarınızı kontrol edip tekrar gönderin ya da /iptal yazın.",
                parse_mode=ParseMode.HTML
            )
            return

        # Key is valid! Save in SQLite settings table
        await database.set_setting(f"{prov}_api_key", key_input)
        await database.set_setting("ai_provider", prov)

        chosen_model = models[0] if models else p_info.get("default_model", "gemini-2.5-flash")
        await database.set_setting("ai_model", chosen_model)

        # Reload live AI service
        ai_service.reload()

        is_wiz = context.user_data.pop("is_in_wizard", False)
        context.user_data.pop("awaiting_api_key_provider", None)

        try:
            await wait_msg.delete()
        except Exception:
            pass

        kb = []
        row = []
        for m in models[:8]:
            cb = f"{'wizard:set_model' if is_wiz else 'settings:set_model'}:{m}"
            row.append(InlineKeyboardButton(m, callback_data=cb))
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)

        if not is_wiz:
            kb.append([InlineKeyboardButton("⚙️ Ayarlara Dön", callback_data="settings:main")])

        await update.message.reply_text(
            f"✅ <b>API Anahtarı Başarıyla Doğrulandı ve Kaydedildi!</b>\n\n"
            f"<b>Sağlayıcı:</b> {p_name}\n"
            f"<b>Anahtar:</b> <code>{mask_key(key_input)}</code>\n\n"
            f"Varsayılan olarak <code>{chosen_model}</code> modeli seçildi.\n"
            f"Farklı bir model seçmek isterseniz aşağıdan dokunabilirsiniz:",
            reply_markup=InlineKeyboardMarkup(kb),
            parse_mode=ParseMode.HTML
        )
        return

    # 0. PRIORITY: Editing account sender/owner name
    edit_name_acc_id = context.user_data.get("editing_sender_name_account_id")
    if edit_name_acc_id:
        text = update.message.text.strip()
        if text.lower() in ["/iptal", "iptal"]:
            context.user_data.pop("editing_sender_name_account_id", None)
            await update.message.reply_text("❌ İsim değiştirme işlemi iptal edildi.")
            return

        acc = await database.get_account(edit_name_acc_id)
        if not acc:
            context.user_data.pop("editing_sender_name_account_id", None)
            await update.message.reply_text("⚠️ Hesap bulunamadı.")
            return

        new_name = text
        await database.update_account_sender_name(edit_name_acc_id, new_name)
        context.user_data.pop("editing_sender_name_account_id", None)
        await update.message.reply_text(
            f"✅ <b>Hesap Sahibi / Gönderici Adı Güncellendi!</b>\n\n"
            f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
            f"<b>Yeni İsim:</b> <b>{html.escape(new_name)}</b>\n\n"
            f"<i>Asistan artık bu hesap için hazırlayacağı e-posta yanıtlarında ve imzalarda bu ismi kullanacaktır.</i>",
            parse_mode=ParseMode.HTML
        )
        return

    # 1. PRIORITY: Custom manual reply ("Kendim Yaz" mode)
    custom_id = context.user_data.get("custom_reply_id")
    if custom_id:
        custom_text = update.message.text.strip()
        if custom_text.lower() in ["/iptal", "iptal"]:
            context.user_data.pop("custom_reply_id", None)
            context.user_data.pop("custom_chat_id", None)
            context.user_data.pop("custom_message_id", None)
            await update.message.reply_text("❌ Özel yanıt yazma işlemi iptal edildi.")
            return

        pending = await database.get_pending_reply(custom_id)
        if not pending or pending["status"] != "PENDING":
            context.user_data.pop("custom_reply_id", None)
            context.user_data.pop("custom_chat_id", None)
            context.user_data.pop("custom_message_id", None)
            await update.message.reply_text("⚠️ Bu e-posta artık yanıtlanamaz (zaten gönderilmiş veya iptal edilmiş).")
            return

        wait_msg = await update.message.reply_text("📤 <i>Özel yanıtınız e-posta olarak gönderiliyor...</i>", parse_mode=ParseMode.HTML)

        account = {
            "id": pending["account_id"],
            "email_address": pending["email_address"],
            "smtp_server": pending["smtp_server"],
            "smtp_port": pending["smtp_port"],
            "imap_server": pending["imap_server"],
            "imap_port": pending["imap_port"],
            "app_password": pending["app_password"]
        }

        sent_ok, err_str = await send_pending_safely(pending, custom_text, is_custom=True)

        orig_chat_id = context.user_data.pop("custom_chat_id", None)
        orig_msg_id = context.user_data.pop("custom_message_id", None)
        context.user_data.pop("custom_reply_id", None)

        try:
            await wait_msg.delete()
        except Exception:
            pass

        if sent_ok:
            await asyncio.to_thread(mail_service.mark_email_as_seen, account, pending["message_id"])
            await database.update_reply_status(custom_id, "SENT")
            await database.update_pending_draft(custom_id, custom_text)

            if orig_chat_id and orig_msg_id:
                try:
                    updated_text = (
                        f"📩 <b>E-posta Yanıtlandı!</b> (Hesap: <code>{html.escape(pending['email_address'])}</code>)\n"
                        f"<b>Kimden:</b> {html.escape(pending['sender'])}\n"
                        f"<b>Konu:</b> {html.escape(pending['subject'])}\n\n"
                        f"✍️ <b>Gönderilen Özel Yanıt:</b>\n{html.escape(safe_html_truncate(custom_text, 2500))}\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"✅ <b>ÖZEL YANIT BİZZAT GÖNDERİLDİ</b>\n"
                        f"🗓️ <i>{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</i>"
                    )
                    await context.bot.edit_message_text(
                        chat_id=orig_chat_id,
                        message_id=orig_msg_id,
                        text=updated_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=None
                    )
                except Exception as e:
                    logger.debug(f"Could not edit original message: {e}")

            await update.message.reply_text(
                f"✅ <b>Özel yanıtınız başarıyla gönderildi!</b>\n\n"
                f"<b>Alıcı:</b> {html.escape(pending['sender'])}\n"
                f"<b>Konu:</b> {html.escape(pending['subject'] or 'Re:')}",
                parse_mode=ParseMode.HTML
            )
        else:
            await update.message.reply_text(
                f"❌ <b>Gönderim Hatası:</b>\n<code>{html.escape(err_str)}</code>",
                parse_mode=ParseMode.HTML
            )
        return

    # 2. PRIORITY: Edit instruction mode
    editing_id = context.user_data.get("editing_reply_id")
    if editing_id:
        await handle_edit_instruction(update, context)
        return

    # 3. PRIORITY: Natural language text commands (e.g. "mail gönder", "gönder", "onayla", "okundu yap", "durum")
    raw_text = update.message.text.strip()
    lower_text = _re.sub(r"[^\w ]", "", raw_text.replace("İ", "i").replace("I", "ı").lower()).strip()

    # Command: About / Developer info
    if lower_text in {"hakkında", "hakkinda", "about", "seni kim yaptı", "seni kim yapti", "geliştirici kim", "gelistirici kim", "ömer göktaş kimdir", "omer goktas kimdir", "yapımcı", "kim geliştirdi", "iletişim", "iletisim"}:
        await cmd_hakkinda(update, context)
        return

    # Command: Send / Approve pending mail
    if lower_text in {"mail gönder", "mail gonder", "gönder", "gonder", "onayla", "yolla", "maili gönder", "taslağı gönder"}:
        pending = await database.get_latest_pending_reply()
        if not pending:
            await update.message.reply_text(
                "ℹ️ <b>Onay bekleyen herhangi bir e-posta taslağı bulunmuyor.</b>\n\n"
                "Yeni bir e-posta geldiğinde onay butonlarıyla birlikte size bildirilecektir.",
                parse_mode=ParseMode.HTML
            )
            return

        reply_id = pending["id"]
        wait_msg = await update.message.reply_text(
            f"📤 <i>ID {reply_id} yanıtı ({pending['sender']}) gönderiliyor...</i>",
            parse_mode=ParseMode.HTML
        )

        account = {
            "id": pending["account_id"],
            "email_address": pending["email_address"],
            "smtp_server": pending["smtp_server"],
            "smtp_port": pending["smtp_port"],
            "imap_server": pending["imap_server"],
            "imap_port": pending["imap_port"],
            "app_password": pending["app_password"]
        }

        sent_ok, err_str = await send_pending_safely(pending, pending["draft_reply"])


        try:
            await wait_msg.delete()
        except Exception:
            pass

        if sent_ok:
            await asyncio.to_thread(mail_service.mark_email_as_seen, account, pending["message_id"])
            await database.update_reply_status(reply_id, "SENT")
            await update.message.reply_text(
                f"✅ <b>E-posta Başarıyla Gönderildi!</b>\n\n"
                f"<b>Alıcı:</b> {html.escape(pending['sender'])}\n"
                f"<b>Konu:</b> {html.escape(pending['subject'] or 'Re:')}\n"
                f"<b>Gönderen Hesap:</b> <code>{html.escape(pending['email_address'])}</code>\n"
                f"🕒 <i>{datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</i>",
                parse_mode=ParseMode.HTML
            )
        else:
            await update.message.reply_text(
                f"❌ <b>Gönderim Hatası:</b>\n<code>{html.escape(err_str)}</code>",
                parse_mode=ParseMode.HTML
            )
        return

    # Command: Bulk clear all pending
    elif lower_text in {
        "bekleyenleri sıfırla", "bekleyenleri sifirla", "bekleyenleri temizle",
        "bekleyenleri kapat", "tümünü okundu yap", "hepsini okundu yap",
        "tüm bekleyenleri sıfırla", "hepsini sıfırla"
    }:
        await execute_clear_all_pending(update.effective_message, context)
        return

    # Command: Mark seen
    elif lower_text in {"okundu yap", "okundu", "okundu işaretle", "göz ardı et"}:
        pending = await database.get_latest_pending_reply()
        if not pending:
            await update.message.reply_text(
                "ℹ️ Şu anda bekleyen bir e-posta bulunmuyor.",
                parse_mode=ParseMode.HTML
            )
            return
        reply_id = pending["id"]
        account = {
            "id": pending["account_id"],
            "email_address": pending["email_address"],
            "imap_server": pending["imap_server"],
            "imap_port": pending["imap_port"],
            "app_password": pending["app_password"]
        }
        await asyncio.to_thread(mail_service.mark_email_as_seen, account, pending["message_id"])
        await database.update_reply_status(reply_id, "SEEN")
        await update.message.reply_text(
            f"👁️ <b>ID {reply_id} okundu olarak işaretlendi!</b>\n\n"
            f"<b>Gönderen:</b> {html.escape(pending['sender'])}\n"
            f"<b>Konu:</b> {html.escape(pending['subject'])}\n"
            f"<i>(Herhangi bir yanıt gönderilmedi)</i>",
            parse_mode=ParseMode.HTML
        )
        return

    # Command: Regenerate
    elif lower_text in {"yeniden üret", "tekrar üret", "yenile", "yeniden yaz"}:
        pending = await database.get_latest_pending_reply()
        if not pending:
            await update.message.reply_text(
                "ℹ️ Şu anda bekleyen bir e-posta bulunmuyor.",
                parse_mode=ParseMode.HTML
            )
            return
        reply_id = pending["id"]
        wait_msg = await update.message.reply_text(
            f"🔄 <i>ID {reply_id} için yeni yanıt taslağı üretiliyor...</i>",
            parse_mode=ParseMode.HTML
        )
        ai_service = AIService()
        new_draft = await asyncio.to_thread(
            ai_service.regenerate_reply,
            pending["sender"],
            pending["subject"],
            pending["incoming_snippet"] or "",
            pending["draft_reply"] or "",
            pending.get("sender_name")
        )
        await database.update_pending_draft(reply_id, new_draft)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        await update.message.reply_text(
            f"🔄 <b>ID {reply_id} İçin Yeni Yanıt Taslağı:</b>\n\n"
            f"{html.escape(safe_html_truncate(new_draft, 2500))}",
            parse_mode=ParseMode.HTML,
            reply_markup=get_approval_keyboard(reply_id)
        )
        return

    # Default: talk to the assistant in natural language (groups, digests, keywords, archive Q&A ...)
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    await group_assistant.handle_natural_language(
        raw_text, context.bot, safe_send_message,
        pending_handler=lambda: cmd_bekleyenler(update, context),
        help_handler=lambda: cmd_start(update, context),
    )

# Message handler for drafting instructions
@admin_only
async def handle_edit_instruction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    editing_id = context.user_data.get("editing_reply_id")
    if not editing_id:
        return

    instruction = update.message.text.strip()
    if instruction.lower() in ["/iptal", "iptal"]:
        context.user_data.pop("editing_reply_id", None)
        context.user_data.pop("editing_chat_id", None)
        context.user_data.pop("editing_message_id", None)
        await update.message.reply_text("❌ Taslak düzenleme iptal edildi.")
        return

    pending = await database.get_pending_reply(editing_id)
    if not pending or pending["status"] != "PENDING":
        context.user_data.pop("editing_reply_id", None)
        context.user_data.pop("editing_chat_id", None)
        context.user_data.pop("editing_message_id", None)
        await update.message.reply_text("Bu e-posta artık düzenlenemez (zaten gönderilmiş veya iptal edilmiş).")
        return

    wait_msg = await update.message.reply_text("⏳ <i>Talimatınız doğrultusunda yanıt şekillendiriliyor...</i>", parse_mode=ParseMode.HTML)

    ai_service = AIService()
    refined_draft = await asyncio.to_thread(
        ai_service.refine_reply_with_instruction,
        pending["sender"],
        pending["subject"],
        pending["incoming_snippet"] or "",
        pending["draft_reply"] or "",
        instruction,
        pending.get("sender_name")
    )

    await database.update_pending_draft(editing_id, refined_draft)

    orig_chat_id = context.user_data.pop("editing_chat_id", None)
    orig_msg_id = context.user_data.pop("editing_message_id", None)
    context.user_data.pop("editing_reply_id", None)

    notification_text = (
        f"📩 <b>Yeni E-posta!</b> (Hesap: <code>{html.escape(pending['email_address'])}</code>)\n"
        f"<b>Kimden:</b> {html.escape(pending['sender'])}\n"
        f"<b>Konu:</b> {html.escape(pending['subject'])}\n\n"
        f"📌 <b>Özet:</b>\n{html.escape(pending['gemini_summary'])}\n\n"
        f"✍️ <b>Önerilen Yanıt (Talimatınızla Düzenlendi):</b>\n{html.escape(safe_html_truncate(refined_draft, 2500))}"
    )

    if orig_chat_id and orig_msg_id:
        try:
            await context.bot.edit_message_text(
                chat_id=orig_chat_id,
                message_id=orig_msg_id,
                text=notification_text,
                parse_mode=ParseMode.HTML,
                reply_markup=get_approval_keyboard(editing_id)
            )
        except Exception as e:
            logger.debug(f"Could not edit original message: {e}")

    try:
        await wait_msg.delete()
    except Exception:
        pass

    await update.message.reply_text(
        f"✅ <b>Taslak başarıyla güncellendi!</b>\n\n"
        f"✍️ <b>Yeni Yanıt:</b>\n{html.escape(refined_draft)}",
        parse_mode=ParseMode.HTML,
        reply_markup=get_approval_keyboard(editing_id)
    )

# Email checking and autonomous dispatch cycle
# ------------------------------------------------------------------
# PHASE 1 (fetch):  IMAP UNSEEN -> durable SQLite queue -> only THEN mark \Seen
# PHASE 2 (process): queue -> Gemini -> pending_replies -> Telegram -> DONE
# A crash / timeout at ANY point leaves the mail in the queue and it is
# retried next cycle. Nothing fetched can be silently lost anymore.
# ------------------------------------------------------------------
MAX_PROCESS_ATTEMPTS = 3

async def _fetch_phase(bot, acc: dict) -> None:
    acc_key = acc["id"]
    try:
        emails = await asyncio.wait_for(
            asyncio.to_thread(mail_service.fetch_unseen_emails, acc), timeout=90
        )
    except Exception as e:
        fails = _IMAP_FAILS.get(acc_key, 0) + 1
        _IMAP_FAILS[acc_key] = fails
        logger.warning(f"IMAP fetch failed for {acc['email_address']} ({fails}x): {type(e).__name__}: {e}")
        if fails >= IMAP_ALERT_THRESHOLD and acc_key not in _IMAP_ALERTED:
            _IMAP_ALERTED.add(acc_key)
            try:
                await safe_send_message(
                    bot,
                    f"⚠️ <b>E-posta sunucusuna ulaşılamıyor</b>\n"
                    f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
                    f"<b>Ardışık hata:</b> {fails}\n"
                    f"<b>Son hata:</b> <code>{html.escape(str(e)[:200])}</code>\n\n"
                    f"Sistem denemeye devam ediyor; bağlantı düzelince bildirilecek. "
                    f"Uygulama şifresi değiştiyse /hesap_ekle ile güncelleyin."
                )
            except Exception:
                pass
        return

    # Healthy again -> recovery notice
    if acc_key in _IMAP_ALERTED:
        _IMAP_ALERTED.discard(acc_key)
        try:
            await safe_send_message(bot, f"✅ <b>E-posta bağlantısı yeniden sağlandı:</b> <code>{html.escape(acc['email_address'])}</code>")
        except Exception:
            pass
    _IMAP_FAILS[acc_key] = 0

    safe_uids = []
    for m in emails:
        msg_id = m["message_id"]
        try:
            if await database.is_message_processed(acc["id"], msg_id):
                safe_uids.append(m["uid"])
                continue
            if m.get("is_ignored"):
                logger.info(f"🚫 [FİLTRE] '{m['subject']}' | {m['sender']} | {m.get('ignore_reason')}")
                if m.get("group_key"):
                    await group_assistant.store_group_message(
                        m["group_key"], m.get("group_name") or m["group_key"], msg_id,
                        m["sender"], m["subject"], m.get("body") or "")
                await database.mark_message_processed(acc["id"], msg_id)
                safe_uids.append(m["uid"])
                continue
            import json as _json
            att_json = _json.dumps(m.get("attachments") or [], ensure_ascii=False)
            await database.enqueue_incoming(acc["id"], msg_id, m["sender"], m["subject"], m["body"], attachments_json=att_json)
            await database.mark_message_processed(acc["id"], msg_id)
            safe_uids.append(m["uid"])  # persisted -> safe to mark seen
        except Exception as e:
            logger.error(f"Could not persist mail {msg_id}: {e}", exc_info=True)  # stays UNSEEN -> retried

    if safe_uids:
        await asyncio.wait_for(asyncio.to_thread(mail_service.mark_uids_seen, acc, safe_uids), timeout=60)

async def _process_queue_item(bot, item: dict, ai_service) -> bool:
    """Returns True when the item has been fully delivered to the admin."""
    acc = _account_from_pending(item)
    sender, subject, body = item["sender"] or "", item["subject"] or "(Konusuz)", item["body"] or ""

    import json as _json
    attachments = []
    try:
        if item.get("attachments_json"):
            attachments = _json.loads(item["attachments_json"])
    except Exception:
        pass

    is_report_only = (acc.get("mode") == "report_only")

    # Already analyzed in a previous (interrupted) run -> just re-notify
    if item.get("pending_id"):
        pending = await database.get_pending_reply(item["pending_id"])
        if pending:
            att_html = ""
            if attachments:
                att_lines = [f"• <code>{html.escape(a['filename'])}</code> ({a.get('size_str', '')})" for a in attachments]
                att_html = "\n\n📎 <b>Ek Dosyalar:</b>\n" + "\n".join(att_lines)

            await safe_send_message(
                bot,
                f"📩 <b>Yeni E-posta!</b> (Hesap: <code>{html.escape(acc['email_address'])}</code>)\n"
                f"<b>Kimden:</b> {html.escape(sender)}\n<b>Konu:</b> {html.escape(subject)}\n\n"
                f"📌 <b>Özet:</b>\n{html.escape(pending.get('gemini_summary') or '')}{att_html}\n\n"
                f"✍️ <b>Önerilen Yanıt:</b>\n{html.escape(safe_html_truncate(pending.get('draft_reply') or '', 2500))}",
                reply_markup=get_approval_keyboard(pending["id"], attachments=attachments, queue_id=item["id"]),
            )
            return True

    # --- SADECE RAPORLA VE OKUNDU YAP MODU ---
    if is_report_only:
        ai_res = await asyncio.wait_for(
            asyncio.to_thread(ai_service.analyze_email, sender, subject, body, attachments=attachments, report_only=True, owner_name=acc.get("sender_name")),
            timeout=60
        )
        summary = ai_res.get("summary", "") or f"{subject} ({sender})"

        att_html = ""
        kb = None
        if attachments:
            att_lines = [f"• <code>{html.escape(a['filename'])}</code> ({a.get('size_str', '')})" for a in attachments]
            att_html = "\n\n📎 <b>Ek Dosyalar:</b>\n" + "\n".join(att_lines)
            buttons = []
            for idx, a in enumerate(attachments[:3]):
                if a.get("file_path") and os.path.exists(a["file_path"]):
                    btn_name = a.get("filename") or "Ek Dosya"
                    if len(btn_name) > 24:
                        btn_name = btn_name[:21] + "..."
                    buttons.append([InlineKeyboardButton(f"📎 {btn_name} İndir", callback_data=f"dl_q:{item['id']}:{idx}")])
            if buttons:
                kb = InlineKeyboardMarkup(buttons)

        await safe_send_message(
            bot,
            f"📋 <b>[Rapor - Okundu]</b> (Hesap: <code>{html.escape(acc['email_address'])}</code>)\n"
            f"<b>Kimden:</b> {html.escape(sender)}\n<b>Konu:</b> {html.escape(subject)}\n\n"
            f"📌 <b>Özet:</b>\n{html.escape(summary)}{att_html}",
            reply_markup=kb
        )
        return True

    # --- TAM ASİSTAN MODU ---
    force_fallback = (item.get("attempts") or 0) >= MAX_PROCESS_ATTEMPTS - 1
    if force_fallback:
        from ai_service import fallback_reply
        fallback_text = fallback_reply(acc.get("sender_name"))
        ai_res = {"summary": f"{subject} konulu e-posta ({sender}).", "reply_body": fallback_text,
                  "auto_send": False, "requested_app": None,
                  "error_note": f"⚠️ Yapay zekâ {MAX_PROCESS_ATTEMPTS} denemede yanıt üretemedi; standart şablon kullanıldı. Son hata: {item.get('last_error') or '-'}"}
    else:
        ai_res = await asyncio.wait_for(
            asyncio.to_thread(ai_service.analyze_email, sender, subject, body, attachments=attachments, report_only=False, owner_name=acc.get("sender_name")),
            timeout=120
        )

    summary = ai_res.get("summary", "") or f"{subject} ({sender})"
    reply_body = ai_res.get("reply_body", "") or ""
    requested_app = ai_res.get("requested_app")
    auto_send = bool(ai_res.get("auto_send", False))
    error_note = ai_res.get("error_note")

    pending_id = await database.add_pending_reply(
        account_id=item["account_id"], message_id=item["message_id"], sender=sender, subject=subject,
        incoming_snippet=body[:500], gemini_summary=summary, draft_reply=reply_body,
    )
    await database.set_queue_pending_id(item["id"], pending_id)

    if auto_send and reply_body:
        logger.info(f"🚀 Auto-reply triggered for '{subject}' from '{sender}' (app: {requested_app})")
        pending = await database.get_pending_reply(pending_id)
        sent_ok, err_str = await send_pending_safely(pending, reply_body)
        if sent_ok:
            await safe_send_message(
                bot,
                f"🚀 <b>[Otomatik Yanıt Gönderildi]</b>\n"
                f"<b>Hesap:</b> <code>{html.escape(acc['email_address'])}</code>\n"
                f"<b>Kimden:</b> {html.escape(sender)}\n<b>Konu:</b> {html.escape(subject)}\n"
                f"<b>İşlem:</b> <i>{html.escape(requested_app or 'Uygulama / Vitrin')}</i> için bağlantı iletildi.\n\n"
                f"📌 <b>Özet:</b>\n{html.escape(summary)}\n\n"
                f"✍️ <b>İletilen Yanıt:</b>\n{html.escape(safe_html_truncate(reply_body, 2500))}"
            )
            return True
        logger.error(f"Auto-send failed: {err_str}. Falling back to manual approval.")
        error_note = f"⚠️ Otomatik gönderim başarısız: {err_str[:150]}. Lütfen manuel onaylayın."

    att_html = ""
    if attachments:
        att_lines = [f"• <code>{html.escape(a['filename'])}</code> ({a.get('size_str', '')})" for a in attachments]
        att_html = "\n\n📎 <b>Ek Dosyalar:</b>\n" + "\n".join(att_lines)

    note_html = f"\n\n<i>{html.escape(error_note)}</i>" if error_note else ""
    await safe_send_message(
        bot,
        f"📩 <b>Yeni E-posta!</b> (Hesap: <code>{html.escape(acc['email_address'])}</code>)\n"
        f"<b>Kimden:</b> {html.escape(sender)}\n<b>Konu:</b> {html.escape(subject)}\n\n"
        f"📌 <b>Özet:</b>\n{html.escape(summary)}{att_html}\n\n"
        f"✍️ <b>Önerilen Yanıt:</b>\n{html.escape(safe_html_truncate(reply_body, 2500))}{note_html}",
        reply_markup=get_approval_keyboard(pending_id, attachments=attachments, queue_id=item["id"]),
    )
    return True

async def _process_phase(bot) -> int:
    items = await database.get_queued_items(limit=5)
    if not items:
        return 0
    ai_service = AIService()
    done = 0
    for item in items:
        try:
            if await _process_queue_item(bot, item, ai_service):
                await database.mark_queue_done(item["id"])
                done += 1
        except Exception as e:
            attempts = await database.mark_queue_failed_attempt(item["id"], f"{type(e).__name__}: {e}")
            logger.error(f"Queue item {item['id']} failed (attempt {attempts}): {e}", exc_info=True)
            if attempts >= MAX_PROCESS_ATTEMPTS + 2:
                # Last resort: never drop silently; tell the admin and close the item.
                try:
                    await safe_send_message(
                        bot,
                        f"❗ <b>Bir e-posta işlenemedi</b>\n<b>Kimden:</b> {html.escape(item.get('sender') or '')}\n"
                        f"<b>Konu:</b> {html.escape(item.get('subject') or '')}\n"
                        f"<b>Hata:</b> <code>{html.escape(str(e)[:200])}</code>\n"
                        f"Lütfen gelen kutunuzdan manuel kontrol edin."
                    )
                    await database.mark_queue_done(item["id"])
                except Exception:
                    pass
    return done

async def check_emails_cycle(bot) -> int:
    if _CYCLE_LOCK.locked():
        logger.info("Previous mail cycle still running; skipping this tick.")
        return 0
    async with _CYCLE_LOCK:
        accounts = await database.get_accounts(active_only=True)
        for acc in accounts:
            try:
                await _fetch_phase(bot, acc)
            except Exception as e:
                logger.error(f"Fetch phase error for {acc.get('email_address')}: {e}", exc_info=True)
        done = await _process_phase(bot)
        try:
            await group_assistant.run_scheduled(bot, safe_send_message)
        except Exception as e:
            logger.error(f"Group assistant scheduler error: {e}", exc_info=True)
        return done

@admin_only
async def cmd_kontrol_et(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    if _CYCLE_LOCK.locked():
        await msg_target.reply_text("⏳ Şu anda otomatik tarama zaten çalışıyor, sonuçlar birazdan gelecek.")
        return
    await msg_target.reply_text("🔍 <i>E-posta hesapları taranıyor, lütfen bekleyiniz...</i>", parse_mode=ParseMode.HTML)
    count = await check_emails_cycle(context.bot)
    if count == 0:
        await update.message.reply_text("✅ Tarama tamamlandı. Yeni okunmamış e-posta bulunamadı.")
    else:
        await update.message.reply_text(f"✅ Tarama tamamlandı. <b>{count}</b> adet e-posta işlendi.", parse_mode=ParseMode.HTML)

@admin_only
async def cmd_iptaller(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cancelled = await database.get_cancelled_replies(limit=10)
    if not cancelled:
        await update.message.reply_text("📭 İptal edilmiş herhangi bir e-posta yanıtı bulunmuyor.")
        return

    text = "📋 <b>Son İptal Edilen Yanıtlar:</b>\n━━━━━━━━━━━━━━━━━━━━\n"
    for r in cancelled:
        snippet = (r.get("incoming_snippet") or "")[:100].replace("\n", " ")
        text += (
            f"• <b>ID: {r['id']}</b> | Kimden: {html.escape(r.get('sender') or '')}\n"
            f"  Konu: {html.escape(r.get('subject') or '(Konusuz)')}\n"
            f"  👉 Geri Almak İçin: /geri_al_{r['id']}\n\n"
        )
    text += "<i>Bir e-postayı onay kuyruğuna geri almak için yukarıdaki mavi /geri_al_... linkine tıklayabilir veya <code>/geri_al &lt;id&gt;</code> yazabilirsiniz.</i>"
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

@admin_only
async def cmd_geri_al(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    reply_id = None
    if args and args[0].isdigit():
        reply_id = int(args[0])
    elif update.message.text.startswith("/geri_al_"):
        part = update.message.text.split("_")[-1]
        if part.isdigit():
            reply_id = int(part)

    if not reply_id:
        await update.message.reply_text(
            "Kullanım: <code>/geri_al &lt;id&gt;</code> (Örn: <code>/geri_al 7</code>)\n"
            "İptal edilen tüm mailleri listelemek için: /iptaller",
            parse_mode=ParseMode.HTML
        )
        return

    pending = await database.get_pending_reply(reply_id)
    if not pending:
        await update.message.reply_text(f"❌ ID {reply_id} olan kayıt veritabanında bulunamadı.")
        return

    if pending["status"] == "SENT":
        await update.message.reply_text(f"⚠️ ID {reply_id} yanıtı zaten gönderilmiş, geri alınamaz.")
        return

    await database.update_reply_status(reply_id, "PENDING")

    restore_text = (
        f"↩️ <b>E-posta Onay Kuyruğuna Geri Alındı! (ID: {reply_id})</b>\n"
        f"<b>Hesap:</b> <code>{html.escape(pending['email_address'])}</code>\n"
        f"<b>Kimden:</b> {html.escape(pending['sender'])}\n"
        f"<b>Konu:</b> {html.escape(pending['subject'])}\n\n"
        f"📌 <b>Özet:</b>\n{html.escape(pending['gemini_summary'])}\n\n"
        f"✍️ <b>Önerilen Yanıt:</b>\n{html.escape(safe_html_truncate(pending['draft_reply'], 2500))}"
    )

    await update.message.reply_text(
        text=restore_text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_approval_keyboard(reply_id)
    )

async def execute_clear_all_pending(msg_target, context: ContextTypes.DEFAULT_TYPE):
    cleared_ids = await database.clear_all_pending_replies()
    if not cleared_ids:
        await msg_target.reply_text("📭 Sıfırlanacak bekleyen e-posta taslağı bulunmuyor.")
        return
    context.bot_data["last_cleared_pending_ids"] = cleared_ids
    count = len(cleared_ids)
    undo_kb = InlineKeyboardMarkup([[
        InlineKeyboardButton(f"↩️ Yanlışlıkla Bastıysan Geri Al ({count} Adet)", callback_data="bulk_pending:undo")
    ]])
    await msg_target.reply_text(
        f"🧹 <b>Bekleyen Tüm Taslaklar Sıfırlandı!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Toplam <b>{count}</b> adet bekleyen e-posta taslağı <b>yanıt verilmeyecek (okundu)</b> olarak işaretlendi ve bekleyenler listesi temizlendi.\n\n"
        f"<i>(Karşı tarafa hiçbir e-posta yanıtı gönderilmedi.)</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=undo_kb
    )

@admin_only
async def cmd_bekleyenleri_sifirla(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    await execute_clear_all_pending(msg_target, context)

@admin_only
async def handle_bulk_pending_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""

    if data == "bulk_pending:clear_all":
        cleared_ids = await database.clear_all_pending_replies()
        if not cleared_ids:
            await query.answer("📭 Bekleyen taslak zaten yok.", show_alert=True)
            return
        context.bot_data["last_cleared_pending_ids"] = cleared_ids
        count = len(cleared_ids)
        await query.answer(f"🧹 {count} bekleyen taslak sıfırlandı!", show_alert=False)
        undo_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(f"↩️ Yanlışlıkla Bastıysan Geri Al ({count} Adet)", callback_data="bulk_pending:undo")
        ]])
        await query.message.reply_text(
            f"🧹 <b>Bekleyen Tüm Taslaklar Sıfırlandı!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Toplam <b>{count}</b> adet bekleyen e-posta taslağı <b>yanıt verilmeyecek (okundu)</b> olarak işaretlendi ve bekleyenler listesi temizlendi.\n\n"
            f"<i>(Karşı tarafa hiçbir e-posta yanıtı gönderilmedi.)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=undo_kb
        )

    elif data == "bulk_pending:undo":
        ids = context.bot_data.pop("last_cleared_pending_ids", None)
        if not ids:
            await query.answer("ℹ️ Geri alınacak bir sıfırlama işlemi bulunamadı.", show_alert=True)
            return
        restored = await database.restore_pending_replies(ids)
        await query.answer(f"↩️ {restored} taslak geri yüklendi!", show_alert=False)
        try:
            await query.edit_message_text(
                f"↩️ <b>Sıfırlama İşlemi Geri Alındı!</b>\n\n"
                f"Toplam <b>{restored}</b> adet e-posta taslağı tekrar bekleyenler kuyruğuna geri yüklendi.\n"
                f"Görmek için /bekleyenler yazabilirsiniz.",
                parse_mode=ParseMode.HTML,
                reply_markup=None
            )
        except Exception:
            await query.message.reply_text(
                f"↩️ <b>Sıfırlama İşlemi Geri Alındı!</b> ({restored} taslak geri yüklendi.)",
                parse_mode=ParseMode.HTML
            )

    elif data == "bulk_pending:list":
        await query.answer()
        await cmd_bekleyenler(update, context)

@admin_only
async def cmd_bekleyenler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    total_pending = await database.get_pending_count()
    items = await database.get_pending_list(limit=10)
    if not items or total_pending == 0:
        await msg_target.reply_text("📭 Onay bekleyen e-posta taslağı yok.")
        return

    clear_btn_kb = InlineKeyboardMarkup([[
        InlineKeyboardButton(f"🧹 Tüm Bekleyenleri Sıfırla / Yanıtlama ({total_pending} Adet)", callback_data="bulk_pending:clear_all")
    ]])

    if total_pending > len(items):
        header_txt = (
            f"📋 <b>Onay bekleyen toplam {total_pending} taslak bulunuyor</b> "
            f"(en yeni {len(items)} tanesi aşağıda gösteriliyor).\n"
            f"Her birinin altındaki butonlarla işlem yapabilir veya tümünü tek tuşla sıfırlayabilirsiniz:"
        )
    else:
        header_txt = (
            f"📋 <b>Onay bekleyen {total_pending} taslak</b> (en yeniden eskiye).\n"
            f"Her birinin altındaki butonlarla işlem yapabilir veya tümünü tek tuşla sıfırlayabilirsiniz:"
        )

    await msg_target.reply_text(header_txt, parse_mode=ParseMode.HTML, reply_markup=clear_btn_kb)

    for p in items:
        text = (
            f"🆔 <b>ID {p['id']}</b> | 🗓️ {html.escape(str(p.get('created_at') or ''))}\n"
            f"<b>Kimden:</b> {html.escape(p.get('sender') or '')}\n"
            f"<b>Konu:</b> {html.escape(p.get('subject') or '(Konusuz)')}\n\n"
            f"📌 <b>Özet:</b>\n{html.escape(p.get('gemini_summary') or '')}\n\n"
            f"✍️ <b>Önerilen Yanıt:</b>\n{html.escape(safe_html_truncate(p.get('draft_reply') or '', 2500))}"
        )
        try:
            await msg_target.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=get_approval_keyboard(p["id"]))
        except BadRequest:
            await msg_target.reply_text(_strip_html(text)[:4000], reply_markup=get_approval_keyboard(p["id"]))

    if len(items) >= 2:
        await msg_target.reply_text(
            f"🧹 <b>Toplu İşlem:</b> Bekleyen tüm <b>{total_pending}</b> e-postaya yanıt vermeyecekseniz "
            f"yukarı çıkmadan buradan tek tuşla sıfırlayabilirsiniz:",
            parse_mode=ParseMode.HTML,
            reply_markup=clear_btn_kb
        )

@admin_only
async def cmd_iptal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    had = False
    for k in ("custom_reply_id", "custom_chat_id", "custom_message_id",
              "editing_reply_id", "editing_chat_id", "editing_message_id",
              "editing_sender_name_account_id"):
        if context.user_data.pop(k, None) is not None:
            had = True
    await update.message.reply_text("❌ Aktif işlem / düzenleme modu iptal edildi." if had else "ℹ️ İptal edilecek aktif bir işlem yok.")

@admin_only
async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"❓ Bilinmeyen komut: {update.message.text.split()[0]}\n\n"
        "Kullanılabilir komutlar:\n"
        "/bekleyenler - Onay bekleyen taslaklar\n"
        "/gruplar - Gruplar ve modları\n"
        "/ozet - Grup özetini şimdi gönder\n"
        "/kelimeler - Anahtar kelime alarmları\n"
        "/rapor - Günlük rapor\n"
        "/kontrol_et - Gelen kutusunu şimdi tara\n"
        "/durum - Sistem durumu\n"
        "/iptaller - İptal edilen yanıtlar\n"
        "/hesaplar - E-posta hesapları\n"
        "/vitrin - Uygulama kataloğu\n"
        "/yardim - Tüm yardım"
    )

# ===================== GROUP ASSISTANT COMMANDS =====================
@admin_only
async def cmd_gruplar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    groups = await group_assistant.get_groups()
    if not groups:
        await msg_target.reply_text(
            "📭 Henüz kayıtlı grup yok. Gruplardan e-posta geldikçe burada otomatik olarak listelenecek.")
        return
    interval = await group_assistant.get_setting("digest_interval_hours")
    qs = int(await group_assistant.get_setting("quiet_start"))
    qe = int(await group_assistant.get_setting("quiet_end"))
    await update.message.reply_text(
        f"📚 <b>Takip edilen {len(groups)} grup</b>\n"
        f"Özet sıklığı: {interval} saatte bir • Sessiz saatler: {qs:02d}:00–{qe:02d}:00\n"
        f"Her grubun altındaki butonla modunu değiştirebilirsiniz.",
        parse_mode=ParseMode.HTML)
    for g in groups:
        await update.message.reply_text(
            f"<b>{html.escape(g['name'] or g['group_key'])}</b>\n"
            f"Mod: {group_assistant.MODES.get(g['mode'], g['mode'])} • Son 24 saat: {g.get('last24', 0)} ileti",
            parse_mode=ParseMode.HTML,
            reply_markup=group_assistant.group_mode_keyboard(g["group_key"], g["mode"]))

@admin_only
async def cmd_ozet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📰 <i>Grup özeti hazırlanıyor...</i>", parse_mode=ParseMode.HTML)
    await group_assistant.build_and_send_digest(context.bot, safe_send_message, manual=True)

@admin_only
async def cmd_kelimeler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg_target = update.effective_message or (update.callback_query.message if update.callback_query else None)
    kws = await group_assistant.get_keywords()
    await msg_target.reply_text(
        "🔔 <b>Takip edilen anahtar kelimeler</b>\n"
        + ("\n".join(f"• {html.escape(k)}" for k in kws) or "(yok)")
        + "\n\nBu kelimeler herhangi bir grupta geçerse (sessizdeki gruplar dahil) anında haber verilir.\n"
          "Eklemek/çıkarmak için yazmanız yeterli: “Örnek Uygulama kelimesini de takip et” veya “Örnek Uygulama'yı takipten çıkar”.",
        parse_mode=ParseMode.HTML)

@admin_only
async def cmd_rapor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await group_assistant.build_morning_report(context.bot, safe_send_message)

@admin_only
async def handle_group_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        _, mode, sid = query.data.split(":", 2)
    except ValueError:
        await query.answer("Geçersiz işlem.")
        return
    g = await group_assistant.resolve_short_id(sid)
    if not g or mode not in group_assistant.MODES:
        await query.answer("Grup bulunamadı.", show_alert=True)
        return
    await group_assistant.set_group_mode(g["group_key"], mode)
    label = group_assistant.MODES[mode]
    await query.answer(f"{g['name']} → {label}", show_alert=True)
    try:
        await query.edit_message_reply_markup(reply_markup=group_assistant.group_mode_keyboard(g["group_key"], mode))
    except Exception:
        pass
    await query.message.reply_text(f"✅ <b>{html.escape(g['name'])}</b> grubu artık {label} modunda.", parse_mode=ParseMode.HTML)

def setup_bot_handlers(application: Application):
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("hesap_ekle", start_hesap_ekle), CallbackQueryHandler(start_hesap_ekle, pattern=r"^settings:acc_add$")],
        states={
            STATE_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, step_email)],
            STATE_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, step_name)],
            STATE_IMAP: [MessageHandler(filters.TEXT & ~filters.COMMAND, step_imap)],
            STATE_SMTP: [MessageHandler(filters.TEXT & ~filters.COMMAND, step_smtp)],
            STATE_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, step_password)],
        },
        fallbacks=[CommandHandler("iptal", cancel_hesap_ekle)],
    )

    application.add_handler(conv_handler)
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("yardim", cmd_start))
    application.add_handler(CommandHandler(["kurulum", "setup"], cmd_kurulum))
    application.add_handler(CommandHandler(["ayarlar", "settings"], cmd_ayarlar))
    application.add_handler(CallbackQueryHandler(handle_wizard_callback, pattern=r"^wizard:"))
    application.add_handler(CallbackQueryHandler(handle_settings_callback, pattern=r"^settings:"))
    application.add_handler(CommandHandler(["hakkinda", "about"], cmd_hakkinda))
    application.add_handler(CommandHandler("vitrin", cmd_vitrin))
    application.add_handler(CommandHandler("hesaplar", cmd_hesaplar))
    application.add_handler(CommandHandler("durum", cmd_durum))
    application.add_handler(CommandHandler("kontrol_et", cmd_kontrol_et))
    application.add_handler(CommandHandler("bekleyenler", cmd_bekleyenler))
    application.add_handler(CommandHandler("bekleyenleri_sifirla", cmd_bekleyenleri_sifirla))
    application.add_handler(CallbackQueryHandler(handle_bulk_pending_callback, pattern=r"^bulk_pending:"))
    application.add_handler(CommandHandler("iptal", cmd_iptal))
    application.add_handler(CommandHandler("gruplar", cmd_gruplar))
    application.add_handler(CommandHandler("ozet", cmd_ozet))
    application.add_handler(CommandHandler("kelimeler", cmd_kelimeler))
    application.add_handler(CommandHandler("rapor", cmd_rapor))
    application.add_handler(CallbackQueryHandler(handle_group_callback, pattern=r"^gmode:"))
    application.add_handler(CallbackQueryHandler(handle_about_callback, pattern=r"^about:"))
    application.add_handler(CommandHandler("iptaller", cmd_iptaller))
    application.add_handler(CommandHandler("geri_al", cmd_geri_al))
    application.add_handler(MessageHandler(filters.Regex(r"^/geri_al_\d+"), cmd_geri_al))
    application.add_handler(CommandHandler("hesap_sil", cmd_hesap_sil))
    application.add_handler(MessageHandler(filters.Regex(r"^/hesap_sil_\d+"), cmd_hesap_sil))
    application.add_handler(MessageHandler(filters.Regex(r"^/durum_degis_\d+"), cmd_durum_degis))
    application.add_handler(CommandHandler("mod_degis", cmd_mod_degis))
    application.add_handler(MessageHandler(filters.Regex(r"^/mod_degis_\d+"), cmd_mod_degis))
    application.add_handler(CommandHandler("grup_degis", cmd_grup_degis))
    application.add_handler(MessageHandler(filters.Regex(r"^/grup_degis_\d+"), cmd_grup_degis))
    application.add_handler(CommandHandler("isim_degistir", cmd_isim_degistir))
    application.add_handler(MessageHandler(filters.Regex(r"^/isim_degistir_\d+"), cmd_isim_degistir))
    application.add_handler(CallbackQueryHandler(handle_callback_query))
    application.add_error_handler(global_error_handler)
    
    # Text handler for custom replies and edit instructions (must be after command/conversation handlers)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_user_text_input))
    # Catch-all: any unregistered /command gets an answer instead of silence
    application.add_handler(MessageHandler(filters.COMMAND, cmd_unknown))
