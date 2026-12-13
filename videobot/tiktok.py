"""Resolve share links and read public TikTok photo posts without a login."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from yarl import URL

from .links import TIKTOK_SHORT, tiktok_url
from .process import MediaError
from .progress import Report, byte_count, fraction

log = logging.getLogger(__name__)
SHORT_ERROR = (
    "Не удалось раскрыть короткую ссылку TikTok. Откройте публикацию в браузере "
    "и пришлите полный адрес с /video/ или /photo/."
)
PRIVATE = "Бот может получать только открытые публикации TikTok, доступные без входа."
UNAVAILABLE = "TikTok не отдал данные фотопоста. Проверьте доступность публикации или повторите позже."
EXPIRED = "Не удалось получить файл с TikTok. Пришлите ссылку заново, чтобы обновить адреса файлов."
CDN = re.compile(r"(?:[a-z0-9-]+\.)+(?:tiktokcdn(?:-eu|-us|-in)?|tiktokv|tiktok)\.com")
STATE = re.compile(
    rb"""<script\b[^>]*\bid=["']__UNIVERSAL_DATA_FOR_REHYDRATION__["'][^>]*>(.*?)</script>""",
    re.DOTALL,
)
MAX_PHOTOS = 40


class AssetUnavailable(MediaError):
    """The next URL for this photo may still work."""


@dataclass(frozen=True)
class PhotoPost:
    page: str
    title: str
    images: tuple[tuple[str, ...], ...] = field(repr=False)
    sound: str | None = field(repr=False)
    duration: float


def _client() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=25, connect=8, sock_read=15),
        trust_env=True,
        cookie_jar=aiohttp.DummyCookieJar(),
    )


async def _get(
    client: aiohttp.ClientSession,
    url: str,
    limit: int,
    *,
    referer: str = "",
    head: bool = False,
    report: Report | None = None,
) -> bytes | str:
    """Return bounded bytes or a Location. Every caller validates the next hop."""
    headers = {"Referer": referer} if referer else {}
    failure = AssetUnavailable(EXPIRED) if referer else MediaError(UNAVAILABLE if limit else SHORT_ERROR)
    request = client.head if head else client.get
    try:
        async with request(URL(url, encoded=True), allow_redirects=False, headers=headers) as res:
            if res.status in {301, 302, 303, 307, 308}:
                return res.headers.get("Location", "")
            if res.status != 200:
                log.warning("TikTok %s HTTP %d", "cdn" if referer else "link", res.status)
                if res.status == 429:
                    raise MediaError("TikTok временно ограничил запросы. Попробуйте позже.")
                if res.status in {401, 403} and not referer:
                    raise MediaError(
                        "TikTok ограничил доступ к публикации с сервера бота. Попробуйте позже."
                    )
                raise failure
            if not limit:
                return b""
            data = bytearray()
            async for chunk in res.content.iter_chunked(64 * 1024):
                if len(data) + len(chunk) > limit:
                    raise MediaError("Слишком большой файл TikTok для обработки.")
                data.extend(chunk)
                if report:
                    report(byte_count(len(data), res.content_length or 0))
            return bytes(data)
    except (aiohttp.ClientError, TimeoutError, ValueError) as error:
        log.warning("TikTok %s (%s)", "cdn" if referer else "link", type(error).__name__)
        raise failure from None


def short_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.netloc in TIKTOK_SHORT or (
        parts.netloc == "www.tiktok.com" and parts.path.startswith("/t/")
    )


async def resolve(url: str) -> str:
    seen = set()
    try:
        async with asyncio.timeout(16), _client() as client:
            while short_url(url) and url not in seen and len(seen) < 4:
                seen.add(url)
                location = await _get(client, url, 0)
                if isinstance(location, bytes):
                    location = await _get(client, url, 0, head=True)
                if not isinstance(location, str) or not location or "\\" in location:
                    break
                parts = urlsplit(urljoin(url, location))
                if parts.scheme != "https":
                    break
                target = tiktok_url(parts.netloc.lower(), parts.path)
                if not target:
                    break
                if not short_url(target):
                    return target
                url = target
    except (ValueError, TimeoutError):
        pass
    raise MediaError(SHORT_ERROR)


def _asset_url(url: object) -> bool:
    if not isinstance(url, str) or len(url) > 8192 or not url.isascii() or "\\" in url:
        return False
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(CDN.fullmatch(parts.netloc.lower()))
    except ValueError:
        return False


def parse_post(body: bytes, page: str) -> PhotoPost | None:
    match = STATE.search(body)
    if not match:
        return None
    try:
        scope = json.loads(match[1])["__DEFAULT_SCOPE__"]
        detail = scope.get("webapp.video-detail") or scope.get("webapp.photo-detail")
        if not detail:
            return None
        if detail.get("statusCode") in (10216, 10222):
            raise MediaError(PRIVATE)
        if detail.get("statusCode") != 0:
            raise MediaError(UNAVAILABLE)
        item = detail["itemInfo"]["itemStruct"]
        if str(item["id"]) != page.rsplit("/", 1)[-1]:
            raise MediaError(UNAVAILABLE)
        if any(item.get(k) for k in ("privateItem", "secret", "forFriend", "isProhibited", "takeDown")):
            raise MediaError(PRIVATE)
        post = item.get("imagePost") or {}
        photos = post.get("images")
        if not isinstance(photos, list) or not photos:
            return None
        if len(photos) > MAX_PHOTOS:
            raise MediaError(f"В одном фотопосте поддерживается до {MAX_PHOTOS} фотографий.")
        images = []
        for photo in photos:
            urls = photo["imageURL"]["urlList"]
            safe = tuple(dict.fromkeys(u for u in urls if _asset_url(u)))[:3]
            if not safe:
                raise MediaError(UNAVAILABLE)
            images.append(safe)
        music = item.get("music") or {}
        sound = music.get("playUrl")
        if music.get("private") or not _asset_url(sound):
            sound = None
        seconds = music.get("duration")
        duration = seconds if sound and isinstance(seconds, (float, int)) and 0 < seconds <= 86400 else 0
        title = " ".join(str(post.get("title") or item.get("desc") or "").split())[:160]
        return PhotoPost(page, title or "Фотографии из TikTok", tuple(images), sound, duration)
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise MediaError(UNAVAILABLE) from None


async def read_post(url: str) -> PhotoPost:
    # TikTok also serves photo metadata on the public /video/ page for the same ID.
    async with _client() as client:
        for page in (url.replace("/photo/", "/video/"), url.replace("/video/", "/photo/")):
            body = await _get(client, page, 4_000_000)
            if isinstance(body, str):
                if "/login" in body:
                    raise MediaError(PRIVATE)
                continue
            if result := parse_post(body, page):
                return result
    raise MediaError(UNAVAILABLE)


async def _asset(client, url: str, post: PhotoPost, limit: int, report: Report | None = None) -> bytes:
    for _ in range(3):
        if not _asset_url(url):
            break
        data = await _get(client, url, limit, referer=post.page, report=report)
        if isinstance(data, bytes):
            return data
        try:
            url = urljoin(url, data)
        except ValueError:
            break
    raise AssetUnavailable(EXPIRED)


def _image_extension(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[4:12] in (b"ftypavif", b"ftypheic"):
        return data[8:12].decode("ascii")
    return None


async def download_photos(post: PhotoPost, folder: Path, *, report: Report | None = None) -> list[Path]:
    completed = 0

    async def photo(index: int) -> Path:
        nonlocal completed
        for url in post.images[index]:
            try:
                data = await _asset(client, url, post, 10_000_000)
            except AssetUnavailable:
                continue
            if extension := _image_extension(data):
                path = folder / f"photo-{index + 1:02d}.{extension}"
                path.write_bytes(data)
                completed += 1
                if report:
                    report(fraction(completed, len(post.images), complete=completed == len(post.images)))
                return path
        raise MediaError(EXPIRED)

    paths = []
    try:
        async with asyncio.timeout(150), _client() as client:
            # At most three responses in flight. Preserve the order, even for slow mirrors.
            for start in range(0, len(post.images), 3):
                batch = range(start, min(start + 3, len(post.images)))
                results = await asyncio.gather(*(photo(i) for i in batch), return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                    paths.append(result)
    except TimeoutError:
        raise MediaError("TikTok слишком долго отдаёт фотографии. Попробуйте позже.") from None
    return paths


async def download_sound(post: PhotoPost, folder: Path, *, report: Report | None = None) -> Path:
    if not post.sound:
        raise MediaError("В этой публикации нет доступного звука.")
    async with _client() as client:
        data = await _asset(client, post.sound, post, 50_000_000, report)
    if data[4:8] == b"ftyp":
        extension = "m4a"
    elif data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224):
        extension = "mp3"
    else:
        raise MediaError(EXPIRED)
    path = folder / f"sound.{extension}"
    path.write_bytes(data)
    return path
