"""Read chapter metadata without another request and fit plain timestamps into Telegram messages."""

import math
import re
from typing import NamedTuple

from .i18n import t

# Keep untrusted metadata bounded in both the menu and file caches.
MAX_CHAPTERS = 100
MAX_TITLE = 80
CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096
_TIME = r"(?:[0-9]{1,3}:[0-5][0-9]|[0-9]{1,3}):[0-5][0-9]"
_SEPARATOR = r"(?:\s*[-–—|]\s*|:\s+|\s+)"
_LEADING = re.compile(rf"[\[(]?({_TIME})[\])]?{_SEPARATOR}(.+)")
_TRAILING = re.compile(rf"(.+?){_SEPARATOR}[\[(]?({_TIME})[\])]?")
_BULLET = re.compile(r"^(?:[-–—•*▶]\s*|[0-9]{1,3}[.)]\s+)")


class Chapter(NamedTuple):
    start: int
    title: str


def _description_entries(text: str):
    for line in text[:32_768].splitlines():
        line = _BULLET.sub("", " ".join(line[:512].split()))
        if match := _LEADING.fullmatch(line):
            stamp, title = match.groups()
        elif match := _TRAILING.fullmatch(line):
            title, stamp = match.groups()
        else:
            continue
        seconds = 0
        for part in stamp.split(":"):
            seconds = seconds * 60 + int(part)
        yield seconds, title


def _normalize(entries, duration: float) -> tuple[Chapter, ...]:
    found = {}
    for value, title in entries:
        if isinstance(value, bool) or not isinstance(title, str):
            continue
        try:
            start = float(value)
        except (ValueError, TypeError, OverflowError):
            continue
        if not math.isfinite(start) or start < 0 or start >= (duration or 86400):
            continue
        # Drop control characters, keep source-language names and never interpret them as markup.
        cleaned = " ".join(title[:512].split())
        cleaned = "".join(c for c in cleaned if c.isprintable() or c == "\u200d").strip()
        # yt-dlp can synthesize an untitled chapter at zero before the first timestamp.
        if not cleaned or re.fullmatch(r"<Untitled Chapter [0-9]+>", cleaned):
            continue
        if len(cleaned) > MAX_TITLE:
            cleaned = cleaned[: MAX_TITLE - 1].rstrip() + "…"
        found.setdefault(int(start), cleaned)
        if len(found) == MAX_CHAPTERS:
            break
    return tuple(Chapter(start, found[start]) for start in sorted(found))


def extract_chapters(data: dict, duration: float) -> tuple[Chapter, ...]:
    raw = data.get("chapters")
    if isinstance(raw, list):
        entries = (
            (item.get("start_time"), item.get("title")) for item in raw[:1000] if isinstance(item, dict)
        )
        if chapters := _normalize(entries, duration):
            return chapters
    description = data.get("description")
    if isinstance(description, str):
        chapters = _normalize(_description_entries(description), duration)
        # One isolated time in prose could just be a clock time.
        if len(chapters) >= 2:
            return chapters
    return ()


def _line(chapter: Chapter) -> str:
    minutes, seconds = divmod(chapter.start, 60)
    hours, minutes = divmod(minutes, 60)
    stamp = f"{minutes:02d}:{seconds:02d}"
    if hours:
        stamp = f"{hours}:{stamp}"
    return f"{stamp} — {chapter.title}"


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def with_chapters(base: str, chapters: tuple[Chapter, ...]) -> tuple[str, tuple[str, ...]]:
    """Pack whole lines. The base already includes the optional playlist position."""
    if not chapters:
        return base, ()
    heading = "📑 " + t("caption.chapters")
    current = base + "\n\n" + heading
    used = _units(current)
    limit = CAPTION_LIMIT
    parts = []
    for chapter in chapters:
        line = "\n" + _line(chapter)
        units = _units(line)
        if used + units > limit:
            parts.append(current)
            current = heading
            used = _units(current)
            limit = MESSAGE_LIMIT
        current += line
        used += units
    parts.append(current)
    return parts[0], tuple(parts[1:])
