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


def video_url(text: str) -> str | None:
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
        parts = urlsplit(raw)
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
