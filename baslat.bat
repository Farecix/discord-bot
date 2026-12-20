@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [kurulum] Sanal ortam olusturuluyor...
    python -m venv .venv 2>nul || py -3 -m venv .venv
    if not exist ".venv\Scripts\python.exe" (
        echo Python 3.10+ bulunamadi. https://www.python.org/downloads/ adresinden kur ve "Add to PATH" sec.
        pause
        exit /b 1
    )
)

echo [kurulum] Paketler kontrol ediliyor...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo Paketler kurulamadi. Internet baglantini kontrol et.
    pause
    exit /b 1
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo.
    echo .env dosyasi olusturuldu. Not Defteri aciliyor:
    echo DISCORD_TOKEN= satirina bot token'ini yaz, kaydet, sonra baslat.bat'i tekrar calistir.
    notepad ".env"
    pause
    exit /b 0
)

".venv\Scripts\python.exe" -u bot.py %*
pause
