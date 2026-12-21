"""Public YouTube challenge handling without real accounts or external requests."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from videobot.i18n import t
from videobot.media import Choice, MediaError, RateLimited, describe, download, inspect_link
from videobot.process import ToolError

URL = "https://www.youtube.com/watch?v=83ZI1jsKKJI"
CHECK = "ERROR: [youtube] 83ZI1jsKKJI: Sign in to confirm you're not a bot."
META = {
    "id": "83ZI1jsKKJI",
    "availability": "public",
    "age_limit": 0,
    "duration": 30,
    "formats": [{"vcodec": "none", "acodec": "aac"}],
}


class YouTubeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.folder / "mounted.txt"
        self.secret = (
            b"# Netscape HTTP Cookie File\n"
            b"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-value\n"
            b".notyoutube.com\tTRUE\t/\tTRUE\t0\tother\tother-domain\n"
        )
        self.source.write_bytes(self.secret)
        self.enterContext(patch.dict(os.environ, YOUTUBE_COOKIES_FILE=str(self.source)))
        self.enterContext(patch("videobot.media.YOUTUBE_INTERVAL", 0))
        self.run = self.enterContext(patch("videobot.media.run"))

    async def test_no_session_when_guest_retry_succeeds(self):
        os.environ.pop("YOUTUBE_COOKIES_FILE")
        self.run.side_effect = [ToolError(CHECK), json.dumps(META).encode()]
        self.assertFalse((await inspect_link(URL, self.folder)).youtube_session)
        self.assertEqual(self.run.await_count, 2)
        for call in self.run.await_args_list:
            self.assertNotIn("--cookies", call.args[0])

    async def test_session_is_scoped_copied_and_cleaned(self):
        copies = []

        async def fetch(args, folder, timeout, **kwargs):
            self.assertNotIn(str(self.source), args)
            self.assertNotIn("fixture-value", str(args))
            if "--cookies" not in args:
                raise ToolError(CHECK)
            copy = Path(args[args.index("--cookies") + 1])
            copies.append(copy)
            self.assertIn(b"fixture-value", copy.read_bytes())
            self.assertNotIn(b"other-domain", copy.read_bytes())
            copy.write_bytes(b"yt-dlp updated its own copy")
            if "--dump-json" in args:
                data = dict(META, cookies="fixture-value", http_headers={"Cookie": "fixture-value"})
                return json.dumps(data).encode()
            self.assertIn("--load-info-json", args)
            self.assertNotIn(b"fixture-value", (folder / "clip.json").read_bytes())
            (folder / "input.m4a").write_bytes(b"audio")
            return b""

        self.run.side_effect = fetch
        clip = await inspect_link(URL, self.folder)
        self.assertTrue(clip.youtube_session)
        self.assertFalse(copies[0].exists())
        await download(clip, Choice("a", 128), self.folder)
        self.assertEqual(len(set(copies)), 2)
        self.assertFalse(any(p.exists() for p in copies))
        self.assertEqual(self.source.read_bytes(), self.secret)

    async def test_no_retry_for_login_age_limit_or_other_platforms(self):
        for url, message, expected in (
            (URL, "[youtube] Private video. Sign in if you've been granted access", "media.login"),
            (URL, "[youtube] Sign in to confirm your age", "media.login"),
            (
                URL,
                "[youtube] Sign in to confirm your age. This helps protect our community.",
                "media.login",
            ),
            (URL, "HTTP Error 429: Too Many Requests", "media.rate_limit"),
            (URL, "This content isn’t available, try again later", "media.rate_limit"),
            (
                "https://www.instagram.com/reel/demo/",
                "Sign in to confirm you're not a bot",
                "media.login",
            ),
        ):
            with self.subTest(message=message):
                self.run.reset_mock()
                self.run.side_effect = ToolError(message)
                with self.assertRaises(MediaError) as caught:
                    await inspect_link(url, self.folder)
                self.assertEqual(str(caught.exception), t(expected))
                self.assertEqual(
                    isinstance(caught.exception, RateLimited), expected == "media.rate_limit"
                )
                self.run.assert_awaited_once()
                self.assertNotIn("--cookies", self.run.await_args.args[0])

    async def test_cancel_during_retry_removes_cookie_copy(self):
        self.run.side_effect = [ToolError(CHECK), asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await inspect_link(URL, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [self.source])
        self.assertEqual(self.source.read_bytes(), self.secret)

    async def test_missing_secret_keeps_position_without_disclosing_path(self):
        self.source.unlink()
        self.run.side_effect = ToolError(CHECK)
        with self.assertRaises(RateLimited) as caught:
            await inspect_link(URL, self.folder)
        self.assertEqual(str(caught.exception), t("media.youtube_session"))
        self.run.assert_awaited_once()

    async def test_session_requires_the_same_public_video(self):
        for changes in (
            {"availability": None},
            {"availability": "private"},
            {"availability": "premium_only"},
            {"availability": "subscriber_only"},
            {"availability": "needs_auth"},
            {"age_limit": 18},
            {"id": "other_video"},
        ):
            with self.subTest(changes=changes), self.assertRaises(MediaError):
                describe(URL, json.dumps(META | changes).encode(), youtube_session=True)
