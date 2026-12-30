import json
import logging
import re
import httpx
from google import genai
from google.genai import types
import config
import app_catalog
import database

logger = logging.getLogger(__name__)

PROVIDERS = {
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini",
        "badge": "🤖",
        "description": "Google'ın resmi modelleri (Ücretsiz kota ile başlanabilir)",
        "default_model": "gemini-3.1-flash-lite",
        "fallback_models": ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash"],
        "api_key_env": "GEMINI_API_KEY",
        "doc_url": "https://aistudio.google.com/app/apikey"
    },
    "groq": {
        "id": "groq",
        "name": "Groq",
        "badge": "⚡",
        "description": "Ultra hızlı ve tamamen ÜCRETSİZ açık kaynak modeller (Llama 3.3, Mixtral)",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "fallback_models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "mixtral-8x7b-32768"],
        "api_key_env": "GROQ_API_KEY",
        "doc_url": "https://console.groq.com/keys"
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "badge": "🧠",
        "description": "GPT-4o, GPT-4o-mini endüstri standardı yapay zekâ modelleri",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "fallback_models": ["gpt-4o-mini", "gpt-4o"],
        "api_key_env": "OPENAI_API_KEY",
        "doc_url": "https://platform.openai.com/api-keys"
    },
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "badge": "🔮",
        "description": "Yüksek akıl yürütme kabiliyeti ve ekonomik fiyatlandırma",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "fallback_models": ["deepseek-chat", "deepseek-reasoner"],
        "api_key_env": "DEEPSEEK_API_KEY",
        "doc_url": "https://platform.deepseek.com/api_keys"
    },
    "claude": {
        "id": "claude",
        "name": "Anthropic Claude",
        "badge": "🎭",
        "description": "Claude 3.5 Sonnet / Haiku doğal dil kalitesi yüksek modeller",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-3-5-haiku-20241022",
        "fallback_models": ["claude-3-5-haiku-20241022", "claude-3-5-sonnet-20241022"],
        "api_key_env": "ANTHROPIC_API_KEY",
        "doc_url": "https://console.anthropic.com/settings/keys"
    }
}


def mask_key(key: str) -> str:
    """API anahtarını ekranda güvenli göstermek için maskeler."""
    if not key:
        return "(Tanımlı Değil)"
    k = str(key).strip()
    if len(k) <= 8:
        return "****"
    return f"{k[:4]}...{k[-4:]}"


def turkish_possessive(name: str) -> str:
    """
    İsim için Türkçe ünlü uyumuna uygun iyelik eki üretir.
    Örn: 'Ömer Göktaş' -> "Ömer Göktaş'ın", 'Ali' -> "Ali'nin", 'Ebru' -> "Ebru'nun"
    """
    name = (name or "").strip()
    if not name:
        return "hesap sahibinin"

    clean_name = name.rstrip(".,;:!?'\"")
    if not clean_name:
        return f"{name}'in"

    vowels = "aeıioöuüAEIİOÖUÜ"
    last_char = clean_name[-1].lower()

    last_vowel = None
    for ch in reversed(clean_name):
        if ch in vowels:
            last_vowel = ch.lower()
            break

    if not last_vowel:
        return f"{clean_name}'in"

    is_last_char_vowel = last_char in vowels

    if last_vowel in "aı":
        suffix = "nın" if is_last_char_vowel else "ın"
    elif last_vowel in "ei":
        suffix = "nin" if is_last_char_vowel else "in"
    elif last_vowel in "ou":
        suffix = "nun" if is_last_char_vowel else "un"
    elif last_vowel in "öü":
        suffix = "nün" if is_last_char_vowel else "ün"
    else:
        suffix = "in"

    return f"{clean_name}'{suffix}"


def signature_block(owner_name: str = None) -> str:
    owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
    lines = [
        "Saygılarımla,",
        f"{owner} Kişisel Yapay Zekâ Asistanı"
    ]
    if config.SIGNATURE_URL:
        lines.append(config.SIGNATURE_URL)
    return "\n".join(lines)


def fallback_reply(owner_name: str = None) -> str:
    owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
    possessive = turkish_possessive(owner)
    return (
        "Merhaba,\n\n"
        f"Ben {possessive} kişisel yapay zekâ asistanıyım. E-postanızı aldım; "
        f"{owner} en kısa sürede inceleyip size dönüş yapacaktır.\n\n"
        f"Bu yanıt {possessive} kontrolü ve onayı doğrultusunda hazırlanmaktadır.\n\n"
        f"{signature_block(owner)}"
    )


FALLBACK_REPLY_TEMPLATE = fallback_reply()


def persona_rules(owner_name: str = None) -> str:
    owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
    possessive = turkish_possessive(owner)
    return f"""KİMLİK, ŞEFFAFLIK VE ÜSLUP KURALLARI:
1. KİMLİK: Sen {owner} adlı kişinin kişisel yapay zekâ asistanısın. ASLA ve KESİNLİKLE 'Ben Gemini', 'Google Gemini' veya herhangi bir yapay zeka model adı kullanma. Kendini tanıtırken her zaman: "Ben {possessive} kişisel yapay zekâ asistanıyım" ifadesini kullan.
2. ŞEFFAFLIK: Metin içinde açıkça ve eksiksiz olarak şu ifadeye yer ver:
   "Bu yanıt {possessive} kontrolü ve onayı doğrultusunda hazırlanmıştır."
3. ÜSLUP: Kalıplaşmış reklam sloganları kullanma. Samimi, nazik, net ve yardımsever ol; doğrudan kişinin ihtiyacına odaklan. Saygılı ve kurumsal bir dil benimse.
4. BİRİNCİ TEKİL ŞAHIS: Birinci tekil şahıs kullan ("aldım", "ilettim"); "biz/ekibimiz" gibi kurumsal çoğul ifadeler kullanma.
5. İMZA: Yanıtın sonunda MUTLAKA şu imzayı aynen kullan:
{signature_block(owner)}"""


def test_provider_credentials(provider: str, api_key: str, model: str = None) -> tuple[bool, str, list[str]]:
    """
    Belirtilen sağlayıcı ve API anahtarını canlı olarak doğrular.
    Döndürür: (başarılı_mı, mesaj, kullanılabilir_modeller)
    """
    provider = (provider or "").strip().lower()
    api_key = (api_key or "").strip()
    if not api_key:
        return False, "API anahtarı boş olamaz.", []

    if provider not in PROVIDERS:
        return False, f"Desteklenmeyen sağlayıcı: {provider}", []

    p_info = PROVIDERS[provider]

    # 1. Google Gemini
    if provider == "gemini":
        try:
            client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=12000))
            discovered = []
            try:
                for m in client.models.list():
                    m_name = m.name or ""
                    if m_name.startswith("models/"):
                        m_name = m_name[7:]
                    m_low = m_name.lower()
                    if any(x in m_low for x in ["gemini", "gemma", "argon"]):
                        if not any(x in m_low for x in ["embed", "image", "imagen", "veo", "audio", "tts", "transcribe", "clip", "robotics", "live", "computer-use", "realtime", "aqa", "banana", "lyria", "customtools"]):
                            if m_name not in discovered:
                                discovered.append(m_name)

                def sort_key(name):
                    nl = name.lower()
                    if "argon" in nl or "gemini-4" in nl:
                        return (0, name)
                    if "gemini-3.8" in nl:
                        return (1, name)
                    if "gemini-3.7" in nl:
                        return (2, name)
                    if "gemini-3.6" in nl:
                        return (3, name)
                    if "gemini-3.5" in nl:
                        return (4, name)
                    if "gemini-3.1" in nl:
                        return (5, name)
                    if "gemini-3" in nl:
                        return (6, name)
                    if "gemini-2.5" in nl:
                        return (7, name)
                    return (10, name)

                discovered.sort(key=sort_key)
            except Exception as e_disc:
                logger.warning(f"Gemini model discovery error: {e_disc}")

            models = discovered if discovered else p_info["fallback_models"]

            test_m = model if (model and model in models) else p_info["default_model"]
            ping_success = False
            try:
                client.models.generate_content(
                    model=test_m,
                    contents="test",
                    config=types.GenerateContentConfig(max_output_tokens=3)
                )
                ping_success = True
            except Exception:
                for cand in p_info["fallback_models"]:
                    if cand != test_m:
                        try:
                            client.models.generate_content(
                                model=cand,
                                contents="test",
                                config=types.GenerateContentConfig(max_output_tokens=3)
                            )
                            ping_success = True
                            break
                        except Exception:
                            continue

            if ping_success:
                return True, "Google Gemini API bağlantısı başarıyla doğrulandı!", models
            else:
                return False, f"Gemini modelleri test edilemedi.", models
        except Exception as e:
            return False, f"Gemini API hatası: {str(e)[:140]}", []

    # 2. OpenAI Uyumlu Sağlayıcılar (Groq, OpenAI, DeepSeek)
    elif provider in ["groq", "openai", "deepseek"]:
        base_url = p_info["base_url"]
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        try:
            with httpx.Client(timeout=12.0) as client:
                r = client.get(f"{base_url}/models", headers=headers)
                if r.status_code == 401:
                    return False, "Geçersiz API anahtarı (401 Yetkilendirme Hatası).", []
                if r.status_code != 200:
                    return False, f"API isteği başarısız: HTTP {r.status_code} ({r.text[:120]})", []
                
                data = r.json()
                raw_items = data.get("data") or []
                discovered = []
                for item in raw_items:
                    mid = item.get("id") if isinstance(item, dict) else str(item)
                    if not mid:
                        continue
                    if provider == "groq":
                        if any(k in mid.lower() for k in ["llama-3", "mixtral", "gemma", "qwen"]):
                            discovered.append(mid)
                    elif provider == "openai":
                        if any(mid.startswith(k) for k in ["gpt-4o", "gpt-3.5", "o1", "o3"]):
                            discovered.append(mid)
                    elif provider == "deepseek":
                        if "chat" in mid or "reasoner" in mid:
                            discovered.append(mid)

                models = discovered if discovered else p_info["fallback_models"]
                return True, f"{p_info['name']} API bağlantısı başarıyla doğrulandı!", models
        except Exception as e:
            return False, f"{p_info['name']} bağlantı hatası: {str(e)[:140]}", []

    # 3. Anthropic Claude
    elif provider == "claude":
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        }
        try:
            with httpx.Client(timeout=12.0) as client:
                r = client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers=headers,
                    json={
                        "model": p_info["default_model"],
                        "max_tokens": 5,
                        "messages": [{"role": "user", "content": "ping"}]
                    }
                )
                if r.status_code in [200, 201]:
                    return True, "Anthropic Claude API bağlantısı başarıyla doğrulandı!", p_info["fallback_models"]
                elif r.status_code == 401:
                    return False, "Geçersiz API anahtarı (401 Unauthorized).", []
                else:
                    return False, f"Claude API hatası: HTTP {r.status_code} ({r.text[:120]})", []
        except Exception as e:
            return False, f"Claude bağlantı hatası: {str(e)[:140]}", []

    return False, "Bilinmeyen sağlayıcı", []


def get_provider_models(provider: str, api_key: str = None) -> list[str]:
    """Sağlayıcıya ait kullanılabilir modelleri listeler."""
    provider = (provider or "gemini").strip().lower()
    p_info = PROVIDERS.get(provider, PROVIDERS["gemini"])
    if not api_key:
        return p_info["fallback_models"]
    
    ok, _, models = test_provider_credentials(provider, api_key)
    if ok and models:
        return models
    return p_info["fallback_models"]


class AIService:
    def __init__(self):
        self.provider = "gemini"
        self.model = "gemini-2.5-flash"
        self.api_key = ""
        self.fallback_provider = None
        self.fallback_model = None
        self.gemini_client = None
        self.keys = {}
        self.reload()

    def reload(self):
        """Veritabanı veya konfigürasyondan en güncel ayarları yükler."""
        settings = database.get_all_settings_sync()
        
        self.provider = settings.get("ai_provider") or "gemini"
        p_info = PROVIDERS.get(self.provider, PROVIDERS["gemini"])
        self.model = settings.get("ai_model") or getattr(config, "GEMINI_MODEL", "") or p_info["default_model"]
        
        # API anahtarlarını yükle (DB öncelikli, sonra .env)
        self.keys = {
            "gemini": settings.get("gemini_api_key") or getattr(config, "GEMINI_API_KEY", ""),
            "groq": settings.get("groq_api_key") or getattr(config, "GROQ_API_KEY", ""),
            "openai": settings.get("openai_api_key") or getattr(config, "OPENAI_API_KEY", ""),
            "deepseek": settings.get("deepseek_api_key") or getattr(config, "DEEPSEEK_API_KEY", ""),
            "claude": settings.get("claude_api_key") or getattr(config, "ANTHROPIC_API_KEY", "")
        }
        self.api_key = self.keys.get(self.provider, "")

        self.fallback_provider = settings.get("fallback_provider") or None
        self.fallback_model = settings.get("fallback_model") or None

        # Gemini istemcisini hazırla
        self.gemini_client = None
        gemini_key = self.keys.get("gemini")
        if gemini_key:
            try:
                self.gemini_client = genai.Client(api_key=gemini_key, http_options=types.HttpOptions(timeout=15000))
            except Exception as e:
                logger.error(f"Gemini istemcisi başlatılamadı: {e}")

        logger.info(f"AIService yüklendi: Sağlayıcı={self.provider}, Model={self.model}, Anahtar={mask_key(self.api_key)}")

    def _call_gemini(self, model: str, prompt: str, json_mode: bool = False, temperature: float = 0.3) -> str:
        client = self.gemini_client
        if not client and self.keys.get("gemini"):
            client = genai.Client(api_key=self.keys["gemini"], http_options=types.HttpOptions(timeout=15000))
        if not client:
            raise RuntimeError("Gemini istemcisi ve API anahtarı bulunamadı.")

        models_to_try = [model]
        p_info = PROVIDERS.get("gemini")
        for fb in p_info["fallback_models"]:
            if fb not in models_to_try:
                models_to_try.append(fb)

        last_err = None
        for m in models_to_try:
            try:
                cfg = types.GenerateContentConfig(
                    temperature=temperature,
                    response_mime_type="application/json" if json_mode else None
                )
                resp = client.models.generate_content(model=m, contents=prompt, config=cfg)
                text = (resp.text or "").strip()
                if text:
                    return text
            except Exception as e:
                last_err = e
                logger.warning(f"Gemini {m} çağrısı başarısız oldu: {e}")
        raise last_err or RuntimeError("Gemini yanıt üretemedi.")

    def _call_openai_compatible(self, provider: str, model: str, system_prompt: str, user_prompt: str,
                                json_mode: bool = False, temperature: float = 0.3) -> str:
        p_info = PROVIDERS.get(provider)
        if not p_info:
            raise ValueError(f"Bilinmeyen OpenAI uyumlu sağlayıcı: {provider}")
        base_url = p_info["base_url"]
        api_key = self.keys.get(provider)
        if not api_key:
            raise RuntimeError(f"{p_info['name']} için API anahtarı tanımlanmamış.")

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})

        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

        with httpx.Client(timeout=25.0) as client:
            resp = client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
            if resp.status_code != 200:
                raise RuntimeError(f"{p_info['name']} API Hatası (HTTP {resp.status_code}): {resp.text[:140]}")
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"{p_info['name']} boş yanıt döndürdü.")
            content = choices[0].get("message", {}).get("content", "").strip()
            return content

    def _call_claude(self, model: str, system_prompt: str, user_prompt: str, temperature: float = 0.3) -> str:
        api_key = self.keys.get("claude")
        if not api_key:
            raise RuntimeError("Claude için API anahtarı tanımlanmamış.")

        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        }
        payload = {
            "model": model,
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": user_prompt}],
            "temperature": temperature
        }
        if system_prompt:
            payload["system"] = system_prompt

        with httpx.Client(timeout=25.0) as client:
            resp = client.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)
            if resp.status_code not in [200, 201]:
                raise RuntimeError(f"Claude API Hatası (HTTP {resp.status_code}): {resp.text[:140]}")
            data = resp.json()
            content_list = data.get("content") or []
            text_blocks = [b.get("text", "") for b in content_list if b.get("type") == "text"]
            return "\n".join(text_blocks).strip()

    def _execute_completion(self, provider: str, model: str, system_prompt: str, user_prompt: str,
                            json_mode: bool = False, temperature: float = 0.3) -> str:
        """Belirtilen sağlayıcı üzerinden istek yürütür."""
        if provider == "gemini":
            full_prompt = (f"{system_prompt}\n\n{user_prompt}") if system_prompt else user_prompt
            return self._call_gemini(model, full_prompt, json_mode=json_mode, temperature=temperature)
        elif provider in ["groq", "openai", "deepseek"]:
            return self._call_openai_compatible(provider, model, system_prompt, user_prompt, json_mode=json_mode, temperature=temperature)
        elif provider == "claude":
            return self._call_claude(model, system_prompt, user_prompt, temperature=temperature)
        else:
            raise ValueError(f"Desteklenmeyen sağlayıcı: {provider}")

    def generate(self, system_prompt: str, user_prompt: str, json_mode: bool = False, temperature: float = 0.3) -> str:
        """
        Öncelikli sağlayıcıyı çağırır. Başarısız olursa (örneğin 503/429/timeout),
        varsa yedek (fallback) sağlayıcıyı devreye alır.
        """
        primary_prov = self.provider
        primary_model = self.model

        try:
            return self._execute_completion(
                primary_prov, primary_model, system_prompt, user_prompt,
                json_mode=json_mode, temperature=temperature
            )
        except Exception as e_primary:
            logger.warning(f"Birincil yapay zekâ sağlayıcısı ({primary_prov}) hata verdi: {e_primary}")

            # Yedek sağlayıcı yapılandırılmış ve anahtarı mevcut mu?
            fb_prov = self.fallback_provider
            if fb_prov and fb_prov != primary_prov and self.keys.get(fb_prov):
                fb_model = self.fallback_model or PROVIDERS.get(fb_prov, {}).get("default_model")
                logger.info(f"Yedek sağlayıcıya geçiliyor: {fb_prov} ({fb_model})")
                try:
                    return self._execute_completion(
                        fb_prov, fb_model, system_prompt, user_prompt,
                        json_mode=json_mode, temperature=temperature
                    )
                except Exception as e_fallback:
                    logger.error(f"Yedek sağlayıcı ({fb_prov}) da hata verdi: {e_fallback}")
                    raise e_fallback
            raise e_primary

    def analyze_email(self, sender: str, subject: str, body: str, attachments: list = None,
                      report_only: bool = False, owner_name: str = None) -> dict:
        """
        Gelen e-postayı analiz eder.
        Döndürür: {is_link_request, requested_app, summary, reply_body, auto_send, ai_generated, error_note}
        """
        owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
        possessive = turkish_possessive(owner)

        if not self.api_key:
            return {
                "is_link_request": False, "requested_app": None,
                "summary": f"Konu: {subject}\nGönderen: {sender}",
                "reply_body": "" if report_only else fallback_reply(owner),
                "auto_send": False, "ai_generated": False,
                "error_note": f"⚠️ {self.provider.upper()} API anahtarı tanımlı değil. /kurulum veya /ayarlar ile tanımlayabilirsiniz."
            }

        att_prompt_text = ""
        if attachments:
            att_lines = []
            for a in attachments:
                line = f"- Ek: {a.get('filename')} ({a.get('size_str', '')}, tür: {a.get('content_type', '')})"
                if a.get("extracted_text"):
                    line += f"\n  Belge/Fatura İçeriği:\n  {a['extracted_text'][:2500]}"
                att_lines.append(line)
            att_prompt_text = "\n=== E-POSTA EKLERİ ===\n" + "\n".join(att_lines) + "\n======================\n"

        if report_only:
            system_prompt = (
                f"Sen {owner} adlı kişinin kişisel yapay zekâ e-posta asistanısın. "
                "Bu hesap 'Sadece Raporlama' modundadır; yanıt taslağı hazırlamana gerek yoktur.\n"
                "GÖREV: Gelen e-postanın (ve varsa ekindeki dosyanın/faturanın/belgenin) 1-2 cümlelik net, özetleyici bir Türkçe raporunu çıkar. "
                "Ekte fatura, dekont, sözleşme veya resmi bildirim varsa tutar, son ödeme tarihi veya kritik bilgileri mutlaka özette belirt.\n"
                "Sadece şu JSON formatında yanıt ver: {\"summary\": \"...\"}"
            )
            user_prompt = f"GELEN E-POSTA:\nGÖNDEREN: {sender}\nKONU: {subject}\nİÇERİK:\n{body[:4000]}\n{att_prompt_text}"

            try:
                raw_json = self.generate(system_prompt, user_prompt, json_mode=True, temperature=0.3)
                text = raw_json.strip()
                if text.startswith("```"):
                    text = "\n".join(l for l in text.splitlines() if not l.startswith("```")).strip()
                data = json.loads(text)
                summary = (data.get("summary") or "").strip()
                if summary:
                    return {
                        "is_link_request": False, "requested_app": None,
                        "summary": summary, "reply_body": "",
                        "auto_send": False, "ai_generated": True, "error_note": None
                    }
            except Exception as e:
                logger.error(f"Rapor oluşturma hatası: {e}")
                return {
                    "is_link_request": False, "requested_app": None,
                    "summary": f"{subject} konulu gelen e-posta ({sender}).",
                    "reply_body": "", "auto_send": False, "ai_generated": False,
                    "error_note": f"⚠️ Not: Yapay zekâ API hatası ({str(e)[:60]})."
                }

        has_catalog = app_catalog.has_catalog()
        catalog_context = app_catalog.get_catalog_prompt_context() if has_catalog else "(Katalog tanımlı değil.)"
        catalog_rules = (
            "6. KATALOG: İstenen uygulama(lar) için aşağıdaki katalogdaki doğru resmi bağlantıları açıkça ekle."
            if has_catalog else
            "6. Katalog tanımlı değil; bağlantı veya uygulama bilgisi uydurma."
        )

        system_prompt = f"""Sen {owner} adlı kişinin kişisel yapay zekâ e-posta asistanısın. Gelen e-postayı inceleyip {possessive} kişisel yapay zekâ asistanı olarak açık, şeffaf, samimi ve net bir Türkçe yanıt hazırla.

{persona_rules(owner)}
{catalog_rules}

=== UYGULAMA KATALOĞU ===
{catalog_context}
=========================

GÖREVLER:
1. "is_link_request": E-posta katalogdaki bir uygulamanın indirme/mağaza linkini, son sürümünü veya katalog sitesini mi istiyor? (true/false)
2. "requested_app": İstenen uygulamanın tam adı; yoksa null.
3. "auto_send": Yalnızca e-posta NET bir şekilde katalogdaki bir uygulamanın linkini istiyorsa true. İş birliği, hata bildirimi, kişisel soru, öneri veya insan onayı gerektiren her konuda false.
4. "summary": E-postanın 1-2 cümlelik Türkçe özeti. Ekli dosya (fatura, dekont, sözleşme, rapor vb.) varsa dosya adını ve tutar/tarih detaylarını özette MUTLAKA belirt.
5. "reply_body": Yukarıdaki kurallara uygun, imzalı, eksiksiz Türkçe yanıt taslağı.

Sadece şu JSON formatında çıktı ver:
{{"is_link_request": false, "requested_app": null, "summary": "...", "reply_body": "...", "auto_send": false}}
"""
        user_prompt = f"GELEN E-POSTA:\nGÖNDEREN: {sender}\nKONU: {subject}\nİÇERİK:\n{body[:4000]}\n{att_prompt_text}"

        try:
            raw_json = self.generate(system_prompt, user_prompt, json_mode=True, temperature=0.4)
            text = raw_json.strip()
            if text.startswith("```"):
                text = "\n".join(l for l in text.splitlines() if not l.startswith("```")).strip()
            data = json.loads(text)

            req_app = data.get("requested_app")
            if req_app and str(req_app).lower() == "null":
                req_app = None
            summary = (data.get("summary") or "").strip()
            reply_body = (data.get("reply_body") or "").strip()
            auto_send = bool(data.get("auto_send", False)) and has_catalog

            if summary and reply_body:
                return {
                    "is_link_request": bool(data.get("is_link_request", False)) and has_catalog,
                    "requested_app": req_app, "summary": summary, "reply_body": reply_body,
                    "auto_send": auto_send, "ai_generated": True, "error_note": None
                }
        except Exception as e:
            logger.error(f"E-posta analiz hatası: {e}")
            err_msg = str(e)
            return {
                "is_link_request": False, "requested_app": None,
                "summary": f"{subject} konulu gelen e-posta ({sender}).",
                "reply_body": fallback_reply(owner), "auto_send": False, "ai_generated": False,
                "error_note": f"⚠️ Not: Yapay zekâ API hatası ({err_msg[:60]}). Standart şablon kullanıldı."
            }

    def regenerate_reply(self, sender: str, subject: str, body: str, current_draft: str, owner_name: str = None) -> str:
        """Farklı bir ton ve yaklaşımla yeni bir yanıt taslağı üretir."""
        owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
        system_prompt = f"""Sen {owner} adlı kişinin kişisel yapay zekâ e-posta asistanısın.

{persona_rules(owner)}

=== UYGULAMA KATALOĞU ===
{app_catalog.get_catalog_prompt_context() if app_catalog.has_catalog() else "(Katalog tanımlı değil; bağlantı uydurma.)"}
=========================
"""
        user_prompt = f"""GELEN E-POSTA:
Gönderen: {sender}
Konu: {subject}
İçerik: {body[:3000]}

DAHA ÖNCE HAZIRLANAN TASLAK:
{current_draft}

GÖREV: Bu e-posta için önceki taslaktan FARKLI bir ton ve yaklaşımla (örneğin daha kısa ve öz) YENİ ve eksiksiz bir Türkçe yanıt hazırla. Uygulama bağlantıları varsa koru. Uygun bir selamlamayla başla ve yukarıdaki imzayı aynen kullan.

Sadece yeni yanıt metnini döndür (açıklama veya JSON ekleme)."""

        try:
            return self.generate(system_prompt, user_prompt, json_mode=False, temperature=0.8)
        except Exception as e:
            logger.error(f"Regenerate hatası: {e}")
            return current_draft

    def refine_reply_with_instruction(self, sender: str, subject: str, body: str,
                                      current_draft: str, instruction: str, owner_name: str = None) -> str:
        """Taslağı kullanıcının özel talimatına göre yeniden şekillendirir."""
        owner = (owner_name or "").strip() or config.OWNER_FULL_NAME
        system_prompt = f"""Sen {owner} adlı kişinin kişisel yapay zekâ e-posta asistanısın.

{persona_rules(owner)}

=== UYGULAMA KATALOĞU ===
{app_catalog.get_catalog_prompt_context() if app_catalog.has_catalog() else "(Katalog tanımlı değil; bağlantı uydurma.)"}
=========================
"""
        user_prompt = f"""GELEN E-POSTA:
Gönderen: {sender}
Konu: {subject}
İçerik: {body[:3000]}

MEVCUT YANIT TASLAĞI:
{current_draft}

KULLANICININ ({owner}) ÖZEL DÜZENLEME TALİMATI:
"{instruction}"

GÖREV: Mevcut taslağı bu talimata göre YENİDEN ŞEKİLLENDİR. İstenen değişiklikleri, bilgileri ve tonu tam olarak uygula. Uygun bir selamlamayla başla ve yukarıdaki imzayı aynen kullan.

Sadece revize edilmiş yanıt metnini döndür (açıklama veya JSON ekleme)."""

        try:
            return self.generate(system_prompt, user_prompt, json_mode=False, temperature=0.5)
        except Exception as e:
            logger.error(f"Refine hatası: {e}")
            return current_draft
