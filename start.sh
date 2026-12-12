#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! docker compose version >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo 'Установите и запустите Docker с Compose, затем повторите запуск.' >&2
  exit 1
fi
if [[ ! -f .env ]]; then
  umask 077
  echo 'В Telegram откройте @BotFather, отправьте /newbot и скопируйте токен.'
  read -r -s -p 'Вставьте токен и нажмите Enter (ввод скрыт) ' token
  echo
  if [[ ! "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]]; then
    echo 'Неверный формат токена. Запустите скрипт заново.' >&2
    exit 1
  fi
  printf 'BOT_TOKEN=%s\nALLOWED_USER_IDS=\nBOT_MEMORY_LIMIT=2g\nADMIN_IDS=\nBOT_TIMEZONE=Europe/Moscow\nBOT_API_BASE=\nUPLOAD_LIMIT_MB=49\n' "$token" > .env
  unset token
fi
if ! grep -Eq '^BOT_TOKEN=[0-9]+:[A-Za-z0-9_-]+[[:space:]]*$' .env; then
  echo 'Проверьте строку BOT_TOKEN в файле .env.' >&2
  exit 1
fi

docker compose up -d --build
echo 'Контейнер запущен. Откройте своего бота в Telegram и отправьте /start.'
echo 'Для проверки подключения выполните docker compose logs --tail=20 bot.'
echo 'Если ALLOWED_USER_IDS пуст, бот отвечает всем в личных сообщениях.'
