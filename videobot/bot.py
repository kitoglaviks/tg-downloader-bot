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
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    Message,
)

from . import media as formats
from .access import Access
from .links import video_url
from .media import (
    TOO_LARGE,
    Choice,
    Clip,
    MediaError,
    Output,
    convert,
    download,
    download_photos,
    inspect_link,
)
from .store import Store

log = logging.getLogger(__name__)
MENU_LIFETIME = 600
MAX_MENUS = 64
MAX_JOBS = 10
MAX_FILES = 256
LINK_LIFETIME = 120
HELP = (
    "Пришлите ссылку на открытое видео из YouTube, TikTok или Instagram либо фотопост TikTok.\n\n"
    "🎬 MP4 — выберите разрешение до 1080p.\n"
    "📷 TikTok — фото из поста и звук можно скачать отдельно.\n"
    "🎧 MP3 — только звук, 128, 192 или 320 кбит/с.\n\n"
    "Подойдут и короткие ролики Shorts и Reels. Для карусели Instagram беру первое доступное видео. "
    "Покажу варианты с учётом длительности и размера файла.\n\n"
    "Используйте только свои записи или материалы, на скачивание и обработку которых "
    "у вас есть разрешение, включая звук.\n\n"
    "3 бесплатные отправки в день. Во время акции можно получить ещё 3.\n"
    "/limits — остаток и бонус\n/premium — подписка за Stars\n"
    "/cancel — отменить загрузку\n/id — узнать свой Telegram ID"
)
BAD_LINK = (
    "Пришлите одну ссылку на ролик YouTube, TikTok, Instagram или фотопост TikTok. "
    "Если короткая ссылка не работает, откройте публикацию в браузере и скопируйте её адрес."
)
BUSY = "Уже обрабатываю ваш запрос. Для отмены нажмите /cancel."
EXPIRED = "Меню больше не действует. Пришлите ссылку заново."
OVERLOAD = "Сейчас много запросов. Повторите через минуту."
DENIED = "Доступ к этому боту ограничен. Ваш ID можно узнать командой /id."


def duration_text(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def menu_text(clip: Clip) -> str:
    duration = f" · {duration_text(clip.duration)}" if clip.duration else ""
    if clip.post:
        sound = (
            f"Звук скачивается отдельно в MP3{duration}." if clip.audio_choices() else "Звук недоступен."
        )
        return (
            f"{clip.title}\n\n📷 Фото в публикации — {len(clip.post.images)}. {sound}\n\n"
            "Выберите, что скачать. Скачивайте только материалы, на которые у вас есть права."
        )
    video = any(c.kind == "v" for c in clip.choices())
    note = ""
    if not clip.has_audio:
        note = "В ролике нет звука.\n"
    elif not video:
        note = "Поместится только звук.\n"
    elif not clip.sides:
        note = "Разрешение может быть ниже выбранного, если оригинал меньше.\n"
    return (
        f"{clip.title}{duration}\n\n{note}Выберите формат. Лимит бота — {formats.UPLOAD_LIMIT // 1_000_000} МБ.\n\n"
        "Выбор подтверждает, что вы вправе скачать, преобразовать и получить "
        "этот материал, включая звук."
    )


def keyboard(key: str, choices: list[Choice] | None = None, again: bool = False) -> InlineKeyboardMarkup:
    def button(text: str, code: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=f"{key}:{code}")

    if again:
        return InlineKeyboardMarkup(inline_keyboard=[[button("Другой формат", "more")]])
    video = [button(c.label, c.code) for c in choices or [] if c.kind == "v"]
    rows = [video[i : i + 2] for i in range(0, len(video), 2)]
    rows.extend([button(c.label, c.code)] for c in choices or [] if c.kind == "p")
    rows.extend([button("🎧 " + c.label, c.code)] for c in choices or [] if c.kind == "a")
    rows.append([button("Отмена", "cancel")])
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

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()


@dataclass(frozen=True)
class SentFile:
    file_id: str
    caption: str
    expires: float


class VideoBot:
    def __init__(
        self,
        bot: Bot,
        allowed: set[int],
        workers: int = 2,
        *,
        store: Store | None = None,
        admins: set[int] | None = None,
    ):
        self.bot = bot
        self.store = store or Store()
        self.access = Access(bot, self.store, admins or set(), allowed)
        self.heartbeat = os.getenv("HEARTBEAT_PATH")
        self.jobs: dict[int, Job] = {}
        # A long encode or Telegram upload must not block metadata requests.
        self.fetches = asyncio.Semaphore(workers)
        self.workspaces = asyncio.Semaphore(1 if formats.UPLOAD_LIMIT > 380_000_000 else workers)
        self.encoder = asyncio.Semaphore(1)
        self.files: OrderedDict[tuple[int, str, Choice], SentFile] = OrderedDict()

    @property
    def allowed(self) -> set[int]:
        return self.access.allowed

    @allowed.setter
    def allowed(self, ids: set[int]):
        self.access.allowed = ids

    def dispatcher(self) -> Dispatcher:
        dp = Dispatcher()
        dp.message.register(self.message)
        dp.callback_query.register(self.callback)
        dp.pre_checkout_query.register(self.access.checkout)
        return dp

    def prune(self) -> None:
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
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
        self.files.clear()
        self.store.close()

    def full(self) -> bool:
        return sum(j.busy for j in self.jobs.values()) >= MAX_JOBS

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
        await self.status(job, "Отменено. Можете прислать другую ссылку.")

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
        if command == "/id":
            await self.bot.send_message(user, f"Ваш Telegram ID — {user}")
            return
        if command in {"/paysupport", "/support", "/privacy", "/terms"} or (
            command == "/premium" and self.store.active(user)
        ):
            await self.access.message(user, text, command)
            return
        if not self.access.permitted(user):
            await self.bot.send_message(user, DENIED)
            return
        if await self.access.message(user, text, command):
            return
        self.prune()
        job = self.jobs.get(user)
        if command in {"/start", "/help"}:
            await self.bot.send_message(user, HELP)
        elif command == "/cancel":
            if job:
                await self.cancel(job)
            else:
                await self.bot.send_message(user, "Сейчас нет активной загрузки.")
        elif job and job.busy:
            await self.bot.send_message(user, BUSY)
        elif not (url := video_url(text)):
            await self.bot.send_message(user, BAD_LINK)
        elif not self.store.balance(user).allowed:
            await self.access.limits(user, "Лимит на сегодня исчерпан. ")
        elif self.full():
            await self.bot.send_message(user, OVERLOAD)
        else:
            if not job and len(self.jobs) >= MAX_MENUS:
                idle = min((j for j in self.jobs.values() if not j.busy), key=lambda j: j.updated)
                del self.jobs[idle.user]
            previous = job
            job = self.jobs[user] = Job(user, url)
            if (
                previous
                and previous.url == url
                and time.monotonic() - previous.inspected < LINK_LIFETIME
            ):
                job.clip, job.inspected = previous.clip, previous.inspected
            job.task = asyncio.create_task(self.process(job))

    async def callback(self, callback: CallbackQuery) -> None:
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
            await self.bot.answer_callback_query(callback.id, text=EXPIRED, show_alert=True)
            return
        if code == "cancel":
            await self.cancel(job)
            await self.bot.answer_callback_query(callback.id)
            return
        if job.busy or not job.clip:
            await self.bot.answer_callback_query(callback.id, text=BUSY)
            return
        if code == "more":
            job.updated = time.monotonic()
            await self.bot.answer_callback_query(callback.id)
            await self.status(job, menu_text(job.clip), keyboard(key, job.clip.choices()))
            return
        choice = next((c for c in job.clip.choices() if c.code == code), None)
        if not choice or self.full():
            await self.bot.answer_callback_query(
                callback.id, text=OVERLOAD if choice else EXPIRED, show_alert=True
            )
            return
        job.task = asyncio.create_task(self.process(job, choice))
        await self.bot.answer_callback_query(callback.id)

    async def process(self, job: Job, choice: Choice | None = None) -> None:
        try:
            try:
                if choice is None:
                    if not job.clip:
                        await self.status(job, "Проверяю ссылку и доступные форматы…", keyboard(job.key))
                        async with self.fetches:
                            with TemporaryDirectory(prefix="videobot-") as temp:
                                job.clip = await inspect_link(job.url, Path(temp))
                                job.inspected = time.monotonic()
                    await self.status(job, menu_text(job.clip), keyboard(job.key, job.clip.choices()))
                else:
                    balance = self.store.balance(job.user)
                    if not balance.allowed:
                        await self.access.limits(job.user, "Лимит на сегодня исчерпан. ")
                        return
                    if not await self.resend(job, choice):
                        if self.workspaces.locked():
                            await self.status(
                                job, "Запрос в очереди. Жду свободного места…", keyboard(job.key)
                            )
                        async with self.workspaces:
                            with TemporaryDirectory(prefix="videobot-") as temp:
                                await self.prepare(job, choice, Path(temp))
                    self.store.delivered(job.user, balance)
                    remaining = self.store.balance(job.user)
                    suffix = (
                        ""
                        if remaining.premium
                        else f" Осталось сегодня — {remaining.remaining}. /limits"
                    )
                    done = "Фото отправлены." if choice.kind == "p" else "Готово. Файл отправлен."
                    with suppress(TelegramAPIError):
                        await self.status(job, done + suffix, keyboard(job.key, again=True))
                return
            except MediaError as error:
                # Let a new message refresh expired links immediately.
                job.inspected = 0.0
                notice = str(error)
            except TelegramEntityTooLarge:
                notice = TOO_LARGE
            except TelegramRetryAfter as error:
                notice = f"Telegram просит подождать {error.retry_after} с. Попробуйте ещё раз."
                await asyncio.sleep(min(error.retry_after, 10))
            except TelegramAPIError:
                notice = "Сбой отправки в Telegram. Попробуйте ещё раз."
            except Exception as error:  # noqa: BLE001 - last boundary of a background task
                # No raw error messages, tokens, signed URLs or private titles in logs.
                log.error("Ошибка обработки (%s)", type(error).__name__)
                notice = "Не удалось подготовить файл. Попробуйте другой ролик или повторите позже."
            if job.clip:
                await self.status(job, notice, keyboard(job.key, job.clip.choices()))
            else:
                if self.jobs.get(job.user) is job:
                    del self.jobs[job.user]
                await self.status(job, notice)
        except TelegramAPIError as error:
            log.warning("Не удалось обновить сообщение (%s)", type(error).__name__)
        finally:
            job.updated = time.monotonic()

    async def resend(self, job: Job, choice: Choice) -> bool:
        key = (job.user, job.clip.url if job.clip else job.url, choice)
        sent = self.files.get(key)
        if not sent or sent.expires <= time.monotonic():
            return False
        self.files.move_to_end(key)
        try:
            if choice.kind == "a":
                await self.bot.send_audio(job.user, audio=sent.file_id, caption=sent.caption)
            else:
                await self.bot.send_video(
                    job.user, video=sent.file_id, caption=sent.caption, supports_streaming=True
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
            return False
        return True

    async def prepare(self, job: Job, choice: Choice, folder: Path) -> None:
        clip = job.clip
        assert clip is not None
        cancel = keyboard(job.key)
        if choice.kind == "p":
            await self.status(job, "Скачиваю фото из TikTok…", cancel)
            async with self.fetches:
                paths = await download_photos(clip, choice, folder)
            await self.status(job, "Отправляю фото в Telegram…", cancel)
            await self.send_photos(job.user, paths)
            return
        await self.status(job, f"Скачиваю исходный файл…\n{choice.label}", cancel)
        async with self.fetches:
            path = await download(clip, choice, folder)
        await self.status(job, f"Готовлю {choice.label}…", cancel)
        async with self.encoder:
            output = await convert(path, choice)
        if output.path != path:
            path.unlink(missing_ok=True)
        await self.status(job, "Отправляю файл в Telegram…", cancel)
        await self.upload(job.user, clip, choice, output)

    async def send_photos(self, user: int, paths: list[Path]) -> None:
        for start in range(0, len(paths), 10):
            batch = paths[start : start + 10]
            if all(p.suffix in {".jpg", ".png"} for p in batch):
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

    async def send_batch(self, user: int, paths: list[Path], *, as_files: bool) -> None:
        if len(paths) == 1:
            file = FSInputFile(paths[0])
            if as_files:
                await self.bot.send_document(user, document=file, request_timeout=120)
            else:
                await self.bot.send_photo(user, photo=file, request_timeout=120)
        else:
            item = InputMediaDocument if as_files else InputMediaPhoto
            media = [item(media=FSInputFile(p)) for p in paths]
            await self.bot.send_media_group(user, media=media, request_timeout=240)

    async def upload(self, user: int, clip: Clip, choice: Choice, output: Output) -> None:
        name = display_name(clip.title)
        size = f"{output.path.stat().st_size / 1_000_000:.2f} МБ".replace(".", ",")
        if choice.kind == "a":
            caption = f"{clip.title}\n{choice.label} · {size}"
            sent = await self.bot.send_audio(
                user,
                audio=FSInputFile(output.path, filename=f"{name}-{choice.value}.mp3"),
                duration=output.duration,
                title=clip.title[:64],
                request_timeout=formats.upload_timeout(),
                caption=caption,
            )
            media = sent.audio if sent else None
        else:
            dim = f"{output.width}×{output.height}"
            sound = " · без звука" if output.silent else ""
            caption = f"{clip.title}\nMP4 · {dim} · {size}{sound}"
            sent = await self.bot.send_video(
                user,
                video=FSInputFile(output.path, filename=f"{name}-{dim}.mp4"),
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
            self.files[key] = SentFile(media.file_id, caption, time.monotonic() + MENU_LIFETIME)
            self.files.move_to_end(key)
            if len(self.files) > MAX_FILES:
                self.files.popitem(last=False)
