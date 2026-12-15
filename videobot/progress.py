"""Non-blocking measurements shared by the media pipeline and the Telegram UI."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import FSInputFile

from .i18n import megabytes, t

Report = Callable[[str], None]
DOWNLOAD_TEMPLATE = (
    "download:dl|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    "%(progress.total_bytes_estimate)s|%(progress.fragment_index)s|"
    "%(progress.fragment_count)s|%(info.vcodec)s|%(info.acodec)s|%(progress.status)s"
)


def bar(percent: int) -> str:
    percent = min(100, max(0, percent))
    cells = percent // 10
    return "▓" * cells + "░" * (10 - cells) + f"  {percent}%"


def fraction(done: int, total: int, *, complete: bool = False) -> str:
    return bar(100 if complete else min(99, 100 * done // max(1, total)))


def byte_count(done: int, total: int = 0, *, estimate: bool = False, complete: bool = False) -> str:
    size = megabytes(done, 1)
    if total <= 0 and not complete:
        return size
    return (
        ("≈ " if estimate and not complete else "")
        + fraction(done, total, complete=complete)
        + " · "
        + size
    )


def _integer(raw: bytes) -> int:
    return int(raw) if raw.isdigit() and len(raw) < 20 else 0


def download_line(line: bytes, report: Report) -> None:
    parts = line.strip().split(b"|")
    if len(parts) != 9 or parts[0] != b"dl":
        return
    done, total, estimate, number, count = map(_integer, parts[1:6])
    finished = parts[8] == b"finished"
    track = (
        t("progress.audio")
        if parts[6] == b"none"
        else t("progress.video")
        if parts[7] == b"none"
        else ""
    )
    if not (total or estimate) and count and not finished:
        report(track + fraction(number, count) + t("progress.fragments", number=number, count=count))
    else:
        report(track + byte_count(done, total or estimate, estimate=not total, complete=finished))


def encode_line(line: bytes, seconds: float, report: Report) -> None:
    if line.startswith(b"out_time_us=") and seconds > 0:
        report(fraction(_integer(line.strip().partition(b"=")[2]), int(seconds * 1_000_000)))


class UploadFile(FSInputFile):
    """Count bytes accepted by the HTTP writer. Only a Bot API response confirms delivery."""

    def __init__(self, path: Path, filename: str, report: Report | None, *, offset=0, total=0):
        super().__init__(path, filename=filename)
        self.report = report
        self.offset = offset
        self.total = total

    async def read(self, bot):
        done = self.offset
        total = self.total or Path(self.path).stat().st_size
        async for chunk in super().read(bot):
            yield chunk
            done += len(chunk)
            if self.report:
                self.report(byte_count(done, total))


class Progress:
    """Coalesce rapid updates. Each job has only one writer for the duration of a download."""

    def __init__(self):
        self.heading = ""
        self.stage = ""
        self.detail = ""

    def begin(self, stage: str, detail: str = ""):
        self.stage, self.detail = stage, detail

    def report(self, detail: str):
        self.detail = detail

    def text(self) -> str:
        return "\n".join(filter(None, (self.heading, self.stage, self.detail)))

    @asynccontextmanager
    async def live(self, edit: Callable[[str], Awaitable[None]], interval: float = 2):
        initial = self.text()

        async def watch():
            last = initial
            while True:
                await asyncio.sleep(interval)
                text = self.text()
                if not text or last == text:
                    continue
                try:
                    await edit(text)
                    last = text
                except TelegramRetryAfter as error:
                    await asyncio.sleep(error.retry_after)
                except TelegramAPIError:
                    # An optional progress edit must never abort a transfer.
                    last = text

        task = asyncio.create_task(watch())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
