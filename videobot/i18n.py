"""Small, in-memory catalogs. Each asyncio task inherits the initiating update's language."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_LOCALES = Path(__file__).with_name("locales")
CATALOGS = {
    lang: json.loads((_LOCALES / f"{lang}.json").read_text(encoding="utf-8")) for lang in ("ru", "en")
}
_language = ContextVar("language", default="ru")


def telegram_language(code: str | None) -> str:
    # Preserve the original language for clients that omit the optional tag.
    primary = (code or "ru").lower().replace("_", "-").split("-")[0]
    return "ru" if primary == "ru" else "en"


@contextmanager
def use_language(lang: str):
    token = _language.set(lang)
    try:
        yield
    finally:
        _language.reset(token)


def t(message: str, **values) -> str:
    return CATALOGS[_language.get()][message].format(**values)


def megabytes(size: int, precision: int) -> str:
    value = f"{size / 1_000_000:.{precision}f}"
    if _language.get() == "ru":
        value = value.replace(".", ",")
    return t("size.mb", value=value)
