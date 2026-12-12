"""Explicit, one-off migration helper. Never imported during normal startup."""

import asyncio
import os
import sys
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv


async def main():
    if sys.argv[1:] != ["--confirm-migration"]:
        raise SystemExit("Сначала остановите polling. Для выхода из облака укажите --confirm-migration.")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        async with Bot(token=os.getenv("BOT_TOKEN", "").strip()) as bot:
            if await bot.log_out():
                print(
                    "Выход подтверждён. Можно запускать свой сервер. Возврат в облако возможен через 10 минут."
                )
            else:
                raise SystemExit("Выход из облачного API не подтверждён.")
    except (TelegramAPIError, TokenValidationError) as error:
        raise SystemExit(
            f"Выход не подтверждён ({type(error).__name__}). Проверьте конфигурацию."
        ) from None


if __name__ == "__main__":
    asyncio.run(main())
