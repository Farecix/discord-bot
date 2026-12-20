# Mağaza sunucusu botu

Tek dosyalık bir discord.py botu. Rolleri, kategorileri, kanalları ve izinleri kurar, panelleri gönderir, ticket sistemini çalıştırır.

## Dosyalar
| Dosya | Ne işe yarar |
|---|---|
| `bot.py` | Botun tamamı |
| `config.json` | Tüm metinler, fiyatlar, kanal ve rol adları. İçinde `TODO` kalan alanlar varken kurulum çalışmaz |
| `.env` | `DISCORD_TOKEN` (zorunlu), `GUILD_ID` (boş bırak, bot kendisi doldurur). Kimseyle paylaşma |
| `data.json` | Botun tuttuğu ID'ler ve açık ticket kayıtları (otomatik oluşur) |
| `baslat.bat` | Çift tıkla: venv'i kurar, paketleri yükler, botu başlatır |
| `durdur.bat` | Arka planda çalışan botu durdurur (`bot.pid` dosyasındaki PID ile) |

## İlk kurulum
1. https://discord.com/developers/applications → **New Application**. **Bot** sekmesinde **Reset Token** → token'ı kopyala.
   *Application ID ve Public Key token yerine geçmez.*
2. `baslat.bat`'a çift tıkla. `.env` Not Defteri'nde açılır; `DISCORD_TOKEN=` satırına token'ı yapıştır, kaydet.
3. `baslat.bat`'ı tekrar çalıştır. Bot token'ı doğrular, Server Members ve Message Content intent'lerini kendisi açar ve bir davet linki yazar:
   `https://discord.com/oauth2/authorize?client_id=<APP_ID>&permissions=8&scope=bot%20applications.commands`
4. Linke tıkla ve sunucunu seç. Bot sunucuyu algılar, `GUILD_ID`'yi `.env`'ye yazar ve kurulumu yapar.
5. **Sunucu Ayarları → Roller** bölümünde botun rolünü **en üste** sürükle.

## Metinleri değiştirmek
`config.json`'u düzenle, sonra Discord'da `/setup refresh_messages:True` çalıştır. Eski paneller silinip yenileri gönderilir. Açılış duyurusu bir kez gönderilir, tekrar gönderilmez.

## Web sitesi
`website/index.html` dosyası `config.json`'dan üretilir: fiyatlar, SSS ve iade metni Discord'dakilerle aynıdır. Kurulum, kalıcı bir Discord davet linki oluşturup siteye ekler. Elle yeniden üretmek için: `python bot.py --website`. Siteyi yayınlamak için `website` klasörünü herhangi bir statik barındırma hizmetine (Netlify, Cloudflare Pages, GitHub Pages) yüklemen yeterli.

## Var olan kanallar
`config.json`'daki `aliases` alanları, sunucuda zaten bulunan kanalları ve kategorileri eşleştirir. Bot bunları kopyalamak yerine devralır, yeniden adlandırır ve izinlerini ayarlar; içindeki mesajlar silinmez. Eşleşmeyen kanallara dokunulmaz.

## Komutlar
- `python bot.py --selftest`: çevrimdışı test (token gerekmez)
- `python bot.py --verify`: sunucudaki gerçek izinleri tabloyla karşılaştırır
- `python bot.py --setup [--refresh]`: bağlanınca kurulumu çalıştırır
- Discord: `/setup`, `/announce`, `/add-customer`, `/remove-customer`, `/ticket-add`, `/ticket-remove`, `/ticket-close`

## Arka planda çalıştırma (PowerShell)
```powershell
Start-Process -FilePath ".venv\Scripts\python.exe" -ArgumentList "-u","bot.py" -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput logs\bot.log -RedirectStandardError logs\bot.err.log
```
Durdurmak için `durdur.bat`. Aynı anda iki kopya çalışmaz: ikincisi "Bot zaten çalışıyor" diyerek kapanır.
