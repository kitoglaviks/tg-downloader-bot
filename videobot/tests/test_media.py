import asyncio
import json
import os
import shutil
import sys
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yt_dlp

from videobot.links import video_url
from videobot.media import (
    Choice,
    Clip,
    MediaError,
    convert,
    describe,
    download,
    inspect_link,
    probe,
    scaled,
    ytdlp,
)
from videobot.process import run

URL = "https://www.youtube.com/watch?v=Abc123DE_f-"


class LinkTests(unittest.TestCase):
    def test_supported(self):
        links = {
            "m.youtube.com/shorts/Abc123DE_f-?si=xyz": URL,
            "https://youtu.be/Abc123DE_f-?t=13": URL,
            URL + "&list=WatchLater": URL,
            "смотри https://vm.tiktok.com/ZtAbcd9/ прямо сейчас!": "https://vm.tiktok.com/ZtAbcd9/",
            "https://vt.tiktok.com/ZXabcd/": "https://vt.tiktok.com/ZXabcd/",
            "https://tiktok.com/t/Abcd123/": "https://www.tiktok.com/t/Abcd123/",
            "http://tiktok.com/@creator/video/1234567890?from=share": "https://www.tiktok.com/@creator/video/1234567890",
            "https://instagram.com/me/reels/ZX12_a/?igsh=123": "https://www.instagram.com/reel/ZX12_a/",
            "instagram.com/p/WXYZ-12/": "https://www.instagram.com/p/WXYZ-12/",
        }
        # Exercise the real extractor filters with no network requests.
        with yt_dlp.YoutubeDL(
            {
                "quiet": True,
                "allowed_extractors": ytdlp()[ytdlp().index("--use-extractors") + 1].split(","),
            }
        ) as ydl:
            self.assertEqual(set(ydl._ies), {"Youtube", "TikTok", "TikTokVM", "Instagram"})
            for raw, canonical in links.items():
                with self.subTest(raw=raw):
                    self.assertEqual(video_url(raw), canonical)
                    self.assertEqual(video_url(canonical), canonical)
                    self.assertTrue(any(ie.suitable(canonical) for ie in ydl._ies.values()))

    def test_reject(self):
        for raw in (
            "https://127.0.0.1/x",
            "https://youtube.com@invalid.com/watch?v=Abc123DE_f-",
            "https://www.youtube.com.invalid.com/watch?v=Abc123DE_f-",
            "https://www.youtube.com:9000/watch?v=Abc123DE_f-",
            "file:///etc/passwd",
            "https://www.youtube.com/playlist?list=123",
            "https://www.instagram.com/reels/audio/1234",
            "https://www.tiktok.com/@name",
            URL + " " + URL,
            "https://[not-ipv6/",
            "не ссылка",
            "",
            "https://instagram.com/share/reel/abcde/",
        ):
            self.assertIsNone(video_url(raw), raw)

    def test_metadata_guards(self):
        for data in (
            {"is_live": True},
            {"live_status": "is_upcoming"},
            {"availability": "private"},
            {"vcodec": "none"},
            {"has_drm": True},
            {"duration": 36000},
        ):
            with self.assertRaises(MediaError):
                describe(URL, json.dumps(data).encode())
        with self.assertRaises(MediaError):
            describe(URL, b"")

    def test_choices(self):
        clip = describe(
            URL, b'{"title":"A","duration":30,"formats":[{"width":540,"height":960,"acodec":"none"}]}'
        )
        self.assertEqual([c.code for c in clip.choices()], ["v540", "v480", "v360"])
        self.assertEqual(clip.source_size(360), 540)
        self.assertEqual(scaled(1920, 1080, 720), (1280, 720))
        self.assertEqual(scaled(360, 640, 720), (360, 640))
        long = Clip(URL, "long", 1800, (720, 1080), True)
        self.assertIn(Choice("a", 192), long.choices())
        self.assertNotIn(Choice("a", 320), long.choices())
        self.assertNotIn(Choice("v", 1080), long.choices())


class LocalHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()

    async def test_process_limits(self):
        with self.assertRaises(MediaError):
            await run([sys.executable, "-c", "import time; time.sleep(20)"], self.folder, 0.2)
        with patch.dict(os.environ, BOT_TOKEN="dummy", ALLOWED_USER_IDS="345", YOUTUBE_COOKIES_FILE="bad"):
            await run(
                [
                    sys.executable,
                    "-c",
                    "import os; assert not {'BOT_TOKEN','ALLOWED_USER_IDS','YOUTUBE_COOKIES_FILE'} & set(os.environ)",
                ],
                self.folder,
                5,
            )
        task = asyncio.create_task(
            run([sys.executable, "-c", "import time; time.sleep(20)"], self.folder, 10)
        )
        await asyncio.sleep(0.2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)

    async def test_no_unapproved_url(self):
        with self.assertRaises(MediaError):
            await inspect_link("http://localhost:10000", self.folder)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_local_download_and_conversion(self):
        # This localhost server only serves a generated test chart and non-musical noise.
        web = self.folder / "web"
        web.mkdir()
        ff = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
        await run(
            ff
            + [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=540x960:rate=20",
                "-f",
                "lavfi",
                "-i",
                "anoisesrc=duration=1.2:amplitude=0.001",
                "-t",
                "1.2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "clip.mp4",
            ],
            web,
            35,
        )
        await run(ff + ["-i", "clip.mp4", "-vn", "-c:a", "copy", "sound.m4a"], web, 20)
        await run(ff + ["-i", "clip.mp4", "-an", "-c:v", "copy", "silent.mp4"], web, 20)
        with self.assertRaisesRegex(MediaError, "звуковой"):
            await convert(web / "silent.mp4", Choice("a", 128))
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(LocalHandler, directory=str(web)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addAsyncCleanup(asyncio.to_thread, server.shutdown)
        root = f"http://127.0.0.1:{server.server_port}"
        combined = {
            "url": root + "/clip.mp4",
            "format_id": "combined",
            "width": 540,
            "height": 960,
            "ext": "mp4",
            "vcodec": "avc1",
            "acodec": "mp4a",
        }
        split = [
            {
                "url": root + "/sound.m4a",
                "format_id": "audio",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
            },
            {**combined, "url": root + "/silent.mp4", "format_id": "video", "acodec": "none"},
        ]
        audio_only = [split[0]]
        for index, formats in enumerate(([combined], split, audio_only)):
            fake = {
                "id": "test123",
                "extractor": "youtube",
                "extractor_key": "Youtube",
                "_type": "video",
                "title": "Тест",
                "duration": 1.2,
                "formats": formats,
            }
            (self.folder / "fixture.json").write_text(json.dumps(fake), encoding="utf8")
            # Simulate an extracted response, then re-use it exactly as the bot would.
            result = await run(
                ytdlp() + ["--dump-json", "--simulate", "-f", "b*", "--load-info-json", "fixture.json"],
                self.folder,
                25,
            )
            clip = describe(URL, result)
            choices = (Choice("v", 360), Choice("a", 192), Choice("v", 540))
            if formats is audio_only:
                self.assertEqual([c.code for c in clip.choices()], ["a128", "a192", "a320"])
                choices = (Choice("a", 192),)
            for choice in choices:
                with self.subTest(index=index, choice=choice):
                    work = self.folder / f"download-{index}-{choice.code}"
                    work.mkdir()
                    fetched, encoded = [], []
                    source = await download(clip, choice, work, report=fetched.append)
                    out = await convert(source, choice, report=encoded.append)
                    self.assertTrue(any("100%" in line for line in fetched))
                    if choice.kind == "a" or choice.value < 540:
                        self.assertTrue(any("%" in line for line in encoded))
                    data = await probe(out.path)
                    self.assertTrue(out.path.stat().st_size > 1000)
                    self.assertAlmostEqual(data.duration, 1.2, delta=0.15)
                    if choice.kind == "a":
                        self.assertIsNone(data.video)
                        self.assertEqual(data.audio["codec_name"], "mp3")
                    else:
                        self.assertEqual(data.video["codec_name"], "h264")
                        self.assertEqual(data.audio["codec_name"], "aac")
                        self.assertEqual(
                            (out.width, out.height), (choice.value, 640 if choice.value == 360 else 960)
                        )
        # Exercise the actual yt-dlp filter and cookie file handling against the local audio.
        secret = self.folder / "mounted.txt"
        fixture = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture\n"
        secret.write_bytes(fixture)
        work = self.folder / "session"
        work.mkdir()
        data = dict(fake, id=URL[-11:], availability="public", age_limit=0, formats=audio_only)
        clip = describe(URL, json.dumps(data).encode(), youtube_session=True)
        with patch.dict(os.environ, YOUTUBE_COOKIES_FILE=str(secret)):
            source = await download(clip, Choice("a", 192), work)
        self.assertEqual(source.read_bytes(), (web / "sound.m4a").read_bytes())
        self.assertEqual(secret.read_bytes(), fixture)
        self.assertFalse(list(work.glob("*.txt")))
        with patch("videobot.media.UPLOAD_LIMIT", 100), self.assertRaises(MediaError):
            await convert(web / "clip.mp4", Choice("a", 320))

    async def create_mp4(self):
        target = self.folder / "native.mp4"
        await run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=15",
                "-f",
                "lavfi",
                "-i",
                "anoisesrc=duration=1:seed=44:amplitude=0.005",
                "-t",
                "1",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(target),
            ],
            self.folder,
            25,
        )
        return target

    async def test_native_video_and_metadata(self):
        from videobot.media import faststart

        source = await self.create_mp4()
        self.assertTrue(faststart(source))
        native = await convert(source, Choice("v", 360))
        self.assertEqual(native.path, source)
        self.assertFalse(native.silent)
        self.assertEqual((native.width, native.height), (640, 360))
        for filename, opts in [
            ("slow.mp4", []),
            ("tagged.mp4", ["-metadata", "title=extra", "-movflags", "+faststart"]),
        ]:
            await run(
                ["ffmpeg", "-v", "error", "-i", str(source), "-c", "copy", *opts, filename],
                self.folder,
                10,
            )
            file = self.folder / filename
            self.assertEqual(faststart(file), bool(opts))
            converted = await convert(file, Choice("v", 360))
            self.assertNotEqual(converted.path, file)
            self.assertTrue(faststart(converted.path))
            self.assertTrue((await probe(converted.path)).clean_mp4)
        bad = self.folder / "invalid.mp4"
        bad.write_bytes(b"\0\0\0\x01ftyp\x00")
        self.assertFalse(faststart(bad))

    async def test_only_audio_changes(self):
        source = await self.create_mp4()
        mixed = self.folder / "mixed.mkv"
        await run(
            ["ffmpeg", "-v", "error", "-i", str(source), "-c:v", "copy", "-c:a", "libopus", str(mixed)],
            self.folder,
            15,
        )
        converted = await convert(mixed, Choice("v", 360))
        self.assertEqual((await probe(converted.path)).audio["codec_name"], "aac")

        async def video_hash(path):
            return await run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(path),
                    "-map",
                    "0:v:0",
                    "-c:v",
                    "copy",
                    "-bsf:v",
                    "h264_mp4toannexb",
                    "-f",
                    "hash",
                    "-",
                ],
                self.folder,
                15,
            )

        self.assertEqual(await video_hash(mixed), await video_hash(converted.path))

    async def test_copy_failure_retries_once(self):
        from videobot.process import ToolError

        source = await self.create_mp4()
        slow = self.folder / "other.mp4"
        await run(["ffmpeg", "-v", "error", "-i", str(source), "-c", "copy", str(slow)], self.folder, 15)
        attempts = []

        async def first_copy_fails(args, folder, timeout, **kwargs):
            if args[0] == "ffmpeg":
                attempts.append(args)
                if len(attempts) == 1:
                    raise ToolError("fixture refused to remux")
            return await run(args, folder, timeout, **kwargs)

        with patch("videobot.media.run", side_effect=first_copy_fails):
            out = await convert(slow, Choice("v", 360))
        self.assertEqual(len(attempts), 2)
        self.assertIn("copy", attempts[0])
        self.assertIn("libx264", attempts[1])
        self.assertNotIn("copy", attempts[1])
        self.assertTrue(out.path.is_file())
