# VPS Kurulum Rehberi: 3 bot

Bu rehber üç botu tek bir Ubuntu VPS'e kurar ve sunucu yeniden başlasa bile 7/24 çalışmalarını sağlar.

| Bot | Depo | Dil | Ne yapar |
|---|---|---|---|
| Fendi botu | `Farecix/fendi-bot` | Node.js 22 | @betfendiagent: güncel adres, yatırım sayfası, Telegram Özel Deneme |
| Telegram sohbet | `Farecix/telegram-sohbet` | Python | Gruptaki sohbet hesapları ve web paneli |
| Discord botu | `Farecix/discord-bot` | Python | Discord sunucu kurulumu ve ticket sistemi |

**Gerekenler:**
- Ubuntu 22.04 veya 24.04 kurulu, en az 1 GB RAM'li bir VPS
- Sudo yetkisi olan bir kullanıcı (root'la çalışma)
- GitHub depolarına davetin kabul edilmiş olmalı
- Farecix'ten gelen **`vps-dosyalari.zip`**: `.env` dosyaları ve botların kayıtlı verileri bunun içinde

> ⚠️ **Botları başlatmadan önce Farecix'e haber ver.** Şu an üçü de onun bilgisayarında çalışıyor. Aynı bot iki yerde birden açık olursa çakışır: Telegram botu hata verir, Discord botu her şeye iki kez cevap verir, sohbet hesapları çift yazar. Sırası şöyle: Farecix bilgisayardakini kapatır, sonra sen VPS'tekini başlatırsın.

---

## 1. Sunucuyu hazırla

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y git unzip python3-venv python3-pip curl

# Node.js 22 (Fendi botu için)
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
node -v   # v22.13 veya üstü olmalı

# GitHub CLI (gizli depoları indirmek için)
sudo apt install -y gh
gh auth login   # GitHub.com → HTTPS → Login with a web browser; Numbola hesabıyla giriş yap
```

## 2. Kodları indir ve dosyaları yerleştir

```bash
mkdir -p ~/botlar && cd ~/botlar
gh repo clone Farecix/fendi-bot
gh repo clone Farecix/telegram-sohbet
gh repo clone Farecix/discord-bot
```

`vps-dosyalari.zip` dosyasını kendi bilgisayarından sunucuya gönder (kendi bilgisayarında çalıştır):
```bash
scp vps-dosyalari.zip KULLANICI@VPS_IP:~
```

Sunucuda zip'i açınca dosyalar doğru klasörlere oturur:
```bash
unzip -o ~/vps-dosyalari.zip -d ~/botlar/
chmod 600 ~/botlar/*/.env
rm ~/vps-dosyalari.zip
```

> `.env` dosyalarında bot tokenları ve API anahtarları var. Kimseyle paylaşma, GitHub'a yükleme. Depolar bunları zaten dışarıda tutuyor.

## 3. Bağımlılıkları kur

```bash
cd ~/botlar/fendi-bot && npm ci && npm test

cd ~/botlar/telegram-sohbet && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

cd ~/botlar/discord-bot && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/python bot.py --selftest
```

## 4. Servisleri oluştur (7/24 çalışsın)

Aşağıdaki bloğu olduğu gibi yapıştır. Kullanıcı adın ve klasör yolları kendiliğinden yerine yazılır.

```bash
NODE=$(which node)

sudo tee /etc/systemd/system/fendi-bot.service >/dev/null <<EOF
[Unit]
Description=Fendi Telegram botu
After=network-online.target
Wants=network-online.target
[Service]
User=$USER
WorkingDirectory=$HOME/botlar/fendi-bot
ExecStart=$NODE --no-warnings=ExperimentalWarning src/index.js
Restart=always
RestartSec=10
[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/tg-sohbet.service >/dev/null <<EOF
[Unit]
Description=Telegram sohbet paneli ve botu
After=network-online.target
Wants=network-online.target
[Service]
User=$USER
WorkingDirectory=$HOME/botlar/telegram-sohbet
ExecStart=$HOME/botlar/telegram-sohbet/.venv/bin/python -m bot.panel
Restart=always
RestartSec=30
[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/discord-bot.service >/dev/null <<EOF
[Unit]
Description=Discord botu
After=network-online.target
Wants=network-online.target
[Service]
User=$USER
WorkingDirectory=$HOME/botlar/discord-bot
ExecStart=$HOME/botlar/discord-bot/.venv/bin/python -u bot.py
Restart=always
RestartSec=15
[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable fendi-bot tg-sohbet discord-bot   # açılışta başlasınlar (henüz başlatmaz)
```

## 5. Botları sırayla başlat

Her bot için önce **Farecix'ten bilgisayardaki kopyanın kapandığını teyit al**, sonra başlat ve logda hata var mı bak.

**Fendi botu:**
```bash
sudo systemctl start fendi-bot
journalctl -u fendi-bot -n 20 --no-pager
```
Logda `Bot: @betfendiagent` ve `Fendi bot çalışıyor.` satırlarını görmelisin. Telegram'da bota `/start` yazıp dene.
`409 Conflict` hatası görürsen bot hâlâ bilgisayarda açık demektir.

**Discord botu:**
```bash
sudo systemctl start discord-bot
journalctl -u discord-bot -n 20 --no-pager
```
`Bot zaten çalışıyor` görürsen sunucuda ikinci bir kopya açık demektir.

**Telegram sohbet:** bu botu panelden yönetirsin. Aşağıdaki 6. adıma geç.
```bash
sudo systemctl start tg-sohbet
journalctl -u tg-sohbet -n 20 --no-pager
```

## 6. Telegram sohbet paneline gir ve hesapları bağla

Panel internete açık değildir, sadece sunucunun içinden dinler. Kendi bilgisayarından SSH tüneliyle bağlanırsın:
```bash
ssh -L 8090:127.0.0.1:8090 KULLANICI@VPS_IP
```
Bu pencere açıkken tarayıcıda **http://127.0.0.1:8090** adresini aç. Kullanıcı adı `.env`'deki `PANEL_USER` (Admin), şifre `PANEL_PASSWORD`.

Telegram hesap oturumları güvenlik nedeniyle taşınmadı. Hesapları yeniden bağlaman gerekiyor:
1. **Hesaplar** sekmesinde her hesap için **Giriş yap**'a bas.
2. Telegram, o hesabın telefonuna kod gönderir. **Kodları Farecix'ten iste**, numaralar onda.
3. İki adımlı doğrulama açıksa onun şifresini de Farecix verir.
4. Bütün hesaplar bağlanınca **Ayarlar**'da **"Panel açılınca botu başlat"** açık olsun. Ardından **Durum**'dan **Başlat**'a bas.

Hesaplar sunucuya bağlanınca, aynı hesapların bilgisayardaki oturumu kapatılmalı. Yoksa iki yerden aynı anda yazarlar.

### Paylaşım sekmesi
Paneldeki **Paylaşım** sekmesinden fotoğraf ve açıklama paylaşılır. İsteğe bağlı bir link butonu da eklenebilir.
- **Kim gönderir:** sohbet hesapları değil, resmi bot **Fendi Agent**.
- **Nereye gider:** seçilen gruplara ve kanallara, istenirse botu özelden başlatan üyelere.
- **Gerekli ayarlar:** `telegram-sohbet/.env` içinde `ANNOUNCE_BOT_TOKEN` (Fendi botunun token'ı) ve `ANNOUNCE_TEST_CHAT` (test için yönetici ID'leri) dolu olmalı.
- **Üye listesi:** Fendi botunun veritabanından okunur. İki proje `~/botlar` altında yan yana durduğu için ek ayar gerekmez.
- **Kanal yetkisi:** kanala paylaşım için botun o kanalda **"Mesaj gönder" yetkili yönetici** olması gerekir.

---

## Günlük kullanım

| İş | Komut |
|---|---|
| Durumu gör | `systemctl status fendi-bot tg-sohbet discord-bot` |
| Canlı log | `journalctl -u fendi-bot -f` (çıkmak için Ctrl+C) |
| Yeniden başlat | `sudo systemctl restart fendi-bot` |
| Durdur | `sudo systemctl stop fendi-bot` |

**Kodda güncelleme olunca:**
```bash
cd ~/botlar/fendi-bot && git pull && npm ci && sudo systemctl restart fendi-bot
cd ~/botlar/telegram-sohbet && git pull && .venv/bin/pip install -r requirements.txt && sudo systemctl restart tg-sohbet
cd ~/botlar/discord-bot && git pull && .venv/bin/pip install -r requirements.txt && sudo systemctl restart discord-bot
```
`git pull` senin `.env` ve veri dosyalarına dokunmaz.

**Yedek almak (haftada bir önerilir):**
```bash
cd ~/botlar && tar czf ~/yedek-$(date +%F).tgz */.env fendi-bot/data telegram-sohbet/{accounts.yaml,settings.yaml,data,sessions} discord-bot/data.json
```
Bu dosya Telegram oturumlarını da içerir. Güvenli bir yerde sakla.

## Sorun giderme

| Belirti | Neden / çözüm |
|---|---|
| Fendi: `409 Conflict` | Bot başka yerde de açık. Bilgisayardaki kopyanın kapandığından emin ol. |
| Fendi: Özel Deneme "kontrol edilemiyor" diyor | Bot `@betfendiresmi` kanalında yönetici değil. Kanal → Yöneticiler → Fendi Agent ekle. |
| Fendi: `node:sqlite` hatası | Node 22.13'ten eski. 1. adımdaki Node kurulumunu tekrarla. |
| Discord: `Bot zaten çalışıyor` | İkinci bir kopya açık: `ps aux \| grep bot.py` |
| Sohbet: hesaplar yazmıyor | Panel → Durum → canlı akış. Hesap girişleri tamam mı, bot başlatıldı mı, deneme modu kapalı mı? |
| Sohbet paneli açılmıyor | SSH tünel penceresi açık mı? `systemctl status tg-sohbet` |
| Paylaşım: kanal "Mesaj gönder yetkisi yok" diyor | Kanal → Yöneticiler → Fendi Agent → "Mesaj gönder" yetkisini aç, sonra panelde "Yeniden kontrol". |
| Paylaşım: "veritabanı bulunamadı" | Fendi botu `~/botlar/fendi-bot` altında değil. `.env`'de `FENDI_DB` ile tam yolu yaz. |
