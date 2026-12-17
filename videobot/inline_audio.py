"""One-tap audio in the chat where an inline result was selected."""

import asyncio
import hashlib
import logging
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InputMediaAudio,
    InputTextMessageContent,
    LinkPreviewOptions,
)

from . import media
from .i18n import t
from .process import MediaError
from .search import Hit
from .store import Store

log = logging.getLogger(__name__)
PICK_TTL = 600
MAX_PICKS = 2048
PREFIX = "audio_"


@dataclass(frozen=True)
class Pick:
    owner: int
    hit: Hit
    expires: float
    ready: bool


def stale_id(error: TelegramBadRequest) -> bool:
    return any(
        s in error.message.lower()
        for s in (
            "file identifier",
            "file_id",
            "file reference",
            "file_reference",
            "file not found",
            "wrong remote file",
            "invalid file",
            "file is unavailable",
        )
    )


class InlineAudio:
    def __init__(
        self,
        bot: Bot,
        store: Store,
        cache_chat: int | None,
        fetches: asyncio.Semaphore,
        workspaces: asyncio.Semaphore,
        encoder: asyncio.Semaphore,
    ):
        self.bot = bot
        self.store = store
        self.cache_chat = cache_chat
        self.fetches = fetches
        self.workspaces = workspaces
        self.encoder = encoder
        self.picks: OrderedDict[str, Pick] = OrderedDict()
        self.active: dict[int, asyncio.Task] = {}
        self.locks: WeakValueDictionary[bytes, asyncio.Lock] = WeakValueDictionary()

    def key(self, hit: Hit) -> bytes:
        # Bot API file IDs are scoped to a bot. A larger limit may allow a better encode.
        return hashlib.sha256(f"{self.bot.id}:{hit.video_id}:{media.UPLOAD_LIMIT}".encode()).digest()

    def prune(self):
        now = time.monotonic()
        while self.picks and next(iter(self.picks.values())).expires <= now:
            self.picks.popitem(last=False)

    def results(self, uid: int, items: tuple[Hit, ...]):
        self.prune()
        balance = self.store.balance(uid)
        if not balance.allowed:
            return []
        results = []
        for hit in items:
            # A native cached result is delivered before the bot is notified.
            # Metered users need an atomic quota check on selection, even for warm files.
            file_id = self.store.audio_file(self.key(hit)) if balance.unlimited else None
            token = PREFIX + secrets.token_urlsafe(16)
            self.picks[token] = Pick(uid, hit, time.monotonic() + PICK_TTL, bool(file_id))
            if len(self.picks) > MAX_PICKS:
                self.picks.popitem(last=False)
            if file_id:
                results.append(InlineQueryResultCachedAudio(id=token, audio_file_id=file_id))
                continue
            # Telegram supplies inline_message_id only when the result has a keyboard.
            # This also lets the sender recover if feedback is delayed or turned off.
            button = InlineKeyboardButton(text=t("inline.request"), callback_data=token)
            results.append(
                InlineQueryResultArticle(
                    id=token,
                    title=hit.title,
                    description=hit.details or "YouTube",
                    thumbnail_url=f"https://i.ytimg.com/vi/{hit.video_id}/mqdefault.jpg",
                    input_message_content=InputTextMessageContent(
                        message_text=t("inline.loading", title=hit.title),
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    ),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
                )
            )
        return results

    def forget_results(self, results):
        for result in results:
            pick = self.picks.pop(result.id, None)
            if pick and pick.ready:
                self.store.cache_audio(self.key(pick.hit), None)

    async def notice(self, message: str, text: str):
        with suppress(TelegramAPIError):
            await self.bot.edit_message_text(inline_message_id=message, text=text, reply_markup=None)

    async def select(
        self,
        uid: int,
        token: str,
        message: str | None,
        *,
        permitted: bool,
        busy: bool,
        full: bool,
        manual: bool = False,
    ) -> str:
        self.prune()
        pick = self.picks.get(token)
        if manual and not pick and uid in self.active:
            return t("inline.started")
        if not pick or pick.owner != uid or not permitted:
            return t("error.expired")
        if pick.ready:
            if not manual:
                self.picks.pop(token)
                balance = self.store.balance(uid)
                if balance.unlimited:
                    self.store.delivered(uid, balance)
            return ""
        if not message:
            return t("error.expired")
        # No await between checking the pick, consuming it and reserving the user's slot.
        self.picks.pop(token)
        error = ""
        if not self.store.balance(uid).allowed:
            error = t("inline.limit")
        elif uid in self.active or busy:
            error = t("inline.busy")
        elif full:
            error = t("error.overload")
        if error:
            await self.notice(message, error)
            return error
        task = asyncio.create_task(self._deliver(uid, message, pick.hit))
        self.active[uid] = task

        def done(finished):
            if self.active.get(uid) is finished:
                del self.active[uid]

        task.add_done_callback(done)
        return t("inline.started")

    async def _replace(self, uid: int, message: str, file_id: str):
        balance = self.store.balance(uid)
        if not balance.allowed:
            raise MediaError(t("inline.limit"))
        result = await self.bot.edit_message_media(
            inline_message_id=message,
            media=InputMediaAudio(media=file_id),
            reply_markup=None,
        )
        if not result:
            raise MediaError(t("inline.failed"))
        self.store.delivered(uid, balance)

    @asynccontextmanager
    async def _stage(self, uid: int, hit: Hit, output: media.Output):
        # Telegram cannot accept multipart bytes in an inline edit. Upload privately first.
        target = self.cache_chat or uid
        try:
            sent = await self.bot.send_audio(
                chat_id=target,
                audio=FSInputFile(output.path, filename=hit.video_id + output.path.suffix),
                title=hit.title[:64],
                performer=hit.author[:64] or None,
                duration=output.duration,
                disable_notification=True,
                request_timeout=media.upload_timeout(),
            )
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if not self.cache_chat and (
                isinstance(exc, TelegramForbiddenError) or "chat not found" in exc.message.lower()
            ):
                raise MediaError(t("inline.start")) from None
            raise
        try:
            if not sent.audio or not sent.audio.file_id:
                raise MediaError(t("inline.failed"))
            yield sent.audio.file_id
        finally:
            # Only the temporary message sent by this call, never the inline result.
            try:
                await self.bot.delete_message(chat_id=target, message_id=sent.message_id)
            except TelegramAPIError as exc:
                log.warning("Temporary audio cleanup failed (%s)", type(exc).__name__)

    async def _deliver(self, uid: int, message: str, hit: Hit):
        key = self.key(hit)
        lock = self.locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                if cached := self.store.audio_file(key):
                    try:
                        await self._replace(uid, message, cached)
                        return
                    except TelegramBadRequest as exc:
                        if not stale_id(exc):
                            raise
                        self.store.cache_audio(key, None)
                async with self.workspaces:
                    with TemporaryDirectory(prefix="videobot-") as temp:
                        folder = Path(temp)
                        async with self.fetches:
                            clip = await media.inspect_link(hit.url, folder)
                            choice = media.best_audio_choice(clip)
                            source = await media.download(clip, choice, folder)
                        async with self.encoder:
                            output = await media.inline_audio_file(source)
                        async with self._stage(uid, hit, output) as file_id:
                            await self._replace(uid, message, file_id)
                            self.store.cache_audio(key, file_id)
        except asyncio.CancelledError:
            await self.notice(message, t("inline.cancelled"))
            raise
        except MediaError as exc:
            await self.notice(message, str(exc))
        except TelegramRetryAfter as exc:
            await self.notice(message, t("error.wait", retry_after=exc.retry_after))
        except Exception as exc:  # noqa: BLE001 - background task boundary
            # Do not log the search query, chat, bot token or temporary media URLs.
            log.warning("Inline audio delivery failed (%s)", type(exc).__name__)
            await self.notice(message, t("inline.failed"))
