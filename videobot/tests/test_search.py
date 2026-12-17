"""YouTube metadata, private search, and Telegram inline mode. No live services."""

import asyncio
import json
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from videobot.bot import FileCaption, SentFile
from videobot.i18n import t
from videobot.links import video_url
from videobot.media import Choice, MediaError
from videobot.search import Hit, Query, Search, parse_results, query_from_text

from .test_access import ADMIN, TelegramFixture
from .test_bot import CLIP, URL, USER, message_data

TRACKS = tuple(Hit(f"vid{i:08d}", f"Track {i}", "Artist", "3:15") for i in range(10))


class MetadataTests(unittest.TestCase):
    def test_title_and_modes(self):
        self.assertEqual(query_from_text("  Тест  \n 123 "), Query("Тест 123"))
        self.assertEqual(query_from_text("МУЗЫКА:  AC/DC "), Query("AC/DC", True))
        self.assertEqual(query_from_text("mp3 Mozart"), Query("Mozart", True))
        self.assertEqual(query_from_text("/music Mozart"), Query("Mozart", True))
        self.assertEqual(query_from_text("/search Music Video"), Query("Music Video"))
        self.assertEqual(query_from_text("video Mozart"), Query("Mozart"))
        # Explicit slash commands must preserve titles beginning with a mode word.
        self.assertEqual(
            query_from_text("Music Sounds Better With You", music=True),
            Query("Music Sounds Better With You", True),
        )
        self.assertEqual(video_url(URL.replace("www.", "music.")), URL)
        for text in (
            "",
            "a",
            "— — —",
            "x" * 121,
            "/admin",
            "go to https://example.com",
            "www.test.net",
            "user@example.org",
            "123456789:" + "A" * 30,
            "two\x00words",
        ):
            with self.subTest(text=text):
                self.assertIsNone(query_from_text(text))

    def test_videos_filter_untrusted_rows(self):
        video = {
            "videoId": TRACKS[0].video_id,
            "title": {"runs": [{"text": "  First\n"}, {"text": " title "}]},
            "ownerText": {"simpleText": "Channel"},
            "lengthText": {"simpleText": "1:05:12"},
        }
        live = {"thumbnailOverlays": [{"thumbnailOverlayTimeStatusRenderer": {"style": "LIVE"}}]}
        changes = [
            {},
            {},
            {"videoId": "evil/?v=123"},
            {"videoId": TRACKS[1].video_id, **live},
            {"videoId": TRACKS[2].video_id, "isPlayable": False},
            {"videoId": TRACKS[3].video_id, "upcomingEventData": {"startTime": "1"}},
        ]
        rows = [None, {"adSlotRenderer": {}}, *({"videoRenderer": video | diff} for diff in changes)]
        section = {"sectionListRenderer": {"contents": [{"itemSectionRenderer": {"contents": rows}}]}}
        parsed = parse_results(
            {"contents": {"twoColumnSearchResultsRenderer": {"primaryContents": section}}}, False
        )
        self.assertEqual(parsed, (Hit(TRACKS[0].video_id, "First title", "Channel", "1:05:12"),))

    def test_song_title_artist_and_duration(self):
        cols = [
            {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": text}]}}}
            for text in ("Track 0", "Artist • Album • 3:15")
        ]
        row = {
            "musicResponsiveListItemRenderer": {
                "playlistItemData": {"videoId": TRACKS[0].video_id},
                "flexColumns": cols,
            }
        }
        section = {
            "sectionListRenderer": {"contents": [{"musicShelfRenderer": {"contents": [{}, row]}}]}
        }
        tabs = [{"tabRenderer": {"content": section}}]
        self.assertEqual(
            parse_results({"contents": {"tabbedSearchResultsRenderer": {"tabs": tabs}}}, True),
            TRACKS[:1],
        )


class LookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.s = Search()
        self.addAsyncCleanup(self.s.close)
        self.request = self.enterContext(patch.object(self.s, "_request", return_value=TRACKS))

    async def test_duplicate_requests_expiry_and_mode_separation(self):
        async def slow(query):
            await asyncio.sleep(0)
            return TRACKS

        self.request.side_effect = slow
        q = Query("Test")
        first, second = await asyncio.gather(self.s.lookup(q), self.s.lookup(q))
        self.assertEqual(first, second)
        self.assertEqual(await self.s.lookup(q), TRACKS)
        self.request.assert_awaited_once_with(q)
        await self.s.lookup(Query("Test", True))
        self.assertEqual(self.request.await_count, 2)
        with patch("videobot.search.CACHE_TTL", 0):
            other = Query("Expired")
            await self.s.lookup(other)
            self.s.prune()
            self.assertIsNone(self.s.cached(other))
            self.assertEqual(self.s.cached(q), TRACKS)

    async def test_cancelled_lookup_releases_waiters(self):
        started = asyncio.Event()

        async def slow(query):
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            await asyncio.sleep(0)
            return TRACKS

        self.request.side_effect = slow
        q = Query("same")
        leader = asyncio.create_task(self.s.lookup(q))
        await started.wait()
        follower = asyncio.create_task(self.s.lookup(q))
        await asyncio.sleep(0)
        leader.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await leader
        self.assertEqual(await asyncio.gather(follower, self.s.lookup(q)), [TRACKS, TRACKS])
        self.assertEqual(self.request.await_count, 2)

    async def test_fallback_is_metadata_only_with_a_fixed_target(self):
        self.request.side_effect = KeyError("contents")
        song = {
            "ie_key": "Youtube",
            "id": TRACKS[0].video_id,
            "title": "Track 0",
            "duration": 195,
            "uploader": "Artist",
        }
        payload = b"\n".join(
            json.dumps(song | fields).encode()
            for fields in [
                {},
                {"id": TRACKS[1].video_id, "availability": "private"},
                {"id": TRACKS[2].video_id, "live_status": "is_live"},
                {"id": TRACKS[3].video_id, "ie_key": "Generic"},
            ]
        )
        with patch("videobot.search.run", return_value=payload) as run:
            self.assertEqual(await self.s.lookup(Query("A & B #song", True)), TRACKS[:1])
            args = run.await_args.args[0]
            self.assertEqual(
                args[-2:], ["--", "https://music.youtube.com/search?q=A+%26+B+%23song#songs"]
            )
            self.assertIn("--flat-playlist", args)
            self.assertIn("--skip-download", args)
            await self.s.lookup(Query("--test"))
            self.assertEqual(run.await_args.args[0][-2:], ["--", "ytsearch10:--test"])

    async def test_no_retry_after_rate_limit(self):
        self.request.side_effect = MediaError("slow down")
        with patch("videobot.search.run") as run:
            with self.assertRaises(MediaError):
                await self.s.lookup(Query("test"))
            run.assert_not_called()


class SearchFlowTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc.inline.username = "TestSearchBot"
        self.bot.answer_inline_query = AsyncMock()
        self.bot.send_audio = AsyncMock(return_value=SimpleNamespace(message_id=16))
        self.load = self.enterContext(patch.object(self.svc.search, "_request", return_value=TRACKS))
        self.inspect = self.enterContext(
            patch("videobot.bot.inspect_link", side_effect=lambda url, folder: replace(CLIP, url=url))
        )
        self.enterContext(patch("videobot.search_ui.TYPING_DELAY", 0))

    async def open(self, text, uid=USER):
        await self.msg(text, uid)
        job = self.svc.jobs[uid]
        await job.task
        return job

    async def tap(self, job, action):
        await self.cb(f"{job.key}:{action}", job.user)
        await job.task

    def buttons(self, *, new=False):
        method = self.bot.send_message if new else self.bot.edit_message_text
        markup = method.await_args.kwargs["reply_markup"]
        return {b.callback_data.split(":")[1] for row in markup.inline_keyboard for b in row}

    async def inline(self, text, uid=USER, offset="", qid="123"):
        await self.feed(
            inline_query={
                "from": message_data(uid)["from"],
                "id": qid,
                "query": text,
                "offset": offset,
                "chat_type": "group",
            }
        )
        return self.bot.answer_inline_query.await_args.kwargs

    async def test_private_navigation_stale_taps_and_selection(self):
        job = await self.open("Big Buck Bunny")
        self.load.assert_awaited_once_with(Query("Big Buck Bunny"))
        self.assertIn("pick4", self.buttons())
        self.assertNotIn("pick5", self.buttons())
        key = job.key
        await self.tap(job, "pick7")
        await self.cb(f"{key}:pick1", USER + 1)
        await self.tap(job, "next")
        self.assertNotEqual(job.key, key)
        self.assertIn("pick9", self.buttons())
        await self.cb(f"{key}:pick0")
        self.inspect.assert_not_awaited()
        await self.tap(job, "pick6")
        self.assertEqual(self.inspect.await_args.args[0], TRACKS[6].url)
        self.assertTrue({"a192", "v720", "back"} <= self.buttons())
        await self.tap(job, "back")
        self.assertIn("pick6", self.buttons())
        await self.tap(job, "prev")
        self.load.assert_awaited_once()
        await self.tap(job, "switch")
        self.load.assert_awaited_with(Query("Big Buck Bunny", True))
        self.assertEqual(self.s.balance(USER).used, 0)
        await self.msg("/cancel")
        self.assertNotIn(USER, self.svc.jobs)

    async def test_music_prompt_and_single_charge_after_delivery(self):
        await self.open("/music")
        self.load.assert_not_awaited()
        job = await self.open("Mozart Lacrimosa")
        self.load.assert_awaited_once_with(Query("Mozart Lacrimosa", True))
        await self.tap(job, "pick0")
        self.assertEqual(self.buttons(), {"a128", "a192", "a320", "more", "back", "cancel"})
        await self.tap(job, "more")
        self.assertIn("v720", self.buttons())
        self.assertEqual(self.s.balance(USER).used, 0)
        key = (USER, TRACKS[0].url, Choice("a", 192))
        self.svc.files[key] = SentFile("cached", FileCaption("Test", 100), time.monotonic() + 120)
        await self.tap(job, "a192")
        self.assertEqual(self.bot.send_audio.await_args.kwargs["audio"], "cached")
        self.assertEqual(self.s.balance(USER).used, 1)
        await self.tap(job, "back")
        self.assertIn("pick0", self.buttons())
        self.assertEqual(self.s.balance(USER).used, 1)

    async def test_empty_results_and_unavailable_video(self):
        self.load.return_value = ()
        job = await self.open("/search no match")
        self.assertEqual(self.buttons(), {"switch", "cancel"})
        self.load.return_value = TRACKS
        self.inspect.side_effect = MediaError("Unavailable")
        await self.tap(job, "switch")
        await self.tap(job, "pick0")
        self.assertEqual(self.buttons(), {"cancel", "back"})
        await self.tap(job, "back")
        self.assertIn("pick0", self.buttons())
        self.assertEqual(self.s.balance(USER).used, 0)

    async def test_prompt_help_and_explicit_command(self):
        await self.msg("/help")
        self.assertIn("@TestSearchBot", self.bot.send_message.await_args.args[1])
        await self.open("/start search")
        self.assertIn("@TestSearchBot", self.bot.send_message.await_args.kwargs["text"])
        await self.open("/music@TestSearchBot Video Games")
        self.load.assert_awaited_once_with(Query("Video Games", True))

    async def test_links_commands_and_admin_inputs_do_not_leak_into_search(self):
        for text in [
            "https://example.org/a",
            "/unknown search",
            "/start yt_v_invalid",
            "/start yt_a_vid00000000?url=evil",
        ]:
            await self.msg(text)
        self.svc.access.pending[ADMIN] = "price"
        with patch.object(self.svc.access, "edit") as edit:
            await self.msg("Private message", ADMIN)
            edit.assert_awaited_once()
        self.inspect.assert_not_awaited()
        await self.open(URL)
        self.inspect.assert_awaited_once()
        self.load.assert_not_awaited()

    async def test_inline_card_download_opens_for_the_recipient(self):
        reply = await self.inline("music Mozart")
        self.assertTrue(reply["is_personal"])
        self.assertEqual(len(reply["results"]), 10)
        article = reply["results"][0]
        self.assertEqual(article.description, "Artist · 3:15")
        self.assertIn(TRACKS[0].url, article.input_message_content.message_text)
        mp3, mp4 = article.reply_markup.inline_keyboard[0]
        self.assertEqual(mp3.url, f"https://t.me/TestSearchBot?start=yt_a_{TRACKS[0].video_id}")
        self.assertFalse(self.svc.jobs)
        self.inspect.assert_not_awaited()
        job = await self.open("/start " + mp3.url.split("=")[1], USER + 1)
        self.assertIn("a192", self.buttons())
        self.assertNotIn("v720", self.buttons())
        self.assertEqual(job.url, TRACKS[0].url)
        await self.open("/start " + mp4.url.split("=")[1], USER + 1)
        # Cached metadata lets the second link send its format menu immediately.
        self.inspect.assert_awaited_once()
        self.assertIn("v720", self.buttons(new=True))
        self.assertNotIn("a192", self.buttons(new=True))
        self.assertEqual(self.s.balance(USER + 1).used, 0)
        self.assertNotIn(USER, self.svc.jobs)

    async def test_inline_privacy_localization_and_token_expiry(self):
        self.s.set_language(USER, "en")
        reply = await self.inline("Mozart")
        self.assertIn("privately", reply["button"].text)
        token = reply["button"].start_parameter
        self.assertRegex(token, r"^find_[a-zA-Z0-9_-]{16}$")
        await self.msg("/start " + token, USER + 1)
        self.assertNotIn(USER + 1, self.svc.jobs)
        job = await self.open("/start " + token)
        self.assertEqual(job.search.query, Query("Mozart"))
        self.load.assert_awaited_once()
        fresh = await self.inline("another", USER + 1)
        with patch("videobot.search_ui.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 301
            await self.msg("/start " + fresh["button"].start_parameter, USER + 1)
        self.assertNotIn(USER + 1, self.svc.jobs)

    async def test_inline_hints_errors_access_and_quota(self):
        self.assertEqual((await self.inline(""))["button"].start_parameter, "search")
        self.assertEqual((await self.inline("Test", offset="10"))["results"], [])
        self.svc.allowed = {USER}
        self.assertIsNone((await self.inline("Test", USER + 1))["button"])
        await self.msg("/start yt_v_" + TRACKS[0].video_id, USER + 1)
        self.load.assert_not_awaited()
        self.load.side_effect = MediaError("fail")
        failed = await self.inline("Test")
        self.assertEqual(failed["results"], [])
        self.assertEqual(failed["button"].text, t("search.retry_private"))
        self.load.side_effect = None
        self.s.db.execute("INSERT INTO daily(day,uid,used) VALUES (?,?,5)", (self.s.day(), USER))
        job = await self.open("/search Test")
        await self.tap(job, "pick1")
        await self.msg("/start yt_a_" + TRACKS[1].video_id)
        self.inspect.assert_not_awaited()
        self.assertEqual(job.url, "")

    async def test_inline_typing_skips_obsolete_terms(self):
        with patch("videobot.search_ui.TYPING_DELAY", 0.025):
            await asyncio.gather(self.inline("Moz", qid="1"), self.inline("Mozart", qid="2"))
        self.load.assert_awaited_once_with(Query("Mozart"))
        answers = {c.args[0]: c.kwargs["results"] for c in self.bot.answer_inline_query.await_args_list}
        self.assertEqual(answers["1"], [])
        self.assertEqual(len(answers["2"]), 10)
