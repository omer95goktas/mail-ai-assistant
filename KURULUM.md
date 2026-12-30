# Adım Adım Kurulum Kılavuzu (v2.0)

> Geliştirici: **Ömer Göktaş** — Soru ve önerileriniz için: **mail@omergoktas.net**

Bu kılavuz, asistanı hiç teknik deneyimi olmayan bir kullanıcının bile dakikalar içinde kurabilmesi için hazırlanmıştır. **v2.0 sürümüyle birlikte** sunucuda yalnızca Telegram Bot Token ve Kullanıcı ID girmeniz yeterlidir; yapay zekâ ve e-posta ayarlarının tamamı doğrudan Telegram içinden yapılır.

---

## 1. Başlamadan Önce Gerekenler

1. **Linux Sunucu (VPS):** Asistanın 7/24 çalışması için Debian 12 veya Ubuntu 22.04/24.04 kurulu küçük bir sunucu (1 GB RAM fazlasıyla yeterlidir).
2. **Telegram Bot Anahtarı (Token):** `@BotFather` üzerinden ücretsiz alınır.
3. **Telegram Kullanıcı Numaranız (Admin ID):** `@userinfobot` üzerinden öğrenilir.
4. **Yapay Zekâ API Anahtarı (Ücretsiz seçenekler mevcut):** Google Gemini veya Groq üzerinden kredi kartsız ücretsiz alınabilir (veya OpenAI, DeepSeek, Claude kullanılabilir).
5. **E-posta Uygulama Şifresi:** Gmail, Outlook, Yandex veya özel alan adlı e-posta hesabınız için oluşturulmuş uygulama şifresi.

---

## 2. Telegram Botu Oluşturma ve ID Öğrenme

1. Telegram'da **@BotFather** hesabını açın ve `/newbot` yazın.
2. Botunuza bir isim ve sonu `bot` ile biten bir kullanıcı adı verin.
3. BotFather'ın verdiği `123456789:AAH...` biçimindeki **Token** anahtarını kopyalayın.
4. Ardından Telegram'da **@userinfobot** hesabını açıp `/start` yazın ve size verdiği rakamlardan oluşan **Id** numaranızı not alın.

---

## 3. Sunucuya İndirme ve Başlatma

Sunucunuza SSH ile bağlanın ve şu komutları sırayla çalıştırın:

```bash
sudo apt update
sudo apt install -y git python3 python3-venv nano
sudo git clone https://github.com/omer95goktas/mail-ai-assistant.git /opt/mail_assistant
cd /opt/mail_assistant
sudo bash install.sh
```

İlk çalıştırmada betik gerekli Python paketlerini kurar ve sizin için güvenli bir `.env` dosyası oluşturur. Şimdi bu dosyayı açın:

```bash
sudo nano /opt/mail_assistant/.env
```

Dosya içinde yalnızca şu iki zorunlu satırı kendi bilgilerinizle doldurun (isteğe bağlı olarak `OWNER_FULL_NAME` satırına kendi adınızı da yazabilirsiniz):

- `TELEGRAM_BOT_TOKEN`: BotFather'dan aldığınız token
- `TELEGRAM_ADMIN_CHAT_ID`: userinfobot'tan aldığınız rakamsal ID

Kaydedip çıkmak için `Ctrl + O`, `Enter`, ardından `Ctrl + X` tuşlarına basın ve kurulum betiğini tekrar çalıştırın:

```bash
sudo bash install.sh
```

"KURULUM TAMAMLANDI!" mesajını gördüğünüzde sunucuyla işiniz bitmiştir! Servis ve 3 dakikada bir sistemi koruyan bekçi (`watchdog`) otomatik olarak devreye girmiştir.

---

## 4. Telegram İçinden Yapay Zekâ Kurulumu (`/kurulum`)

1. Telegram'da oluşturduğunuz botu açın ve **`/start`** veya **`/kurulum`** yazın.
2. Ekrana gelen yasal bilgilendirme ve sorumluluk reddi metnini onaylayın.
3. Kullanmak istediğiniz yapay zekâ sağlayıcısını butonla seçin:
   - **Google Gemini (Ücretsiz kota var):** `https://aistudio.google.com/app/apikey` adresinden anahtar alabilirsiniz.
   - **Groq (Tamamen ücretsiz ve kredi kartsız):** `https://console.groq.com/keys` adresinden anahtar alabilirsiniz.
   - **OpenAI / DeepSeek / Claude:** Kendi API panelinizden aldığınız anahtarı kullanabilirsiniz.
4. API anahtarınızı sohbete mesaj olarak yapıştırıp gönderin. **Güvenliğiniz için bot mesajınızı okuduğu anda sohbet ekranından otomatik olarak silecektir.**
5. Bot, hesabınızda kullanılabilir güncel modelleri canlı olarak sorgulayıp butonlarla ekrana getirir; dilediğiniz modele dokunarak seçiminizi tamamlayın.
6. Dilerseniz **`/ayarlar` -> `Yapay Zekâ ve Model Ayarları` -> `Yedek Sağlayıcı (Fallback)`** menüsünden ikinci bir ücretsiz sağlayıcı (örneğin birincil Gemini, yedek Groq) tanımlayarak kesintisiz yedekleme sağlayabilirsiniz.

---

## 5. E-posta Uygulama Şifresi Alma ve Hesap Ekleme

Güvenliğiniz için normal e-posta şifreniz yerine **Uygulama Şifresi (App Password)** kullanılır:

- **Gmail / Google Workspace:** Google Hesabı -> Güvenlik -> **2 Adımlı Doğrulama** açık olmalıdır. Ardından `https://myaccount.google.com/apppasswords` adresinden `E-posta Asistanı` adıyla 16 haneli uygulama şifresi üretin.
- **Outlook / Hotmail:** Microsoft Hesabı -> Güvenlik -> Gelişmiş güvenlik seçenekleri -> Uygulama parolası oluşturun.
- **Yandex:** Yandex ID -> Güvenlik -> Uygulama şifreleri -> Posta şifresi oluşturun ve Yandex Mail ayarlarından IMAP erişimini etkinleştirin.

Hesabı bota eklemek için:
1. Botunuzda alttaki **`⚙️ Ayarlar`** tuşuna basıp **`📬 E-posta Hesap Yönetimi` -> `➕ Yeni Hesap Ekle`** butonuna dokunun (veya `/hesap_ekle` yazın).
2. E-posta adresinizi ve bu hesap için kullanılacak gönderici adınızı yazın.
3. Gmail, Outlook ve Yandex için önerilen IMAP/SMTP ayarlarını **`gec`** yazarak otomatik onaylayın (özel sunucu kullanıyorsanız `imap.alanadiniz.com:993` biçiminde girin).
4. Uygulama şifrenizi gönderin (şifre mesajınız da güvenlik için sohbetten anında silinir).
5. Hesabın çalışma modunu seçin:
   - **🤖 Tam Asistan Modu:** Özet çıkarır ve onayınıza sunulan yanıt taslağı hazırlar.
   - **📋 Sadece Raporla ve Okundu Yap:** Yalnızca özetleyip bildirir, yanıt taslağı üretmez.

---

## 6. Günlük Kullanım İpuçları

- **Sabit Alt Menü:** Sohbetin altındaki butonlarla komut yazmadan `Ayarlar`, `Durum`, `Hesaplar`, `Bekleyenler`, `Kontrol Et` ve `Yardım` ekranlarına ulaşabilirsiniz.
- **Bekleyen Taslakları Tek Tuşla Sıfırlama:** Yanıt vermeyeceğiniz e-postalar biriktiğinde `📥 Bekleyenler`, `📊 Durum` veya `⚙️ Ayarlar` ekranındaki **`🧹 Tüm Bekleyenleri Sıfırla`** butonuna tek dokunuşla hepsini yanıtlamadan kapatabilirsiniz. Yanlışlıkla basarsanız hemen altındaki **Geri Al** butonuyla geri yükleyebilirsiniz.
- **Doğal Dil Desteği:** Bota *"Şimdi bir özet ver"*, *"Duyurular grubunu sessize al"*, *"Sessiz saatler 23 ile 8 arası olsun"*, *"Bekleyenleri sıfırla"* gibi normal Türkçe cümlelerle de talimat verebilirsiniz.

---

## 7. Güncelleme, Kayıt İzleme ve Kaldırma

**Sistemi Güncelleme (verileriniz ve ayarlarınız korunur):**

```bash
cd /opt/mail_assistant
sudo git pull
sudo bash install.sh
```

**Canlı Kayıtları (Log) İzleme:**

```bash
journalctl -u mailagent.service -n 100 --no-pager
```

**Tamamen Kaldırma:**

```bash
sudo systemctl disable --now mailagent.service
sudo rm -f /etc/systemd/system/mailagent.service
sudo systemctl daemon-reload
crontab -l | grep -v watchdog.py | crontab -
sudo rm -rf /opt/mail_assistant
```

---

## 8. Geliştirici ve İletişim

Bu yazılım **Ömer Göktaş** tarafından geliştirilmiştir (*"Paylaşılmayan bilgi, bilgi değildir."*).

- **E-posta:** `mail@omergoktas.net`
- **Web Sitesi:** [omergoktas.net](https://omergoktas.net)
- **Uygulama Vitrini:** [apps.omergoktas.net](https://apps.omergoktas.net)
