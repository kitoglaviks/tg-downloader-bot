"""One-off avatar installation. Only runs when explicitly invoked by the operator."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InputProfilePhotoStatic
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

from .process import MediaError, ToolError, run
from .runtime import make_bot


async def install(bot: Bot) -> bool:
    # Telegram's static profile photo upload takes JPEG. Keep the original PNG in the package.
    image = Path(__file__).resolve().with_name("avatar.png")
    with TemporaryDirectory(prefix="videobot-avatar-") as temp:
        data = await run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(image),
                "-frames:v",
                "1",
                "-threads",
                "1",
                "-q:v",
                "2",
                "-c:v",
                "mjpeg",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            Path(temp),
            20,
        )
    photo = InputProfilePhotoStatic(photo=BufferedInputFile(data, filename="avatar.jpg"))
    return await bot.set_my_profile_photo(photo=photo, request_timeout=45)


async def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        async with make_bot(os.getenv("BOT_TOKEN", "").strip()) as bot:
            if await install(bot):
                print("Аватарка бота установлена.")
            else:
                raise SystemExit("Telegram не подтвердил установку аватарки.")
    except TokenValidationError:
        raise SystemExit("Проверьте BOT_TOKEN в файле .env.") from None
    except (MediaError, ToolError, OSError):
        raise SystemExit(
            "Не удалось подготовить аватарку. Проверьте FFmpeg и файл avatar.png."
        ) from None
    except TelegramAPIError as error:
        raise SystemExit(
            f"Telegram не принял аватарку ({type(error).__name__}). Проверьте токен и сеть."
        ) from None


if __name__ == "__main__":
    asyncio.run(main())
