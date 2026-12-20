@echo off
cd /d "%~dp0"
if not exist "bot.pid" (
    echo Calisan bot bulunamadi ^(bot.pid yok^).
    pause
    exit /b 0
)
set /p BOTPID=<bot.pid
echo Bot durduruluyor (PID %BOTPID%)...
taskkill /PID %BOTPID% /T /F
del bot.pid 2>nul
pause
