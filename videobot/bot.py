import asyncio
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, Dispatcher
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramRetryAfter,
)
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InputMediaDocument,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)

from . import media as formats
from .access import Access
from .chapters import Chapter, with_chapters
from .i18n import megabytes, t
from .inline_audio import PREFIX, InlineAudio
from .language import Language
from .links import PLAYLIST_BASE, playlist_url, video_url
from .media import (
    Choice,
    Clip,
    MediaError,
    Output,
    RateLimited,
    convert,
    download,
    download_photos,
    inspect_link,
)
from .playlist import FORMATS, Playlist, choose_format, inspect_playlist
from .progress import Progress, Report, UploadFile, bar, fraction
from .search import VIDEO_ID, WATCH, Query, Search, query_from_text
from .search_ui import PAGE_SIZE, InlineSearch, SearchMenu
from .store import BONUS, DOWNLOAD_PRICE, FREE, Store

log = logging.getLogger(__name__)
MENU_LIFETIME = 600
MAX_MENUS = 64
MAX_JOBS = 10
MAX_FILES = 256
LINK_LIFETIME = 120


def duration_text(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def menu_text(clip: Clip) -> str:
    duration = f" · {duration_text(clip.duration)}" if clip.duration else ""
    if clip.post:
        sound = (
            t("menu.audio_separate", duration=duration) if clip.audio_choices() else t("menu.no_audio")
        )
        return t("menu.photos", title=clip.title, count=len(clip.post.images), sound=sound)
    video = any(c.kind == "v" for c in clip.choices())
    note = ""
    if not clip.has_audio:
        note = t("menu.silent")
    elif clip.audio_only:
        note = t("menu.song")
    elif not video:
        note = t("menu.audio_only")
    elif not clip.sides:
        note = t("menu.resolution")
    return t(
        "menu.video",
        title=clip.title,
        duration=duration,
        note=note,
        limit=formats.UPLOAD_LIMIT // 1_000_000,
    )


def keyboard(
    key: str,
    choices: list[Choice] | tuple[Choice, ...] | None = None,
    again: bool = False,
    *,
    select: bool = False,
    resume: bool = False,
) -> InlineKeyboardMarkup:
    def button(text: str, code: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=f"{key}:{code}")

    if again:
        return InlineKeyboardMarkup(inline_keyboard=[[button(t("button.format"), "more")]])
    video = [button(c.label, c.code) for c in choices or [] if c.kind == "v"]
    rows = [video[i : i + 2] for i in range(0, len(video), 2)]
    if select:
        rows.extend([[button(t("button.one"), "one")], [button(t("button.playlist"), "all")]])
    if resume:
        rows.append([button(t("button.resume"), "resume")])
    rows.extend([button(c.label, c.code)] for c in choices or [] if c.kind == "p")
    rows.extend([button("🎧 " + c.label, c.code)] for c in choices or [] if c.kind == "a")
    rows.append([button(t("button.cancel"), "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def display_name(title: str) -> str:
    value = re.sub(r"[^\w .()-]", "_", title, flags=re.UNICODE).strip(" ._")[:60]
    return value or "video"


@dataclass
class Job:
    user: int
    url: str
    key: str = field(default_factory=lambda: secrets.token_hex(6))
    message_id: int = 0
    clip: Clip | None = None
    task: asyncio.Task | None = None
    updated: float = field(default_factory=time.monotonic)
    inspected: float = 0.0
    collection_url: str | None = None
    playlist: Playlist | None = None
    progress: Progress = field(default_factory=Progress)
    search: SearchMenu | None = None
    preferred: str = ""

    def format_keyboard(self, *, again: bool = False) -> InlineKeyboardMarkup:
        choices = self.clip.choices() if self.clip else []
        preferred = [c for c in choices if c.kind == self.preferred]
        markup = keyboard(self.key, preferred or choices, again)
        extra = []
        if not again and preferred and len(preferred) < len(choices):
            extra.append(
                InlineKeyboardButton(text=t("search.formats"), callback_data=f"{self.key}:more")
            )
        if self.search:
            extra.append(InlineKeyboardButton(text=t("search.back"), callback_data=f"{self.key}:back"))
        if extra:
            markup.inline_keyboard.insert(len(markup.inline_keyboard) if again else -1, extra)
        return markup

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()


@dataclass(frozen=True)
class FileCaption:
    """Cache source facts so a resend uses the current language and playlist position."""

    title: str
    size: int
    dimensions: str = ""
    silent: bool = False
    chapters: tuple[Chapter, ...] = ()

    def render(self, prefix: str, choice: Choice) -> tuple[str, tuple[str, ...]]:
        label = choice.label if choice.kind == "a" else f"MP4 · {self.dimensions}"
        base = f"{prefix}{self.title}\n{label} · {megabytes(self.size, 2)}"
        if self.silent and choice.kind == "v":
            base += t("caption.silent")
        return with_chapters(base, self.chapters)


@dataclass(frozen=True)
class SentFile:
    file_id: str
    caption: FileCaption
    expires: float


@dataclass(frozen=True)
class Delivery:
    message_id: int | None = None
    replies: tuple[str, ...] = ()

    async def send_replies(self, bot: Bot, user: int) -> None:
        # A failed optional reply must never cause a duplicate delivery or refund.
        if self.message_id and self.replies:
            reply = ReplyParameters(message_id=self.message_id)
            with suppress(TelegramAPIError):
                for part in self.replies:
                    await bot.send_message(user, part, reply_parameters=reply, disable_notification=True)


class VideoBot:
    def __init__(
        self,
        bot: Bot,
        allowed: set[int],
        workers: int = 2,
        *,
        store: Store | None = None,
        admins: set[int] | None = None,
        cache_chat: int | None = None,
    ):
        self.bot = bot
        self.store = store or Store()
        self.language = Language(bot, self.store)
        self.search = Search()
        self.access = Access(bot, self.store, admins or set(), allowed)
        self.heartbeat = os.getenv("HEARTBEAT_PATH")
        self.jobs: dict[int, Job] = {}
        # A long encode or Telegram upload must not block metadata requests.
        self.fetches = asyncio.Semaphore(workers)
        self.workspaces = asyncio.Semaphore(1 if formats.UPLOAD_LIMIT > 380_000_000 else workers)
        self.encoder = asyncio.Semaphore(1)
        self.audio = InlineAudio(
            bot, self.store, cache_chat, self.fetches, self.workspaces, self.encoder
        )
        self.inline = InlineSearch(bot, self.search, self.audio)
        self.files: OrderedDict[tuple[int, str, Choice], SentFile] = OrderedDict()

    @property
    def allowed(self) -> set[int]:
        return self.access.allowed

    @allowed.setter
    def allowed(self, ids: set[int]):
        self.access.allowed = ids

    def dispatcher(self) -> Dispatcher:
        dp = Dispatcher()
        dp.update.outer_middleware(self.language.middleware)
        dp.message.register(self.message)
        dp.callback_query.register(self.callback)
        dp.inline_query.register(self.inline_query)
        dp.chosen_inline_result.register(self.chosen_inline_result)
        dp.pre_checkout_query.register(self.access.checkout)
        return dp

    async def inline_query(self, query: InlineQuery) -> None:
        await self.inline.answer(query, self.access.permitted(query.from_user.id))

    async def chosen_inline_result(self, chosen: ChosenInlineResult) -> None:
        if chosen.result_id.startswith(PREFIX):
            await self.select_audio(chosen.from_user.id, chosen.result_id, chosen.inline_message_id)

    async def select_audio(self, user: int, token: str, message: str | None, *, manual=False) -> str:
        private = self.jobs.get(user)
        return await self.audio.select(
            user,
            token,
            message,
            manual=manual,
            permitted=self.access.permitted(user),
            busy=bool(private and private.busy),
            full=self.full(),
        )

    def prune(self) -> None:
        self.search.prune()
        self.inline.prune()
        now = time.monotonic()
        for key, sent in list(self.files.items()):
            if sent.expires <= now:
                del self.files[key]
        for uid, job in list(self.jobs.items()):
            if not job.busy and now - job.updated >= MENU_LIFETIME:
                del self.jobs[uid]

    async def cleanup_loop(self) -> None:
        day = self.store.day()
        while True:
            if self.heartbeat:
                Path(self.heartbeat).touch()
            await asyncio.sleep(30)
            self.prune()
            if day != self.store.day():
                self.store.clean()
                day = self.store.day()

    async def close(self) -> None:
        tasks = [j.task for j in self.jobs.values() if j.busy]
        tasks.extend(self.audio.active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.inline.close()
        await self.search.close()
        self.jobs.clear()
        self.files.clear()
        self.store.close()

    def full(self) -> bool:
        return len(self.audio.active) + sum(j.busy for j in self.jobs.values()) >= MAX_JOBS

    async def status(self, job: Job, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
        if job.message_id:
            try:
                await self.bot.edit_message_text(
                    chat_id=job.user,
                    message_id=job.message_id,
                    text=text,
                    reply_markup=markup,
                )
                return
            except TelegramBadRequest as error:
                if "not modified" in error.message.lower():
                    return
                # A user can delete the progress message. Re-create it in this chat.
        msg = await self.bot.send_message(chat_id=job.user, text=text, reply_markup=markup)
        job.message_id = msg.message_id

    async def cancel(self, job: Job) -> None:
        if self.jobs.get(job.user) is not job:
            return
        del self.jobs[job.user]
        if job.busy:
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
        note = t("status.cancelled")
        if job.playlist and job.playlist.choice and not job.playlist.finished:
            note = t(
                "playlist.stopped", summary=job.playlist.summary(), resume_url=job.playlist.resume_url
            )
        await self.status(job, note)

    async def message(self, message: Message) -> None:
        if message.chat.type != "private":
            return
        if message.successful_payment or message.refunded_payment:
            await self.access.payment(message)
            return
        if not message.from_user or message.from_user.is_bot or message.chat.id != message.from_user.id:
            return
        user = message.from_user.id
        text = (message.text or message.caption or "").strip()
        command = text.split(maxsplit=1)[0].split("@")[0].lower() if text else ""
        if command == "/language":
            await self.language.show(user)
            return
        if command == "/id":
            await self.bot.send_message(user, t("help.id", user=user))
            return
        if command in {"/paysupport", "/support", "/privacy", "/terms"} or (
            command == "/premium" and self.store.active(user)
        ):
            await self.access.message(user, text, command)
            return
        if not self.access.permitted(user):
            await self.bot.send_message(user, t("error.denied"))
            return
        if await self.access.message(user, text, command):
            return
        self.prune()
        job = self.jobs.get(user)
        parts = text.split(maxsplit=1)
        arg = parts[1] if len(parts) == 2 else ""
        start = arg if command == "/start" else ""
        if start == "limits":
            await self.access.limits(user)
        elif command in {"/start", "/help"} and not (
            start == "search" or start.startswith(("yt_", "find_"))
        ):
            account = (
                t("access.admin") + t("help.admin")
                if user in self.access.admins
                else t("help.user", free=FREE, bonus=BONUS, download_price=DOWNLOAD_PRICE)
            )
            await self.bot.send_message(
                user, t("help.main", account=account, username=self.inline.username or "botname")
            )
        elif command == "/cancel":
            if task := self.audio.active.get(user):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await self.bot.send_message(user, t("inline.cancelled"))
            elif job:
                await self.cancel(job)
            else:
                await self.bot.send_message(user, t("status.idle"))
        elif user in self.audio.active or (job and job.busy):
            await self.bot.send_message(user, t("error.busy"))
        else:
            url = ""
            query = None
            preferred = ""
            if start.startswith("yt_"):
                match = re.fullmatch(rf"yt_([av])_({VIDEO_ID})", start)
                if not match:
                    await self.bot.send_message(user, t("error.link"))
                    return
                preferred, url = match[1], WATCH + match[2]
            elif start.startswith("find_"):
                query = self.inline.private_query(user, start)
                if not query:
                    await self.bot.send_message(user, t("search.expired"))
                    return
            elif start == "search" or command in {"/search", "/music"}:
                music = command == "/music"
                if not arg or start == "search":
                    query = Query("", music)
                else:
                    query = query_from_text(arg, music=music)
            else:
                url = video_url(text) or playlist_url(text)
                if not url and message.text and not text.startswith("/"):
                    waiting = job.search.query if job and job.search else None
                    music = waiting.music if waiting and not waiting.title else None
                    query = query_from_text(text, music=music)
            if not url and not query:
                await self.bot.send_message(user, t("error.link"))
                return
            if url and not self.store.balance(user).allowed:
                await self.access.limits(user, t("limits.exhausted"))
                return
            if self.full():
                await self.bot.send_message(user, t("error.overload"))
                return
            if not job and len(self.jobs) >= MAX_MENUS:
                idle = min((j for j in self.jobs.values() if not j.busy), key=lambda j: j.updated)
                del self.jobs[idle.user]
            previous = job
            job = self.jobs[user] = Job(user, url or "", preferred=preferred)
            if query:
                job.search = SearchMenu(query)
            elif not start and not url.startswith(PLAYLIST_BASE):
                job.collection_url = playlist_url(text)
            if (
                previous
                and url
                and not previous.playlist
                and previous.url == url
                and time.monotonic() - previous.inspected < LINK_LIFETIME
            ):
                job.clip, job.inspected = previous.clip, previous.inspected
            job.task = asyncio.create_task(self.process(job))

    async def search_callback(self, callback: CallbackQuery, job: Job, code: str):
        menu = job.search
        assert menu is not None
        hits = menu.hits or ()
        first = menu.page * PAGE_SIZE
        if self.full():
            await self.bot.answer_callback_query(callback.id, text=t("error.overload"), show_alert=True)
            return
        if job.url and code == "back":
            job.url, job.clip, job.preferred = "", None, ""
        elif not job.url and code == "switch" and menu.query.title:
            job.search = SearchMenu(Query(menu.query.title, not menu.query.music))
        elif not job.url and code == "next" and first + PAGE_SIZE < len(hits):
            menu.page += 1
        elif not job.url and code == "prev" and first:
            menu.page -= 1
        elif (
            not job.url
            and (pick := re.fullmatch(r"pick([0-9])", code))
            and first <= int(pick[1]) < min(len(hits), first + PAGE_SIZE)
        ):
            if not self.store.balance(job.user).allowed:
                await self.bot.answer_callback_query(callback.id)
                await self.access.limits(job.user, t("limits.exhausted"))
                return
            job.url = hits[int(pick[1])].url
            job.preferred = "a" if menu.query.music else ""
        else:
            await self.bot.answer_callback_query(callback.id, text=t("error.expired"), show_alert=True)
            return
        # A late tap on the previous page must not select a different item.
        job.key = secrets.token_hex(6)
        job.task = asyncio.create_task(self.process(job))
        await self.bot.answer_callback_query(callback.id)

    async def callback(self, callback: CallbackQuery) -> None:
        if (callback.data or "").startswith(PREFIX):
            reply = await self.select_audio(
                callback.from_user.id, callback.data, callback.inline_message_id, manual=True
            )
            await self.bot.answer_callback_query(callback.id, text=reply or None)
            return
        if (callback.data or "").startswith("language:"):
            await self.language.callback(callback)
            return
        if await self.access.callback(callback):
            return
        self.prune()
        user = callback.from_user.id
        job = self.jobs.get(user)
        key, _, code = (callback.data or "").partition(":")
        if (
            not job
            or key != job.key
            or not callback.message
            or callback.message.chat.id != user
            or callback.message.message_id != job.message_id
            or not self.access.permitted(user)
        ):
            await self.bot.answer_callback_query(callback.id, text=t("error.expired"), show_alert=True)
            return
        if code == "cancel":
            await self.cancel(job)
            await self.bot.answer_callback_query(callback.id)
            return
        if job.busy or user in self.audio.active:
            await self.bot.answer_callback_query(callback.id, text=t("error.busy"))
            return
        if job.search and (not job.url or code == "back"):
            await self.search_callback(callback, job, code)
            return
        if job.collection_url and code in ("one", "all"):
            if self.full():
                await self.bot.answer_callback_query(
                    callback.id, text=t("error.overload"), show_alert=True
                )
                return
            if code == "all":
                job.url, job.clip = job.collection_url, None
            job.collection_url = None
            job.task = asyncio.create_task(self.process(job))
            await self.bot.answer_callback_query(callback.id)
            return
        if job.playlist:
            listing = job.playlist
            if listing.choice:
                choice = listing.choice if code == "resume" and not listing.finished else None
            else:
                choice = next((c for c in FORMATS if c.code == code), None)
            if not choice or self.full():
                await self.bot.answer_callback_query(
                    callback.id,
                    text=t("error.overload") if choice else t("error.expired"),
                    show_alert=True,
                )
                return
            job.task = asyncio.create_task(self.process(job, choice))
            await self.bot.answer_callback_query(callback.id)
            return
        if not job.clip or job.collection_url:
            await self.bot.answer_callback_query(callback.id, text=t("error.expired"))
            return
        if code == "more":
            job.preferred = ""
            job.updated = time.monotonic()
            await self.bot.answer_callback_query(callback.id)
            await self.status(job, menu_text(job.clip), job.format_keyboard())
            return
        choice = next((c for c in job.clip.choices() if c.code == code), None)
        if not choice or self.full():
            await self.bot.answer_callback_query(
                callback.id, text=t("error.overload") if choice else t("error.expired"), show_alert=True
            )
            return
        job.task = asyncio.create_task(self.process(job, choice))
        await self.bot.answer_callback_query(callback.id)

    async def show_menu(self, job: Job) -> None:
        if job.search and not job.url:
            menu = job.search
            if not menu.query.title:
                prompt = t(
                    "search.song_prompt" if menu.query.music else "search.prompt",
                    username=self.inline.username or "botname",
                )
                await self.status(job, prompt, keyboard(job.key))
                return
            if menu.hits is None:
                await self.status(job, t("search.loading"), keyboard(job.key))
                menu.hits = await self.search.lookup(menu.query)
            await self.status(job, *menu.render(job.key))
            return
        if job.collection_url:
            await self.status(job, t("playlist.choose"), keyboard(job.key, select=True))
            return
        if job.url.startswith(PLAYLIST_BASE):
            await self.status(job, t("playlist.reading"), keyboard(job.key))
            async with self.fetches:
                with TemporaryDirectory(prefix="videobot-") as temp:
                    job.playlist = await inspect_playlist(job.url, Path(temp))
            balance = self.store.balance(job.user)
            menu = job.playlist.menu(None if balance.unlimited else balance.remaining, balance.credits)
            await self.status(job, menu, keyboard(job.key, FORMATS))
            return
        if not job.clip:
            await self.status(job, t("status.checking"), keyboard(job.key))
            async with self.fetches:
                with TemporaryDirectory(prefix="videobot-") as temp:
                    job.clip = await inspect_link(job.url, Path(temp))
                    job.inspected = time.monotonic()
        await self.status(job, menu_text(job.clip), job.format_keyboard())

    async def deliver(self, job: Job, choice: Choice) -> Delivery:
        if cached := await self.resend(job, choice):
            return cached
        if self.workspaces.locked():
            job.progress.begin(t("status.queued"))
        async with self.workspaces:
            with TemporaryDirectory(prefix="videobot-") as temp:
                return await self.prepare(job, choice, Path(temp))

    async def run_playlist(self, job: Job, choice: Choice) -> None:
        listing = job.playlist
        assert listing is not None
        listing.choice = choice
        next_request = 0.0
        while not listing.finished:
            url = listing.entries[listing.cursor]
            if url is None:
                listing.skipped.append(listing.cursor + 1)
                listing.cursor += 1
                continue
            balance = self.store.balance(job.user)
            if not balance.allowed:
                return
            delivery = None
            job.progress.heading = listing.heading
            job.progress.begin(t("status.formats"))
            try:
                # Count download, encoding and upload time towards the gap between requests.
                if (delay := next_request - time.monotonic()) > 0:
                    await asyncio.sleep(delay)
                async with self.fetches:
                    with TemporaryDirectory(prefix="videobot-") as temp:
                        next_request = time.monotonic() + formats.YOUTUBE_INTERVAL
                        job.clip = await inspect_link(url, Path(temp))
                selected = choose_format(job.clip, choice)
                job.progress.heading += "\n" + job.clip.title[:85]
                delivery = await self.deliver(job, selected)
            except RateLimited:
                raise
            except (MediaError, TelegramEntityTooLarge) as error:
                listing.skipped.append(listing.cursor + 1)
                listing.last_error = (
                    str(error) if isinstance(error, MediaError) else t("media.too_large")
                )
            else:
                self.store.delivered(job.user, balance)
                listing.sent += 1
            finally:
                # Do not keep old signed URLs or payloads for a large playlist.
                job.clip = None
            listing.cursor += 1
            if delivery:
                await delivery.send_replies(self.bot, job.user)

    async def transfer(self, job: Job, choice: Choice) -> None:
        balance = self.store.balance(job.user)
        if not balance.allowed:
            await self.access.limits(job.user, t("limits.exhausted"))
            return
        cancel = keyboard(job.key)
        progress = job.progress
        listing = job.playlist
        progress.heading = listing.heading if listing else ""
        progress.begin(t("status.start", label=choice.label), bar(0))
        await self.status(job, progress.text(), cancel)

        async def edit(text: str):
            await self.bot.edit_message_text(
                chat_id=job.user, message_id=job.message_id, text=text, reply_markup=cancel
            )

        async with progress.live(edit):
            if listing:
                await self.run_playlist(job, choice)
            else:
                delivery = await self.deliver(job, choice)
                self.store.delivered(job.user, balance)
                await delivery.send_replies(self.bot, job.user)
        remaining = self.store.balance(job.user)
        suffix = "" if remaining.unlimited else t("status.remaining", remaining=remaining.remaining)
        if listing and not listing.finished:
            await self.status(
                job,
                t(
                    "playlist.paused",
                    progress=fraction(listing.cursor, len(listing.entries)),
                    summary=listing.summary(),
                    position=listing.cursor + 1,
                    resume_url=listing.resume_url,
                ),
                keyboard(job.key, resume=True),
            )
            await self.access.limits(job.user)
            return
        if listing:
            if not listing.sent:
                await self.status(job, t("playlist.failed") + listing.summary())
                return
            done = t("playlist.finished") + listing.summary()
        else:
            done = t("status.photos_sent") if choice.kind == "p" else t("status.sent")
        with suppress(TelegramAPIError):
            await self.status(
                job, f"{bar(100)}\n{done}{suffix}", None if listing else job.format_keyboard(again=True)
            )

    async def process(self, job: Job, choice: Choice | None = None) -> None:
        try:
            try:
                if choice is None:
                    await self.show_menu(job)
                else:
                    await self.transfer(job, choice)
                return
            except MediaError as error:
                # Let a new message refresh expired links immediately.
                job.inspected = 0.0
                notice = str(error)
            except TelegramEntityTooLarge:
                notice = t("media.too_large")
            except TelegramRetryAfter as error:
                notice = t("error.wait", retry_after=error.retry_after)
                await asyncio.sleep(min(error.retry_after, 10))
            except TelegramAPIError:
                notice = t("error.send")
            except Exception as error:  # noqa: BLE001 - last boundary of a background task
                # No raw error messages, tokens, signed URLs or private titles in logs.
                log.error("Ошибка обработки (%s)", type(error).__name__)
                notice = t("error.prepare")
            if job.playlist and job.playlist.choice and not job.playlist.finished:
                await self.status(
                    job,
                    f"{notice}\n{job.playlist.summary()}\n{job.playlist.resume_url}",
                    keyboard(job.key, resume=True),
                )
            elif job.clip or (job.search and job.url):
                await self.status(job, notice, job.format_keyboard())
            else:
                if self.jobs.get(job.user) is job:
                    del self.jobs[job.user]
                await self.status(job, notice)
        except TelegramAPIError as error:
            log.warning("Не удалось обновить сообщение (%s)", type(error).__name__)
        finally:
            job.updated = time.monotonic()

    async def resend(self, job: Job, choice: Choice) -> Delivery | None:
        key = (job.user, job.clip.url if job.clip else job.url, choice)
        sent = self.files.get(key)
        if not sent or sent.expires <= time.monotonic():
            return None
        self.files.move_to_end(key)
        prefix = f"{job.playlist.cursor + 1:03d} · " if job.playlist else ""
        caption, replies = sent.caption.render(prefix, choice)
        try:
            if choice.kind == "a":
                message = await self.bot.send_audio(job.user, audio=sent.file_id, caption=caption)
            else:
                message = await self.bot.send_video(
                    job.user, video=sent.file_id, caption=caption, supports_streaming=True
                )
        except TelegramBadRequest as error:
            detail = error.message.lower()
            if not any(
                term in detail
                for term in (
                    "file identifier",
                    "file_id",
                    "file reference",
                    "file_reference",
                    "file not found",
                )
            ):
                raise
            self.files.pop(key, None)
            return None
        return Delivery(message.message_id if replies else None, replies)

    async def prepare(self, job: Job, choice: Choice, folder: Path) -> Delivery:
        clip = job.clip
        assert clip is not None
        progress = job.progress
        if choice.kind == "p":
            progress.begin(t("status.get_photos"), bar(0))
            async with self.fetches:
                paths = await download_photos(clip, choice, folder, report=progress.report)
            progress.begin(t("status.send_photos"), bar(0))
            await self.send_photos(job.user, paths, report=progress.report)
            return Delivery()
        progress.begin(t("status.download", label=choice.label), bar(0))
        async with self.fetches:
            path = await download(clip, choice, folder, report=progress.report)
        if self.encoder.locked():
            progress.begin(t("status.wait"))
        async with self.encoder:
            progress.begin(t("status.convert", label=choice.label), bar(0))
            output = await convert(path, choice, report=progress.report)
        if output.path != path:
            path.unlink(missing_ok=True)
        progress.begin(t("status.upload"), bar(0))
        return await self.upload(
            job.user,
            clip,
            choice,
            output,
            report=progress.report,
            number=job.playlist.cursor + 1 if job.playlist else None,
        )

    async def send_photos(self, user: int, paths: list[Path], *, report: Report | None = None) -> None:
        total = sum(path.stat().st_size for path in paths) if report else 0
        offset = 0
        uploads = []
        for path in paths:
            uploads.append(UploadFile(path, path.name, report, offset=offset, total=total))
            if report:
                offset += path.stat().st_size
        for start in range(0, len(uploads), 10):
            batch = uploads[start : start + 10]
            if all(p.path.suffix in {".jpg", ".png"} for p in batch):
                try:
                    await self.send_batch(user, batch, as_files=False)
                    continue
                except TelegramBadRequest as exc:
                    if not any(
                        reason in exc.message.upper()
                        for reason in (
                            "PHOTO_INVALID_DIMENSIONS",
                            "IMAGE_PROCESS_FAILED",
                            "PHOTO_EXT_INVALID",
                        )
                    ):
                        raise
            # Preserve the original files if Telegram cannot display this batch as photos.
            await self.send_batch(user, batch, as_files=True)

    async def send_batch(self, user: int, uploads: list[UploadFile], *, as_files: bool) -> None:
        if len(uploads) == 1:
            file = uploads[0]
            if as_files:
                await self.bot.send_document(user, document=file, request_timeout=120)
            else:
                await self.bot.send_photo(user, photo=file, request_timeout=120)
        else:
            item = InputMediaDocument if as_files else InputMediaPhoto
            media = [item(media=file) for file in uploads]
            await self.bot.send_media_group(user, media=media, request_timeout=240)

    async def upload(
        self,
        user: int,
        clip: Clip,
        choice: Choice,
        output: Output,
        *,
        report: Report | None = None,
        number: int | None = None,
    ) -> Delivery:
        prefix = f"{number:03d} · " if number else ""
        name = prefix + display_name(clip.title)
        info = FileCaption(
            clip.title,
            output.path.stat().st_size,
            f"{output.width}×{output.height}",
            output.silent,
            tuple(c for c in clip.chapters if c.start < output.duration),
        )
        caption, replies = info.render(prefix, choice)
        if choice.kind == "a":
            sent = await self.bot.send_audio(
                user,
                audio=UploadFile(output.path, f"{name}-{choice.value}.mp3", report),
                duration=output.duration,
                title=clip.title[:64],
                request_timeout=formats.upload_timeout(),
                caption=caption,
            )
            media = sent.audio if sent else None
        else:
            sent = await self.bot.send_video(
                user,
                video=UploadFile(output.path, f"{name}-{info.dimensions}.mp4", report),
                duration=output.duration,
                width=output.width,
                height=output.height,
                supports_streaming=True,
                request_timeout=formats.upload_timeout(),
                caption=caption,
            )
            media = sent.video if sent else None
        if media and media.file_id:
            key = (user, clip.url, choice)
            self.files[key] = SentFile(media.file_id, info, time.monotonic() + MENU_LIFETIME)
            self.files.move_to_end(key)
            if len(self.files) > MAX_FILES:
                self.files.popitem(last=False)
        return Delivery(sent.message_id if replies else None, replies)
