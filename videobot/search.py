"""Public YouTube video and song search. Results never supply a download URL."""

import asyncio
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote_plus
from weakref import WeakValueDictionary

import aiohttp

from .i18n import t
from .media import ytdlp
from .process import MediaError, ToolError, run

RESULTS = 10
CACHE_TTL = 300
CACHE_SIZE = 128
VIDEO_ID = r"[A-Za-z0-9_-]{11}"
WATCH = "https://www.youtube.com/watch?v="
# Public client identifiers and search filters used by the pinned yt-dlp release.
_VIDEO = ("www.youtube.com", "WEB", "2.20260708.00.00", "EgIQAfABAQ==")
_SONGS = ("music.youtube.com", "WEB_REMIX", "1.20260707.12.00", "EgWKAQIIAWoKEAoQAxAEEAkQBQ==")
_FIELDS = "%(.{id,ie_key,title,artist,channel,uploader,duration,availability,live_status})j"
_LINK = re.compile(r"(?i)://|(?:^|\s)www\.|[\w-]+\.[a-z]{2,}(?:/|\s|$)|@|\\")
_MODE = re.compile(r"(?i)^(?:/?(music|mp3|музыка|video|mp4|видео)|/search)(?:\s*:\s*|\s+)")


@dataclass(frozen=True)
class Query:
    title: str
    music: bool = False


def query_from_text(text: str, *, music: bool | None = None) -> Query | None:
    title = " ".join(text.split())
    if music is None and (prefix := _MODE.match(title)):
        music = (prefix[1] or "").lower() in {"music", "музыка", "mp3"}
        title = title[prefix.end() :].strip()
    if (
        not 2 <= len(title) <= 120
        or title.startswith("/")
        or _LINK.search(title)
        or not title.isprintable()
        or not any(c.isalnum() for c in title)
        or re.search(r"\d{6,}:[A-Za-z0-9_-]{20,}", title)
    ):
        return None
    return Query(title, bool(music))


@dataclass(frozen=True)
class Hit:
    video_id: str
    title: str
    author: str
    duration: str

    @property
    def url(self) -> str:
        return WATCH + self.video_id

    @property
    def details(self) -> str:
        return " · ".join(filter(None, (self.author, self.duration)))


def _clean(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value[:500].split())
    return "".join(c for c in text if c.isprintable())[:limit].strip()


def _label(obj: dict) -> str:
    return obj.get("simpleText") or "".join(run.get("text", "") for run in obj.get("runs", []))


def _song(row: dict):
    item = row["musicResponsiveListItemRenderer"]
    columns = item["flexColumns"]
    title = _label(columns[0]["musicResponsiveListItemFlexColumnRenderer"]["text"])
    detail = _label(columns[1]["musicResponsiveListItemFlexColumnRenderer"]["text"]).split(" • ")
    return item["playlistItemData"]["videoId"], title, detail[0], detail[-1]


def _video(row: dict):
    item = row["videoRenderer"]
    if item.get("upcomingEventData") or item.get("isPlayable") is False:
        return None
    for overlay in item.get("thumbnailOverlays", []):
        if overlay.get("thumbnailOverlayTimeStatusRenderer", {}).get("style") in ("LIVE", "UPCOMING"):
            return None
    return (
        item["videoId"],
        _label(item["title"]),
        _label(item.get("ownerText", {})),
        _label(item.get("lengthText", {})),
    )


def _flat(row: dict):
    if (
        row.get("ie_key") != "Youtube"
        or row.get("availability") not in (None, "public")
        or row.get("live_status") in ("is_live", "is_upcoming", "post_live")
    ):
        return None
    duration = row.get("duration")
    stamp = ""
    if isinstance(duration, (float, int)) and 0 < duration < 86400:
        minutes, seconds = divmod(round(duration), 60)
        hours, minutes = divmod(minutes, 60)
        stamp = f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"
    return (
        row.get("id"),
        row.get("title"),
        row.get("artist") or row.get("channel") or row.get("uploader"),
        stamp,
    )


def _hits(rows, parse) -> tuple[Hit, ...]:
    found = {}
    for row in rows:
        try:
            values = parse(row)
            if not values:
                continue
            key, title, author, duration = values
            title = _clean(title, 120)
            if not isinstance(key, str) or not re.fullmatch(VIDEO_ID, key) or not title:
                continue
            duration = _clean(duration, 12)
            if not re.fullmatch(r"(?:\d+:)?\d{1,2}:[0-5]\d", duration):
                duration = ""
            found.setdefault(key, Hit(key, title, _clean(author, 65), duration))
            if len(found) == RESULTS:
                break
        except (TypeError, KeyError, AttributeError, IndexError):
            continue
    return tuple(found.values())


def parse_results(data: dict, music: bool) -> tuple[Hit, ...]:
    if music:
        tabs = data["contents"]["tabbedSearchResultsRenderer"]["tabs"]
        content = tabs[0]["tabRenderer"]["content"]
        key, parse = "musicShelfRenderer", _song
    else:
        content = data["contents"]["twoColumnSearchResultsRenderer"]["primaryContents"]
        key, parse = "itemSectionRenderer", _video
    groups = content["sectionListRenderer"]["contents"]
    rows = (row for group in groups for row in group.get(key, {}).get("contents", []))
    return _hits(rows, parse)


async def _fallback(query: Query) -> tuple[Hit, ...]:
    """Retry an unsupported response through the existing extractor, metadata only."""
    target = (
        f"https://music.youtube.com/search?q={quote_plus(query.title)}#songs"
        if query.music
        else f"ytsearch{RESULTS}:{query.title}"
    )
    args = ytdlp(search=True) + [
        "--skip-download",
        "--print",
        _FIELDS,
        "--playlist-end",
        str(RESULTS),
        "--extractor-retries",
        "0",
        "--socket-timeout",
        "4",
        "--",
        target,
    ]
    with TemporaryDirectory(prefix="videobot-") as folder:
        payload = await run(args, Path(folder), 6)
    return _hits((json.loads(line) for line in payload.splitlines() if line), _flat)


class Search:
    """Share a connection pool and short-lived metadata across both Telegram entry points."""

    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        self._slots = asyncio.Semaphore(2)
        self._cache: OrderedDict[Query, tuple[float, tuple[Hit, ...]]] = OrderedDict()
        self._locks: WeakValueDictionary[Query, asyncio.Lock] = WeakValueDictionary()

    async def close(self):
        if self._session:
            await self._session.close()
        self._cache.clear()

    def prune(self):
        now = time.monotonic()
        for key, (expires, _) in list(self._cache.items()):
            if now >= expires:
                del self._cache[key]

    async def _request(self, query: Query) -> tuple[Hit, ...]:
        if not self._session:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=6, connect=5),
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=True,
            )
        host, name, version, params = _SONGS if query.music else _VIDEO
        body = {
            "context": {"client": {"clientName": name, "clientVersion": version, "hl": "en"}},
            "query": query.title,
            "params": params,
        }
        async with self._session.post(
            f"https://{host}/youtubei/v1/search?prettyPrint=false", json=body, allow_redirects=False
        ) as response:
            if response.status == 429:
                raise MediaError(t("playlist.rate_limit"))
            if response.status != 200:
                raise ValueError("Search unavailable")
            raw = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(raw) + len(chunk) > 3_000_000:
                    raise ValueError("Oversized search response")
                raw.extend(chunk)
        return parse_results(json.loads(raw), query.music)

    async def _load(self, query: Query) -> tuple[Hit, ...]:
        try:
            return await self._request(query)
        except (
            aiohttp.ClientError,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            RecursionError,
        ):
            try:
                return await _fallback(query)
            except (ToolError, ValueError, OSError, MediaError, RecursionError):
                raise MediaError(t("search.error")) from None

    def cached(self, query: Query) -> tuple[Hit, ...] | None:
        entry = self._cache.get(query)
        if entry and time.monotonic() < entry[0]:
            self._cache.move_to_end(query)
            return entry[1]
        return None

    async def lookup(self, query: Query) -> tuple[Hit, ...]:
        # Waiters hold a strong reference even when the first requester cancels.
        lock = self._locks.setdefault(query, asyncio.Lock())
        try:
            async with asyncio.timeout(12), lock:
                if (items := self.cached(query)) is not None:
                    return items
                async with self._slots:
                    items = await self._load(query)
                self._cache[query] = (time.monotonic() + (CACHE_TTL if items else 30), items)
                if len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
                return items
        except TimeoutError:
            raise MediaError(t("search.error")) from None
