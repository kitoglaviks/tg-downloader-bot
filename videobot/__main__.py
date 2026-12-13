import asyncio
import logging
import os
import shutil
from pathlib import Path

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.types import BotCommand
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

from .bot import VideoBot
from .media import configure_limits
from .runtime import api_settings, make_bot
from .store import DOWNLOAD_PRICE, Store

log = logging.getLogger(__name__)

COMMANDS = [
    BotCommand(command="start", description="Как скачать видео, плейлист или MP3"),
    BotCommand(command="help", description="Форматы и ограничения"),
    BotCommand(command="limits", description="Скачивания и бонусы на сегодня"),
    BotCommand(command="buy", description=f"Купить одно скачивание за {DOWNLOAD_PRICE} ⭐"),
    BotCommand(command="luck", description="Испытать удачу · выиграть от 1 до 3 скачиваний"),
    BotCommand(command="premium", description="Управление подпиской за Stars"),
    BotCommand(command="terms", description="Условия использования и подписки"),
    BotCommand(command="paysupport", description="Помощь с оплатой и возвратом"),
    BotCommand(command="privacy", description="Что хранит бот"),
    BotCommand(command="cancel", description="Отменить запрос"),
    BotCommand(command="id", description="Мой Telegram ID"),
]


def allowed_users(raw: str, field: str = "ALLOWED_USER_IDS") -> set[int]:
    if not raw.strip():
        return set()
    try:
        ids = {int(part.strip()) for part in raw.split(",")}
        if min(ids) <= 0:
            raise ValueError
        return ids
    except ValueError:
        raise SystemExit(f"Укажите числовые {field} через запятую либо оставьте поле пустым.") from None


async def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    token = os.getenv("BOT_TOKEN", "").strip()
    allowed = allowed_users(os.getenv("ALLOWED_USER_IDS", ""))
    admins = allowed_users(os.getenv("ADMIN_IDS", ""), "ADMIN_IDS")
    base, megabytes = api_settings()
    configure_limits(megabytes)
    if not token or token == "PASTE_TOKEN_HERE":
        raise SystemExit("Впишите токен от @BotFather в BOT_TOKEN в файле .env.")
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        raise SystemExit("Установите FFmpeg с ffprobe и добавьте их в PATH.")
    if not any(shutil.which(tool) for tool in ("deno", "node")):
        log.warning("Для полной поддержки YouTube установите Node.js 24 или Deno 2.3+.")
    try:
        bot = make_bot(token)
    except TokenValidationError:
        raise SystemExit("Неверный формат BOT_TOKEN. Проверьте .env.") from None
    store = Store(
        os.getenv("DB_PATH") or "data/bot.sqlite3", os.getenv("BOT_TIMEZONE") or "Europe/Moscow"
    )
    service = VideoBot(bot, allowed, store=store, admins=admins)
    bot.session.middleware.register(service.access.persist_receipts)
    cleanup = None
    try:
        for attempt in range(16):
            try:
                me = await bot.get_me(request_timeout=10)
                break
            except TelegramNetworkError:
                if not base or attempt >= 15:
                    raise
                await asyncio.sleep(2)
        if (await bot.get_webhook_info()).url:
            raise SystemExit(
                "У бота уже настроен webhook. Для работы через polling используйте отдельного "
                "бота или отключите прежний webhook."
            )
        await bot.set_my_commands(COMMANDS)
        cleanup = asyncio.create_task(service.cleanup_loop())
        log.info(
            "Бот @%s запущен. Доступ — %s.",
            me.username,
            "по списку ID" if allowed else "всем в личных сообщениях",
        )
        await service.dispatcher().start_polling(
            bot,
            allowed_updates=["message", "callback_query", "pre_checkout_query"],
            close_bot_session=False,
            tasks_concurrency_limit=32,
            tasks_shutdown_timeout=5,
        )
    except TelegramUnauthorizedError:
        raise SystemExit("Telegram не принял BOT_TOKEN. Проверьте токен от @BotFather.") from None
    except TelegramAPIError as error:
        raise SystemExit(
            f"Не удалось подключиться к Telegram ({type(error).__name__}). Проверьте сеть и токен."
        ) from None
    finally:
        if cleanup:
            cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)
        await service.close()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
