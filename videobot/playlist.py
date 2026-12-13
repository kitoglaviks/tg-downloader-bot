"""List YouTube IDs only. Extract and download one validated video at a time."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .links import PLAYLIST_BASE, playlist_url
from .media import MP3_RATES, VIDEO_SIZES, Choice, Clip, ytdlp
from .process import MediaError, ToolError, run

FIELDS = "%(.{id,ie_key,availability,live_status,playlist_id,playlist_title,playlist_index})j"
UNAVAILABLE = "Не удалось открыть плейлист YouTube. Проверьте ссылку и доступ без входа."
FORMATS = tuple(Choice("v", size) for size in VIDEO_SIZES) + tuple(
    Choice("a", rate) for rate in MP3_RATES
)


@dataclass
class Playlist:
    url: str
    title: str
    entries: tuple[str | None, ...]
    cursor: int = 0
    sent: int = 0
    skipped: list[int] = field(default_factory=list)
    choice: Choice | None = None
    last_error: str = ""

    @property
    def finished(self) -> bool:
        return self.cursor >= len(self.entries)

    @property
    def position(self) -> str:
        return f"{self.cursor + 1} из {len(self.entries)}"

    @property
    def heading(self) -> str:
        percent = self.cursor * 100 // len(self.entries)
        return f"📋 Видео {self.position} · пройдено {percent}% плейлиста"

    @property
    def resume_url(self) -> str:
        return f"{self.url}&index={self.cursor + 1}"

    def menu(self, remaining: int | None, credits: int = 0) -> str:
        note = f"Начну с №{self.cursor + 1}. " if self.cursor else ""
        if remaining is not None:
            note += f"Доступно сегодня — {remaining}. Каждый отправленный файл расходует одну загрузку."
            if credits:
                note += (
                    f"\nИз них куплено — {credits}. После дневного лимита плейлист продолжится "
                    "за счёт купленных скачиваний."
                )
        return (
            f"📋 {self.title}\nВидео в плейлисте — {len(self.entries)}. {note}\n\n"
            "Выберите формат для всего списка. Каждый ролик придёт отдельным файлом по порядку. "
            "Если выбранного качества нет, возьму ближайшее ниже.\n\n"
            "Скачивайте только материалы, на которые у вас есть права."
        )

    def summary(self) -> str:
        text = f"Отправлено — {self.sent}. Пропущено — {len(self.skipped)}."
        if self.skipped:
            numbers = ", ".join(map(str, self.skipped[:12]))
            text += f"\nПропущенные позиции — {numbers}" + ("…" if len(self.skipped) > 12 else ".")
            if self.last_error:
                text += f"\nПоследняя ошибка — {self.last_error}"
        return text


def choose_format(clip: Clip, requested: Choice) -> Choice:
    suitable = [c for c in clip.choices() if c.kind == requested.kind and c.value <= requested.value]
    if not suitable:
        raise MediaError("Нет подходящего формата для этого ролика.")
    return max(suitable, key=lambda c: c.value)


def parse_playlist(url: str, payload: bytes) -> Playlist:
    base, _, start = url.partition("&index=")
    key = base.removeprefix(PLAYLIST_BASE)
    title = ""
    entries = []
    try:
        for line in payload.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("playlist_id") != key:
                raise MediaError(UNAVAILABLE)
            if not title:
                title = " ".join(str(row.get("playlist_title") or "Плейлист YouTube").split())[:120]
            video_id = row.get("id")
            # Never follow a URL from a playlist item. Rebuild only real YouTube watch URLs.
            if (
                row.get("ie_key") == "Youtube"
                and isinstance(video_id, str)
                and re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id)
                and row.get("availability") in {None, "public", "unlisted"}
                and row.get("live_status") not in {"is_live", "is_upcoming", "post_live"}
            ):
                entries.append(f"https://www.youtube.com/watch?v={video_id}")
            else:
                entries.append(None)
    except (ValueError, TypeError):
        raise MediaError(UNAVAILABLE) from None
    if not any(entries):
        raise MediaError("Плейлист пуст или в нём нет доступных видео.")
    cursor = int(start or 1) - 1
    if not 0 <= cursor < len(entries):
        raise MediaError(f"В плейлисте только {len(entries)} позиций. Пришлите ссылку без index.")
    return Playlist(base, title, tuple(entries), cursor)


async def inspect_playlist(url: str, folder: Path) -> Playlist:
    if not url or playlist_url(url) != url:
        raise MediaError("Пришлите ссылку на открытый плейлист YouTube.")
    base = url.partition("&index=")[0]
    try:
        payload = await run(
            ytdlp(playlist=True) + ["--skip-download", "--print", FIELDS, "--", base], folder, 120
        )
    except ToolError as error:
        if "429" in str(error):
            raise MediaError("YouTube временно ограничил запросы. Попробуйте позже.") from None
        raise MediaError(UNAVAILABLE) from None
    return parse_playlist(url, payload)
