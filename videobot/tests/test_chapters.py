import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from videobot.bot import Job
from videobot.chapters import MAX_CHAPTERS, Chapter, extract_chapters, with_chapters
from videobot.i18n import use_language
from videobot.media import Choice, Output, describe
from videobot.playlist import Playlist

from .test_access import TelegramFixture
from .test_bot import CLIP, URL, USER


class ChapterTests(unittest.TestCase):
    def test_metadata_wins_even_when_the_payload_is_too_large_to_cache(self):
        raw = {
            "duration": 120,
            "title": "Sample",
            "formats": [{"vcodec": "avc1", "height": 720, "width": 1280}],
            "chapters": [
                None,
                4,
                {},
                {"start_time": 0, "title": "<Untitled Chapter 1>"},
                {"start_time": -1, "title": "Bad"},
                {"start_time": "NaN", "title": "Bad"},
                {"start_time": True, "title": "Bad"},
                {"start_time": 120, "title": "Outside"},
                {"start_time": 2, "title": 12},
                {"start_time": 3, "title": "\n\t"},
                {"start_time": 61.9, "title": "Two\n  words"},
                {"start_time": "61", "title": "Duplicate"},
                {"start_time": 0, "title": "Start <&>"},
            ],
            "description": "00:00 Other\n00:35 Unused",
            "padding": "x" * 1_500_000,
        }
        clip = describe(URL, json.dumps(raw).encode())
        self.assertIsNone(clip.cached)
        self.assertEqual(clip.chapters, (Chapter(0, "Start <&>"), Chapter(61, "Two words")))

    def test_description_formats_and_boundaries(self):
        text = (
            "Highlights\n• [00:00] Start\n1:13 - Topic A\n2. Topic B — 02:50\n"
            "(1:01:07) End\n00:04:65 Bad seconds\n1:61:01 Bad minutes\n"
            "0:70 Bad seconds\n2:00:00 Too late\n1:13 Duplicate\n"
            "Watch this at 2:21 for details\nhttps://example.com/video?t=25"
        )
        chapters = extract_chapters({"chapters": [{}], "description": text}, 4000)
        self.assertEqual(chapters, ((0, "Start"), (73, "Topic A"), (170, "Topic B"), (3667, "End")))
        with use_language("en"):
            caption, replies = with_chapters("Sample", chapters)
        self.assertEqual(
            caption,
            "Sample\n\n📑 Chapters\n00:00 — Start\n01:13 — Topic A\n02:50 — Topic B\n1:01:07 — End",
        )
        self.assertFalse(replies)

    def test_no_spurious_chapters(self):
        for text in (None, {}, "Uploaded at 10:30", "1:23 Single time", "0:00 A\n0:00 B"):
            self.assertEqual(extract_chapters({"description": text}, 800), ())
        self.assertEqual(with_chapters("Plain", ()), ("Plain", ()))

    def test_pagination_never_breaks_a_timestamp_or_exceeds_telegram_limits(self):
        entries = [{"start_time": i, "title": f"Part {i} " + "🎬" * 120} for i in range(250)]
        chapters = extract_chapters({"chapters": entries}, 250)
        self.assertEqual(len(chapters), MAX_CHAPTERS)
        caption, replies = with_chapters("001 · " + "📽" * 160, chapters)
        self.assertTrue(replies)
        self.assertLessEqual(len(caption.encode("utf-16-le")) // 2, 1024)
        for reply in replies:
            self.assertLessEqual(len(reply.encode("utf-16-le")) // 2, 4096)
        lines = [line for part in (caption, *replies) for line in part.splitlines() if " — " in line]
        self.assertEqual(
            lines, [f"{c.start // 60:02d}:{c.start % 60:02d} — {c.title}" for c in chapters]
        )


class ChapterDeliveryTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        async def fetch(clip, choice, folder, **kwargs):
            path = folder / "source.mp4"
            path.write_bytes(b"fixture")
            return path

        async def encode(path, choice, **kwargs):
            return Output(path, 120, 1280, 720)

        self.fetch = self.enterContext(patch("videobot.bot.download", side_effect=fetch))
        self.enterContext(patch("videobot.bot.convert", side_effect=encode))
        self.bot.send_video.return_value = SimpleNamespace(
            message_id=73, video=SimpleNamespace(file_id="id")
        )
        self.bot.send_audio = AsyncMock(
            return_value=SimpleNamespace(message_id=74, audio=SimpleNamespace(file_id="mp3"))
        )
        chapters = tuple(Chapter(i, f"Topic {i} " + "A" * 48) for i in range(30))
        self.clip = replace(
            CLIP, title="Example", duration=121, chapters=chapters + (Chapter(120, "Outside"),)
        )
        self.job = Job(USER, URL, message_id=15, clip=self.clip)

    async def test_reply_and_relocalized_cached_caption(self):
        choice = Choice("v", 720)
        await self.svc.transfer(self.job, choice)
        self.assertIn("📑 Главы\n00:00 — Topic 0", self.bot.send_video.await_args.kwargs["caption"])
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_parameters"].message_id, 73)
        self.assertIn("00:29 — Topic 29", self.bot.send_message.await_args.args[1])
        self.assertNotIn("Outside", self.bot.send_message.await_args.args[1])
        self.bot.send_video.return_value.message_id = 99
        with use_language("en"):
            await self.svc.transfer(self.job, choice)
        self.fetch.assert_awaited_once()
        last = self.bot.send_video.await_args.kwargs
        self.assertEqual(last["video"], "id")
        self.assertIn("0.00 MB\n\n📑 Chapters", last["caption"])
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_parameters"].message_id, 99)
        self.assertEqual(self.s.balance(USER).used, 2)

    async def test_playlist_cache_recalculates_prefix_and_preserves_charge_on_reply_error(self):
        self.job.playlist = Playlist("playlist", "Title", (URL, URL))
        self.bot.send_message.side_effect = TelegramBadRequest(
            method=SendMessage(chat_id=USER, text="chapters"), message="message to be replied not found"
        )
        with patch("videobot.bot.inspect_link", return_value=self.clip):
            await self.svc.transfer(self.job, Choice("v", 720))
        self.assertTrue(self.job.playlist.finished)
        self.assertEqual(self.job.playlist.sent, 2)
        self.assertEqual(self.s.balance(USER).used, 2)
        self.fetch.assert_awaited_once()
        for i, call in enumerate(self.bot.send_video.await_args_list, 1):
            self.assertTrue(call.kwargs["caption"].startswith(f"{i:03d} · Example\n"))
            self.assertIn("00:00 — Topic 0", call.kwargs["caption"])
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_audio_uses_same_chapters_without_extra_quota(self):
        with use_language("en"):
            await self.svc.transfer(self.job, Choice("a", 192))
        self.assertIn("MP3 · 192 kbps", self.bot.send_audio.await_args.kwargs["caption"])
        self.assertIn("00:00 — Topic 0", self.bot.send_audio.await_args.kwargs["caption"])
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_parameters"].message_id, 74)
        self.assertEqual(self.s.balance(USER).used, 1)
