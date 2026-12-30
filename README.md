# Otonom Yapay Zekâ E-posta Asistanı (v2.0)

Gelen e-postalarınızı 7/24 denetleyen, özetleyen, ekteki PDF ve fatura belgelerini analiz eden, yanıt taslakları hazırlayan ve tüm yönetimi **Telegram** üzerinden onayınıza sunan otonom kişisel e-posta asistanı.

Bot tamamen Türkçedir, ekran okuyucu erişilebilirliği gözetilerek tasarlanmıştır ve **hiçbir kişisel e-posta sizin onayınız olmadan gönderilmez** (isteğe bağlı uygulama kataloğu hariç).

Adım adım kurulum rehberi için: **[KURULUM.md](KURULUM.md)**

---

## v2.0 İle Gelen Başlıca Özellikler

### 1. Sıfırdan Telegram İçi Kurulum Sihirbazı (`/kurulum`)
- Sunucuda yalnızca **Telegram Bot Token** ve **Telegram Admin ID** girmeniz yeterlidir.
- Yapay zekâ sağlayıcı seçimi, API anahtarı girişi, canlı model keşfi ve e-posta hesabı bağlantısı tamamen Telegram sohbetinden adım adım tamamlanır.

### 2. Çoklu Yapay Zekâ Motoru (Multi-LLM) ve Yedek Sağlayıcı (Fallback)
Tek bir modele bağımlı kalmadan dilediğiniz yapay zekâ servisini kullanabilir ve anında değiştirebilirsiniz:
- **Google Gemini:** Resmi SDK ile en güncel modeller (`gemini-3.8-flash`, `gemini-3.5-flash`, `gemini-3.1-flash-lite` vb. — ücretsiz kota destekli).
- **Groq:** Kredi kartı gerektirmeyen, tamamen ücretsiz ve çok hızlı `Llama 3.3 70B` ve `DeepSeek` açık kaynak modelleri.
- **OpenAI:** `GPT-4o` ve `GPT-4o-mini` modelleri.
- **DeepSeek:** `deepseek-chat` ve `deepseek-reasoner` modelleri.
- **Anthropic Claude:** `Claude 3.5 Sonnet` ve `Claude 3.5 Haiku` modelleri.
- **Otomatik Fallback (Yedek Sağlayıcı):** Birincil sağlayıcı yoğunluk (503) veya kota aşımı (429) yaşarsa sistem durmaz, tanımladığınız yedek sağlayıcıya otomatik geçerek kesintisiz çalışır.

### 3. Hiyerarşik Kontrol Paneli (`/ayarlar`) ve Sabit Alt Menü Butonları
Komut ezberlemenize gerek kalmadan sohbet ekranının altındaki sabit tuşlarla (`⚙️ Ayarlar`, `📊 Durum`, `📬 Hesaplar`, `📥 Bekleyenler`, `⚡ Kontrol Et`, `ℹ️ Yardım`) ve `/ayarlar` altındaki düzenli kategori menüsüyle tüm sistemi yönetebilirsiniz:
- **Yapay Zekâ ve Model Ayarları:** Sağlayıcı değiştirme, API'den canlı model listeleme, anahtar güncelleme ve yedek sağlayıcı seçimi.
- **E-posta Hesap Yönetimi:** Çoklu hesap ekleme, hesap bazlı çalışma modu (*Tam Asistan* veya *Sadece Raporla*), grup filtresi ve bağımsız gönderici adı belirleme.
- **Canlı Sistem ve Sunucu Durumu:** CPU, RAM, Disk, SQLite WAL veritabanı boyutu ve işlem sayaçları.
- **Grup ve Tarama Ayarları:** Google Grupları özet/anlık/sessiz modları, anahtar kelime alarmları ve sabah raporu.
- **Hakkında ve Yasal Sorumluluk Reddi:** Geliştirici bilgileri ve kapsamlı sorumluluk reddi beyanı.

### 4. Kişisel E-posta Onay Akışı ve Tek Tuşla Bekleyenleri Sıfırlama
Yeni bir e-posta geldiğinde kimden geldiği, konusu, özeti ve önerilen yanıt taslağı dört butonla sunulur:
- **✅ Onayla:** Taslağı karşı tarafa gönderir.
- **✍️ Kendim Yaz:** Sizin yazacağınız özel metni gönderir.
- **🔄 Yeniden Üret:** Farklı üslupla yeni taslak üretir.
- **👁️ Okundu Yap:** Yanıt göndermeden kapatır.
- **🧹 Tüm Bekleyenleri Sıfırla (`/bekleyenleri_sifirla`):** Zamanla biriken ve yanıt vermeyeceğiniz tüm bekleyen taslakları tek dokunuşla yanıtlamadan kapatıp sıfırlar (yanlışlıkla basılmasına karşı tek tuşla **Geri Al** butonuna sahiptir).

### 5. Akıllı PDF, Fatura ve Ek Belge Analizi
- Gelen e-postalardaki PDF, fatura, dekont ve metin ekleri otomatik okunur; tutar, vade ve kritik bilgiler özete dahil edilir.
- Ek dosyalar doğrudan Telegram bildirimindeki indirme butonuyla tek tıkla telefona veya bilgisayara indirilebilir.

### 6. Dinamik Gönderici Kimliği ve Şeffaflık
- Her e-posta hesabı için ayrı hesap sahibi / gönderici adı tanımlanabilir.
- Asistan yapay model isimleri kullanmaz; Türkçe ünlü uyumuna uygun doğal hitapla (*"Ben [Adınız]'ın kişisel yapay zekâ asistanıyım"*) konuşur ve yanıtın sizin kontrolünüzde hazırlandığını belirten şeffaflık notu ekler.

---

## Güvenlik ve Gizlilik Mimarisi

- **Tek Yönetici Kilidi (`@admin_only`):** Tüm komutlar ve butonlar yalnızca `.env` dosyasında tanımlı `TELEGRAM_ADMIN_CHAT_ID` kullanıcısına yanıt verir.
- **Sohbetten Otomatik Hassas Mesaj Silme:** Telegram üzerinden girdiğiniz API anahtarları ve e-posta uygulama şifreleri işlendiği anda sohbet geçmişinden otomatik olarak silinir.
- **Yerel ve Kilitli Veri Saklama:** Veritabanı, günlük yedekler ve ek belgeler yalnızca kendi sunucunuzda `0700`/`0600` erişim izinleriyle saklanır; 14 günden eski ek dosyalar otomatik temizlenir.
- **Token Sızıntı Koruması:** Sistem ve ağ günlüklerinde Bot Token maskeleme filtresi aktiftir.
- **Bağımsız Bekçi (`watchdog.py`):** Her 3 dakikada bir servisi ve arka plan döngüsünü denetler, olası donmada otomatik yeniden başlatır ve son 7 günün veritabanı yedeğini tutar.

---

## Hızlı Kurulum (Özet)

```bash
sudo apt update && sudo apt install -y git python3 python3-venv nano
sudo git clone https://github.com/omer95goktas/mail-ai-assistant.git /opt/mail_assistant
cd /opt/mail_assistant
sudo bash install.sh          # İlk çalıştırmada .env dosyasını oluşturur
sudo nano .env                # Sadece TELEGRAM_BOT_TOKEN ve TELEGRAM_ADMIN_CHAT_ID girin
sudo bash install.sh          # Servisi ve bekçiyi kurup başlatır
```

Ardından Telegram'da botunuza **`/kurulum`** (veya **`/start`**) yazarak yapay zekâ sağlayıcınızı seçin ve e-posta hesabınızı bağlayın. Ayrıntılı anlatım için **[KURULUM.md](KURULUM.md)** dosyasına göz atın.

---

## Başlıca Telegram Komutları

- `/kurulum` — Adım adım Telegram içi yapay zekâ ve hesap kurulum sihirbazı
- `/ayarlar` — Hiyerarşik sistem, yapay zekâ, hesap ve grup kontrol paneli
- `/bekleyenler` — Onay bekleyen yanıt taslakları ve toplu sıfırlama butonu
- `/bekleyenleri_sifirla` — Bekleyen tüm taslakları yanıtlamadan tek tuşla sıfırla
- `/hesaplar` ve `/hesap_ekle` — E-posta hesaplarını listele, mod değiştir veya yeni hesap ekle
- `/kontrol_et` — Gelen kutularını beklemeden hemen tara
- `/durum` — Canlı sistem, yapay zekâ modeli ve sunucu kaynak durumu
- `/gruplar`, `/ozet`, `/kelimeler`, `/rapor` — Grup e-postaları ve anahtar kelime yönetimi
- `/iptaller` ve `/geri_al <id>` — İptal edilen taslakları görüntüle veya kuyruğa geri al
- `/vitrin` — Uygulama kataloğu (tanımlıysa)
- `/hakkinda` — Geliştirici bilgileri ve yasal sorumluluk reddi
- `/yardim` — Tüm özellikler ve doğal dil komut örnekleri

---

## Geliştirici ve İletişim

Bu proje **Ömer Göktaş** tarafından *"Paylaşılmayan bilgi, bilgi değildir."* ilkesiyle açık kaynak olarak geliştirilmiştir.

Öneri, soru, hata bildirimi ve katkılarınız için:
- **E-posta:** `mail@omergoktas.net`
- **Kişisel Web Sitesi:** [omergoktas.net](https://omergoktas.net)
- **Uygulama Vitrini:** [apps.omergoktas.net](https://apps.omergoktas.net)
