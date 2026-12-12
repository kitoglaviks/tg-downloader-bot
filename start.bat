@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
docker compose version >nul 2>&1
if errorlevel 1 goto nodocker
docker info >nul 2>&1
if errorlevel 1 goto nodocker
if not exist .env copy /Y .env.example .env >nul
findstr /R /B "BOT_TOKEN=[0-9][0-9]*:" .env >nul
if errorlevel 1 (
  echo Получите токен в @BotFather командой /newbot.
  echo Замените PASTE_TOKEN_HERE в Блокноте, сохраните файл и закройте его.
  start "" /wait notepad.exe "%CD%\.env"
)
findstr /R /B "BOT_TOKEN=[0-9][0-9]*:" .env >nul
if errorlevel 1 (
  echo Проверьте строку BOT_TOKEN в файле .env и повторите запуск.
  goto failed
)
docker compose up -d --build
if errorlevel 1 goto failed
echo Контейнер запущен. Откройте своего бота и отправьте /start.
echo Если ALLOWED_USER_IDS пуст, бот отвечает всем в личных сообщениях.
echo Проверка подключения — docker compose logs --tail=20 bot
pause
exit /b 0

:nodocker
echo Установите и запустите Docker Desktop с поддержкой Linux-контейнеров.
:failed
pause
exit /b 1
