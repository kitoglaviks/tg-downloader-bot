"""Turn a single shared link into a supported, canonical HTTPS URL."""

import re
from urllib.parse import parse_qs, urlsplit

YOUTUBE = {"youtube.com", "www.youtube.com", "m.youtube.com"}
TIKTOK = {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}
TIKTOK_SHORT = {"vm.tiktok.com", "vt.tiktok.com"}
INSTAGRAM = {"instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am"}


def tiktok_url(host: str, path: str) -> str | None:
    """Only return known TikTok routes, including for untrusted redirect targets."""
    path = path.rstrip("/")
    if host in TIKTOK:
        if re.fullmatch(r"/(?:@[\w.-]+|share)/(?:photo|video)/[0-9]{5,25}", path):
            return "https://www.tiktok.com" + path
        mobile = re.fullmatch(r"/(?:v/([0-9]{5,25})\.html|video/([0-9]{5,25}))", path)
        if mobile:
            return f"https://www.tiktok.com/share/video/{mobile[1] or mobile[2]}"
        if re.fullmatch(r"/t/[a-zA-Z0-9_-]{4,64}", path):
            return f"https://www.tiktok.com{path}/"
    if host in TIKTOK_SHORT and re.fullmatch(r"/[a-zA-Z0-9_-]{4,64}", path):
        return f"https://{host}{path}/"
    return None


def _shared_link(text: str):
    # The mobile apps often add a caption before or after the URL.
    text = text.replace("\u200b", "").replace("\ufeff", "")
    found = re.findall(r"(?i)https?://[^\s<>\"']+", text)
    if len(found) > 1:
        return None
    raw = (found[0] if found else text.strip()).rstrip(".,!?;:)]}»…")
    if not raw or len(raw) > 2048 or "\\" in raw or any(c.isspace() for c in raw):
        return None
    if not found:
        raw = "https://" + raw
    try:
        return urlsplit(raw)
    except ValueError:
        return None


PLAYLIST_BASE = "https://www.youtube.com/playlist?list="


def playlist_url(text: str) -> str | None:
    parts = _shared_link(text)
    if not parts:
        return None
    host = parts.netloc.lower()
    direct = host in YOUTUBE | {"music.youtube.com"} and parts.path.rstrip("/") == "/playlist"
    if not direct and not (host in YOUTUBE | {"youtu.be", "www.youtu.be"} and video_url(text)):
        return None
    try:
        params = parse_qs(parts.query, max_num_fields=80)
    except ValueError:
        return None
    keys = params.get("list", [])
    # Do not expand an infinite radio mix (RD...), personal history or a channel.
    if len(keys) != 1 or not re.fullmatch(r"(?:PL|UU|FL|OLAK5uy_)[A-Za-z0-9_-]{8,100}", keys[0]):
        return None
    url = PLAYLIST_BASE + keys[0]
    if direct and "index" in params:
        index = params["index"][0]
        if not re.fullmatch("[1-9][0-9]{0,5}", index):
            return None
        url += f"&index={index}"
    return url


def video_url(text: str) -> str | None:
    parts = _shared_link(text)
    if not parts:
        return None
    try:
        # Compare the complete authority. Credentials, IP addresses and ports fail.
        host = parts.netloc.lower()
        path = parts.path.rstrip("/")
        if host in YOUTUBE or host in {"youtu.be", "www.youtu.be"}:
            if host.endswith("youtu.be"):
                key = path.removeprefix("/")
            elif path == "/watch":
                key = parse_qs(parts.query, max_num_fields=80).get("v", [""])[0]
            else:
                match = re.fullmatch(r"/(?:embed|shorts|live)/([\w-]{11})", path, re.ASCII)
                key = match[1] if match else ""
            if re.fullmatch(r"[a-zA-Z0-9_-]{11}", key):
                return f"https://www.youtube.com/watch?v={key}"
        if host in TIKTOK or host in TIKTOK_SHORT:
            return tiktok_url(host, path)
        if host in INSTAGRAM:
            match = re.fullmatch(r"/(?:[\w.]+/)?(p|reels?|tv)/([a-zA-Z0-9_-]{4,64})", path)
            if match and not path.startswith("/share/") and match[2] != "audio":
                kind = "reel" if match[1] == "reels" else match[1]
                return f"https://www.instagram.com/{kind}/{match[2]}/"
    except ValueError:
        return None
    return None
