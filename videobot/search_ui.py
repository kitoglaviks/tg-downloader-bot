"""Private search menus and shareable YouTube cards for Telegram inline mode."""

import asyncio
import secrets
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    LinkPreviewOptions,
)

from .i18n import t
from .process import MediaError
from .search import CACHE_SIZE, CACHE_TTL, Hit, Query, Search, query_from_text

PAGE_SIZE = 5
TYPING_DELAY = 0.4


@dataclass
class SearchMenu:
    query: Query
    hits: tuple[Hit, ...] | None = None
    page: int = 0

    def render(self, key: str) -> tuple[str, InlineKeyboardMarkup]:
        def button(label: str, action: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(text=label, callback_data=f"{key}:{action}")

        hits = self.hits or ()
        first = self.page * PAGE_SIZE
        lines = [t("search.music" if self.query.music else "search.videos", title=self.query.title)]
        rows = []
        if not hits:
            lines.append(t("search.empty"))
        for index, hit in enumerate(hits[first : first + PAGE_SIZE], first):
            detail = f"\n{hit.details}" if hit.details else ""
            lines.append(f"{index + 1}. {hit.title}{detail}")
            short = hit.title if len(hit.title) <= 42 else hit.title[:41].rstrip() + "…"
            rows.append([button(f"{index + 1} · {short}", f"pick{index}")])
        pages = []
        if first:
            pages.append(button(t("search.prev"), "prev"))
        if first + PAGE_SIZE < len(hits):
            pages.append(button(t("search.next"), "next"))
        if pages:
            rows.append(pages)
        rows.append(
            [
                button(t("search.to_video" if self.query.music else "search.to_music"), "switch"),
                button(t("button.cancel"), "cancel"),
            ]
        )
        return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def article(item: Hit, music: bool, username: str) -> InlineQueryResultArticle:
    # Only public video IDs leave the bot. Downloads always run as the person opening the link.
    formats = [("a", "🎧 MP3"), ("v", "🎬 MP4")]
    if not music:
        formats.reverse()
    buttons = [
        InlineKeyboardButton(text=label, url=f"https://t.me/{username}?start=yt_{kind}_{item.video_id}")
        for kind, label in formats
    ]
    text = "\n".join(filter(None, (item.title, item.details, item.url)))
    return InlineQueryResultArticle(
        id=("a_" if music else "v_") + item.video_id,
        title=item.title,
        description=item.details or ("YouTube Music" if music else "YouTube"),
        thumbnail_url=f"https://i.ytimg.com/vi/{item.video_id}/mqdefault.jpg",
        input_message_content=InputTextMessageContent(
            message_text=text,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]),
    )


class InlineSearch:
    def __init__(self, bot: Bot, search: Search):
        self.bot = bot
        self.search = search
        self.username = ""
        self._running: dict[int, asyncio.Task] = {}
        self._private: OrderedDict[str, tuple[int, float, Query]] = OrderedDict()

    def prune(self):
        now = time.monotonic()
        while self._private and next(iter(self._private.values()))[1] <= now:
            self._private.popitem(last=False)

    def private_query(self, user: int, token: str) -> Query | None:
        self.prune()
        saved = self._private.get(token)
        return saved[2] if saved and saved[0] == user else None

    def _save(self, user: int, query: Query) -> str:
        self.prune()
        token = "find_" + secrets.token_urlsafe(12)
        self._private[token] = (user, time.monotonic() + CACHE_TTL, query)
        if len(self._private) > CACHE_SIZE:
            self._private.popitem(last=False)
        return token

    async def close(self):
        pending = list(self._running.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._private.clear()

    async def _lookup(self, query: Query) -> tuple[Hit, ...]:
        if (items := self.search.cached(query)) is not None:
            return items
        await asyncio.sleep(TYPING_DELAY)
        async with asyncio.timeout(7):
            return await self.search.lookup(query)

    async def answer(self, request: InlineQuery, permitted: bool):
        uid = request.from_user.id
        old = self._running.pop(uid, None)
        if old:
            old.cancel()
        results = []
        button = None
        query = query_from_text(request.query)
        if permitted and not request.offset:
            if not query:
                button = InlineQueryResultsButton(text=t("search.inline_hint"), start_parameter="search")
            else:
                task = self._running[uid] = asyncio.create_task(self._lookup(query))
                try:
                    items = await task
                    results = [article(item, query.music, self.username) for item in items]
                    label = t("search.private" if items else "search.no_inline")
                    button = InlineQueryResultsButton(text=label, start_parameter=self._save(uid, query))
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                except (TimeoutError, MediaError):
                    button = InlineQueryResultsButton(
                        text=t("search.retry_private"), start_parameter=self._save(uid, query)
                    )
                finally:
                    if self._running.get(uid) is task:
                        del self._running[uid]
        # Telegram may already have expired a query when the user types another letter.
        with suppress(TelegramAPIError):
            await self.bot.answer_inline_query(
                request.id,
                results=results,
                button=button,
                is_personal=True,
                cache_time=20 if results else 0,
                next_offset="",
                request_timeout=3,
            )
