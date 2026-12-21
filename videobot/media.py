"""Read public metadata, fetch one media item, and prepare Telegram-compatible files."""

import asyncio
import json
import math
import os
import re
import shutil
import struct
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from . import process
from .chapters import Chapter, extract_chapters
from .i18n import t
from .links import video_url
from .process import MediaError, ToolError, run
from .progress import DOWNLOAD_TEMPLATE, Report, download_line, encode_line
from .tiktok import PhotoPost, download_sound, read_post, resolve, short_url
from .tiktok import download_photos as fetch_images

UPLOAD_LIMIT = 49_000_000
SOURCE_LIMIT = 380_000_000
YOUTUBE_WATCH = "https://www.youtube.com/watch?v="
YOUTUBE_INTERVAL = 5


def configure_limits(megabytes: int):
    global UPLOAD_LIMIT, SOURCE_LIMIT
    UPLOAD_LIMIT = megabytes * 1_000_000
    SOURCE_LIMIT = max(380_000_000, UPLOAD_LIMIT * 5 // 4)
    process.TEMP_LIMIT = max(850_000_000, SOURCE_LIMIT * 3)


def upload_timeout() -> int:
    return max(240, UPLOAD_LIMIT // 500_000)


VIDEO_SIZES = (1080, 720, 480, 360)
MP3_RATES = (128, 192, 320)


@dataclass(frozen=True)
class Choice:
    kind: str
    value: int

    @property
    def code(self) -> str:
        return self.kind + str(self.value)

    @property
    def label(self) -> str:
        if self.kind == "p":
            return t("choice.photos", value=self.value)
        if self.kind == "a":
            return t("choice.audio", value=self.value)
        return f"MP4 · {self.value}p"


@dataclass(frozen=True)
class Clip:
    url: str
    title: str
    duration: float
    sides: tuple[int, ...]
    has_audio: bool
    cached: bytes | None = None
    post: PhotoPost | None = None
    chapters: tuple[Chapter, ...] = ()
    audio_only: bool = False
    youtube_session: bool = False

    def choices(self) -> list[Choice]:
        if self.post:
            return [Choice("p", len(self.post.images)), *self.audio_choices()]
        if self.audio_only:
            return self.audio_choices()
        # Also offer a native, non-standard size such as 540p.
        top = min(1080, max(self.sides, default=1080))
        sizes = sorted({top, *(size for size in VIDEO_SIZES if size < top)}, reverse=True)
        result = []
        for size in sizes:
            if self.duration:
                video_rate, _ = bitrate_budget(self.duration, self.has_audio)
                if video_rate < min_rate(size):
                    continue
            result.append(Choice("v", size))
        return result + self.audio_choices()

    def audio_choices(self) -> list[Choice]:
        return [
            Choice("a", rate) for rate in MP3_RATES if self.has_audio and fits_audio(rate, self.duration)
        ]

    def source_size(self, target: int) -> int:
        # Prefer a matching stream, then the smallest one large enough to downscale.
        return min((side for side in self.sides if side >= target), default=target)


@dataclass(frozen=True)
class Output:
    path: Path
    duration: int
    width: int = 0
    height: int = 0
    silent: bool = False


def fits_audio(rate: int, duration: float) -> bool:
    return duration * rate * 1000 / 8 + 64_000 < UPLOAD_LIMIT


def bitrate_budget(duration: float, audio: bool) -> tuple[int, int]:
    # Leave space for the container, rate control and headers.
    total = int(UPLOAD_LIMIT * 8 * 0.92 / 1000 / max(duration, 1))
    audio_rate = (128 if total > 600 else 96 if total > 360 else 64) if audio else 0
    return total - audio_rate, audio_rate


def min_rate(size: int) -> int:
    return 550 if size > 720 else 300 if size > 480 else 170 if size > 360 else 100


def number(value) -> float:
    try:
        value = float(value)
        return value if math.isfinite(value) and value > 0 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


class RateLimited(MediaError):
    """Further playlist requests should wait, keeping the current position."""


class YouTubeCheck(RateLimited):
    """YouTube challenged the server, independently of the video's visibility."""


class TooLarge(MediaError):
    """Encoded media exceeds the configured Telegram limit."""


class NoVideo(MediaError):
    """The extractor returned an audio-only publication."""


def _without_credentials(obj: dict) -> dict:
    # yt-dlp may include per-format cookies in --dump-json.
    return {k: v for k, v in obj.items() if k.lower() not in {"cookie", "cookies", "authorization"}}


def describe(url: str, payload: bytes, *, youtube_session: bool = False) -> Clip:
    try:
        data = json.loads(payload, object_hook=_without_credentials if youtube_session else None)
    except (ValueError, UnicodeError):
        raise MediaError(t("media.unavailable")) from None
    if not isinstance(data, dict) or data.get("_type", "video") != "video":
        raise MediaError(t("media.single"))
    if data.get("is_live") or data.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
        raise MediaError(t("media.live"))
    if data.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
        raise MediaError(t("media.unavailable"))
    if youtube_session:
        # A server session must never grant a Telegram user access to restricted content.
        if (
            data.get("availability") != "public"
            or number(data.get("age_limit")) >= 18
            or data.get("id") != url.removeprefix(YOUTUBE_WATCH)
        ):
            raise MediaError(t("media.unavailable"))
        payload = json.dumps(data, ensure_ascii=False).encode()
    formats = [f for f in data.get("formats") or [data] if not f.get("has_drm")]
    video = [f for f in formats if f.get("vcodec") != "none" and f.get("ext") != "mhtml"]
    # YouTube Music may expose a playable track without a video stream.
    # Keep TikTok's audio-only response on its existing photo-post path.
    audio_only = (
        not video
        and url.startswith(YOUTUBE_WATCH)
        and any(
            f.get("vcodec") == "none" and f.get("acodec") not in (None, "", "none")
            for f in formats
            if f.get("ext") != "mhtml"
        )
    )
    if not video and not audio_only:
        error = NoVideo if formats and all(f.get("vcodec") == "none" for f in formats) else MediaError
        raise error(t("media.no_video"))
    audio = any(f.get("acodec") != "none" and f.get("ext") != "mhtml" for f in formats)
    sides = set()
    for item in video:
        dimensions = [int(number(item.get(k))) for k in ("height", "width")]
        if any(dimensions):
            sides.add(min(x for x in dimensions if x))
    title = " ".join(str(data.get("title") or t("media.default_title")).split())[:160]
    # Keep a bounded, short-lived copy so the download normally needs no second extraction.
    cached = payload if len(payload) <= 1_500_000 else None
    duration = number(data.get("duration"))
    clip = Clip(
        url,
        title,
        duration,
        tuple(sorted(sides)),
        audio,
        cached=cached,
        chapters=extract_chapters(data, duration),
        audio_only=audio_only,
        youtube_session=youtube_session,
    )
    if not clip.choices():
        raise MediaError(t("media.too_long"))
    return clip


def ytdlp(*, playlist: bool = False, search: bool = False) -> list[str]:
    extractors = "youtube,tiktok,vm.tiktok,instagram"
    if search:
        extractors = "youtube:search,youtube:music:search_url,youtube"
    elif playlist:
        extractors = "youtube:tab,youtube:playlist,youtube"
    args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-plugin-dirs",
        "--use-extractors",
        extractors,
        "--no-remote-components",
        "--no-cache-dir",
        "--no-progress",
        "--no-warnings",
        "--socket-timeout",
        "15",
        "--retries",
        "2",
        "--extractor-retries",
        "1",
        "--fragment-retries",
        "2",
        "--abort-on-unavailable-fragments",
    ]
    if playlist or search:
        args.extend(["--yes-playlist", "--flat-playlist", "--lazy-playlist"])
    else:
        args.extend(["--no-playlist", "--playlist-items", "1"])
    if shutil.which("node"):
        args.extend(["--js-runtimes", "node"])
    if os.getenv("SSL_CERT_FILE"):
        # Respect an explicitly configured CA bundle, including for the yt-dlp subprocess.
        args.extend(["--compat-options", "no-certifi"])
    return args


def explain(error: ToolError, *, youtube: bool = False) -> MediaError:
    detail = str(error).lower().replace("’", "'")
    if "http error 429" in detail or "http 429" in detail or "too many requests" in detail:
        return RateLimited(t("media.rate_limit"))
    if youtube or "[youtube" in detail:
        if "this content isn't available, try again later" in detail:
            return RateLimited(t("media.rate_limit"))
        if any(
            s in detail
            for s in ("private video", "confirm your age", "age-restricted", "members-only")
        ):
            return MediaError(t("media.login"))
        challenges = (
            "not a bot",
            "not a robot",
            "this helps protect our community",
            "вы не бот",
            "вы не робот",
        )
        if any(phrase in detail for phrase in challenges):
            return YouTubeCheck(t("media.youtube_check"))
    if any(part in detail for part in ("larger than", "max-filesize", "file is too large")):
        return MediaError(t("media.too_large"))
    if "requested format is not available" in detail:
        return MediaError(t("media.format"))
    if "http error 403" in detail:
        return MediaError(t("media.forbidden"))
    if any(part in detail for part in ("sign in", "login required", "private video", "log in")):
        return MediaError(t("media.login"))
    if "unsupported url" in detail or "no suitable extractor" in detail:
        return MediaError(t("media.full_link"))
    return MediaError(t("media.unavailable"))


@contextmanager
def youtube_cookies(folder: Path, enabled: bool):
    """Give each yt-dlp process its own writable copy of a read-only server secret."""
    if not enabled:
        yield ()
        return
    try:
        source = Path(os.environ["YOUTUBE_COOKIES_FILE"])
        lines = source.read_bytes().splitlines()
    except (KeyError, OSError):
        raise RateLimited(t("media.youtube_session")) from None
    cookies = []
    for line in lines:
        fields = line.removeprefix(b"#HttpOnly_").split(b"\t")
        domain = fields[0].lower().lstrip(b".")
        if len(fields) == 7 and (domain == b"youtube.com" or domain.endswith(b".youtube.com")):
            cookies.append(line)
    if not cookies:
        raise RateLimited(t("media.youtube_session"))
    with TemporaryDirectory(dir=folder) as private:
        copy = Path(private) / "cookies.txt"
        copy.write_bytes(b"# Netscape HTTP Cookie File\n" + b"\n".join(cookies) + b"\n")
        yield ("--cookies", str(copy.resolve()))


async def photo_clip(url: str) -> Clip:
    post = await read_post(url)
    return Clip(url, post.title, post.duration, (), bool(post.sound), post=post)


async def inspect_link(url: str, folder: Path) -> Clip:
    if not url or video_url(url) != url:
        raise MediaError(t("media.direct"))
    if short_url(url):
        url = await resolve(url)
    if "/photo/" in url:
        return await photo_clip(url)
    try:
        return await _inspect_video(url, folder)
    except YouTubeCheck:
        if not url.startswith(YOUTUBE_WATCH):
            raise
    # Retry only the challenged item, never a private video or an HTTP 429.
    await asyncio.sleep(YOUTUBE_INTERVAL)
    return await _inspect_video(url, folder, session=bool(os.getenv("YOUTUBE_COOKIES_FILE")))


async def _inspect_video(url: str, folder: Path, *, session: bool = False) -> Clip:
    try:
        with youtube_cookies(folder, session) as cookies:
            args = ytdlp() + [*cookies, "--dump-json", "--simulate", "-f", "b*", "--", url]
            payload = await run(args, folder, 80)
        return describe(url, payload, youtube_session=session)
    except ToolError as error:
        # Shared photo posts can also have a /video/ URL and only an audio stream in yt-dlp.
        if url.startswith("https://www.tiktok.com/") and any(
            tag in str(error).lower()
            for tag in ("requested format is not available", "no video formats")
        ):
            return await photo_clip(url)
        raise explain(error, youtube=url.startswith(YOUTUBE_WATCH)) from None
    except NoVideo:
        if url.startswith("https://www.tiktok.com/"):
            return await photo_clip(url)
        raise


def download_args(
    clip: Clip, choice: Choice, *, progress: bool = False, cookies: tuple[str, ...] = ()
) -> list[str]:
    args = ytdlp() + [
        *cookies,
        "--no-simulate",
        "--max-filesize",
        str(SOURCE_LIMIT),
        "--quiet",
        "--match-filters",
        "!is_live & availability=public & age_limit<18" if clip.youtube_session else "!is_live",
        "--concurrent-fragments",
        "2",
        "--merge-output-format",
        "mp4/mkv",
        "--postprocessor-args",
        "Merger+ffmpeg_o:-map_metadata -1 -map_chapters -1",
        "--output",
        "input.%(ext)s",
    ]
    if progress:
        args.extend(
            [
                "--progress",
                "--newline",
                "--progress-delta",
                "0.5",
                "--progress-template",
                DOWNLOAD_TEMPLATE,
            ]
        )
    if choice.kind == "a":
        # If only muxed video exists, prefer a smaller picture for equal audio quality.
        args.extend(["-f", "ba/b", "-S", "abr,asr,+res"])
    else:
        edge = clip.source_size(choice.value)
        args.extend(
            ["-f", "bv*+ba/b/bv", "--format-sort-force", "-S", f"res:{edge},vcodec:h264,acodec:aac"]
        )
    if clip.cached:
        args.extend(["--load-info-json", "clip.json"])
    else:
        args.extend(["--", clip.url])
    return args


async def download_photos(
    clip: Clip, choice: Choice, folder: Path, *, report: Report | None = None
) -> list[Path]:
    if not clip.post or choice.kind != "p" or choice not in clip.choices():
        raise MediaError(t("media.photo_link"))
    return await fetch_images(clip.post, folder, report=report)


async def download(clip: Clip, choice: Choice, folder: Path, *, report: Report | None = None) -> Path:
    if choice not in clip.choices() or video_url(clip.url) != clip.url:
        raise MediaError(t("media.choose"))
    if clip.post:
        if choice.kind != "a":
            raise MediaError(t("media.choose_audio"))
        return await download_sound(clip.post, folder, report=report)
    if clip.cached:
        (folder / "clip.json").write_bytes(clip.cached)
    youtube = clip.url.startswith(YOUTUBE_WATCH)
    try:
        with youtube_cookies(folder, youtube and clip.youtube_session) as cookies:
            await run(
                download_args(clip, choice, progress=report is not None, cookies=cookies),
                folder,
                max(420, SOURCE_LIMIT // 700_000),
                on_line=(lambda line: download_line(line, report)) if report else None,
            )
    except ToolError as error:
        raise explain(error, youtube=youtube) from None
    matches = [
        p
        for p in folder.glob("input.*")
        if re.fullmatch(r"input\.[a-zA-Z0-9]{1,10}", p.name)
        and p.suffix not in {".part", ".ytdl"}
        and p.is_file()
        and not p.is_symlink()
    ]
    if len(matches) != 1:
        raise MediaError(t("media.source"))
    return matches[0]


@dataclass(frozen=True)
class Streams:
    duration: float
    video: dict | None
    audio: dict | None
    width: int
    height: int
    rotation: int
    clean_mp4: bool = False


def faststart(path: Path) -> bool:
    """Look at top-level MP4 box headers only, without reading the video payload."""
    end = path.stat().st_size
    with path.open("rb") as stream:
        for index in range(32):
            start = stream.tell()
            header = stream.read(8)
            if len(header) != 8:
                return False
            size, kind = struct.unpack(">I4s", header)
            if index == 0 and kind != b"ftyp":
                return False
            if size == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    return False
                size = int.from_bytes(extended, "big")
            if size < stream.tell() - start or start + size > end:
                return False
            if kind == b"moov":
                return True
            if kind in (b"mdat", b"moof"):
                return False
            stream.seek(start + size)
    return False


async def probe(path: Path) -> Streams:
    args = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-show_entries",
        (
            "format=duration,format_name:format_tags:stream=codec_type,codec_name,pix_fmt,"
            "width,height,duration,bit_rate:stream_tags:stream_disposition=attached_pic:"
            "stream_side_data=rotation:chapter=id"
        ),
        "-of",
        "json",
        str(path.resolve()),
    ]
    try:
        result = json.loads(await run(args, path.parent, 25))
    except (ToolError, ValueError):
        raise MediaError(t("media.read")) from None
    streams = result.get("streams", [])
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    video = next(
        (
            s
            for s in streams
            if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
        ),
        None,
    )
    duration = number(result.get("format", {}).get("duration")) or max(
        (number(s.get("duration")) for s in streams), default=0
    )
    if not duration:
        raise MediaError(t("media.duration"))
    meta = video or {}
    width, height = meta.get("width", 0), meta.get("height", 0)
    rotation = next((int(d["rotation"]) for d in meta.get("side_data_list", []) if "rotation" in d), 0)
    if rotation % 180:
        width, height = height, width
    container = result.get("format", {})
    # Remux if there are additional tracks, chapters or descriptive metadata to remove.
    clean_mp4 = (
        path.suffix.lower() == ".mp4"
        and "mp4" in container.get("format_name", "").split(",")
        and len(streams) == 1 + int(bool(audio))
        and not result.get("chapters")
        and set(container.get("tags", {}))
        <= {"major_brand", "minor_version", "compatible_brands", "encoder"}
        and all(
            set(s.get("tags", {})) <= {"language", "handler_name", "vendor_id", "encoder"}
            for s in streams
        )
    )
    return Streams(duration, video, audio, width, height, rotation, clean_mp4)


def scaled(width: int, height: int, edge: int) -> tuple[int, int]:
    ratio = min(1, edge / min(width, height))
    return tuple(max(2, round(dim * ratio / 2) * 2) for dim in (width, height))


def video_options(info: Streams, target: int, size: int, *, force_encode: bool = False) -> list[str]:
    if not info.video or min(info.width, info.height) < 2:
        raise MediaError(t("media.track"))
    width, height = scaled(info.width, info.height, target)
    if width * height > 9_000_000:
        raise MediaError(t("media.aspect"))
    args = ["-map", "0:V:0", "-map", "0:a:0?", "-movflags", "+faststart"]
    rate, audio_rate = bitrate_budget(info.duration, bool(info.audio))
    copy_audio = not info.audio or info.audio["codec_name"] == "aac"
    # Conservatively budget for the entire replacement audio track.
    extra = 0 if copy_audio else info.duration * audio_rate * 125
    if (
        not force_encode
        and info.video.get("codec_name") == "h264"
        and info.video.get("pix_fmt") == "yuv420p"
        and not info.rotation
        and (width, height) == (info.width, info.height)
        and size + extra < UPLOAD_LIMIT * 0.99
    ):
        if copy_audio:
            return args + ["-c", "copy"]
        return args + ["-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", f"{audio_rate}k"]
    if rate < min_rate(target):
        raise TooLarge(t("media.too_large"))
    rate = min(rate, 8000)
    args.extend(
        [
            "-vf",
            f"scale={width}:{height}:flags=bicubic,setsar=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-maxrate",
            f"{rate}k",
            "-bufsize",
            f"{rate * 2}k",
        ]
    )
    if (
        not force_encode
        and info.audio
        and copy_audio
        and 0 < number(info.audio.get("bit_rate")) <= audio_rate * 1000
    ):
        args.extend(["-c:a", "copy"])
    elif info.audio:
        args.extend(["-c:a", "aac", "-ac", "2", "-b:a", f"{audio_rate}k"])
    return args


async def convert(source: Path, choice: Choice, *, report: Report | None = None) -> Output:
    info = await probe(source)
    args = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-filter_threads",
        "1",
        "-threads",
        "2",
        "-i",
        str(source.resolve()),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]
    if report:
        args.extend(["-nostats", "-progress", "pipe:1"])
    options = []
    if choice.kind == "a":
        if not info.audio:
            raise MediaError(t("media.no_audio"))
        if not fits_audio(choice.value, info.duration):
            raise TooLarge(t("media.too_large"))
        target = source.with_name("result.mp3")
        args.extend(
            [
                "-map",
                "0:a:0",
                "-vn",
                "-c:a",
                "libmp3lame",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                f"{choice.value}k",
            ]
        )
    else:
        target = source.with_name("result.mp4")
        size = source.stat().st_size
        options = video_options(info, choice.value, size)
        if options[-2:] == ["-c", "copy"] and info.clean_mp4 and faststart(source):
            return Output(source, max(1, round(info.duration)), info.width, info.height, not info.audio)
    for attempt in range(2):
        try:
            await run(
                args + options + [str(target.resolve())],
                source.parent,
                max(600, UPLOAD_LIMIT // 250_000),
                on_line=(lambda line: encode_line(line, info.duration, report)) if report else None,
            )
            if target.stat().st_size <= UPLOAD_LIMIT:
                break
        except ToolError:
            if attempt or "copy" not in options:
                raise MediaError(t("media.convert")) from None
        if attempt or "copy" not in options:
            raise TooLarge(t("media.too_large"))
        # If copying a stream fails or overshoots, retry once with full encoding.
        options = video_options(info, choice.value, size, force_encode=True)
    if target.stat().st_size > UPLOAD_LIMIT:
        raise TooLarge(t("media.too_large"))
    final = await probe(target)
    if choice.kind == "a" and not final.audio:
        raise MediaError(t("media.no_audio"))
    if choice.kind == "v" and not final.video:
        raise MediaError(t("media.missing"))
    return Output(target, max(1, round(final.duration)), final.width, final.height, not final.audio)


def best_audio_choice(clip: Clip) -> Choice:
    if not clip.has_audio:
        raise MediaError(t("inline.silent"))
    choice = max(clip.audio_choices(), key=lambda c: c.value, default=None)
    if not choice:
        raise MediaError(t("inline.too_large"))
    return choice


async def inline_audio_file(source: Path) -> Output:
    """Keep the original AAC or MP3 bitstream when Telegram can play it."""
    info = await probe(source)
    if not info.audio:
        raise MediaError(t("inline.silent"))
    suffix = {"aac": ".m4a", "mp3": ".mp3"}.get(info.audio.get("codec_name"))
    if suffix:
        # Strip video, cover art, metadata and additional streams without re-encoding.
        target = source.with_name("track" + suffix)
        args = [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-protocol_whitelist",
            "file",
            "-i",
            str(source.resolve()),
            "-map",
            "0:a:0",
            "-vn",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:a",
            "copy",
            str(target.resolve()),
        ]
        try:
            await run(args, source.parent, 120)
            if 0 < target.stat().st_size <= UPLOAD_LIMIT:
                checked = await probe(target)
                if checked.audio and not checked.video:
                    return Output(target, max(1, round(checked.duration)))
        except (ToolError, MediaError):
            pass
        target.unlink(missing_ok=True)
    # Use the measured duration, which can differ from YouTube metadata.
    for rate in sorted(MP3_RATES, reverse=True):
        if fits_audio(rate, info.duration):
            try:
                return await convert(source, Choice("a", rate))
            except TooLarge:
                continue
    raise MediaError(t("inline.too_large"))
