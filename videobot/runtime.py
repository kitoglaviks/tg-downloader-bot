"""Explicit choice of the cloud endpoint or an operator-provided Bot API server."""

import os
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer


def api_settings() -> tuple[str, int]:
    base = os.getenv("BOT_API_BASE", "").strip().rstrip("/")
    if base:
        parsed = urlsplit(base)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise SystemExit("BOT_API_BASE должен содержать только протокол, адрес и порт сервера.")
        if parsed.hostname.lower() == "api.telegram.org":
            if base != "https://api.telegram.org":
                raise SystemExit("Для облачного API оставьте BOT_API_BASE пустым.")
            base = ""
    raw = os.getenv("UPLOAD_LIMIT_MB", "").strip() or "49"
    ceiling = 2000 if base else 49
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 4 or not 1 <= int(raw) <= ceiling:
        raise SystemExit(f"Для выбранного API укажите UPLOAD_LIMIT_MB от 1 до {ceiling}.")
    return base, int(raw)


def make_bot(token: str) -> Bot:
    base, _ = api_settings()
    # Use streamed multipart uploads, so a separate server does not need our filesystem.
    session = AiohttpSession(api=TelegramAPIServer.from_base(base)) if base else None
    return Bot(token=token, session=session, default=DefaultBotProperties(link_preview_is_disabled=True))
