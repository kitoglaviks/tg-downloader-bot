"""Offline YouTube playlists, selection, partial failure, membership limits and cancellation."""

import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendVideo

from videobot.bot import VideoBot
from videobot.links import PLAYLIST_BASE, playlist_url, video_url
from videobot.media import Choice, Clip, MediaError, Output, RateLimited, explain, inspect_link
from videobot.playlist import choose_format, inspect_playlist, parse_playlist
from videobot.process import ToolError

from .test_bot import USER, message_data
from .test_credits import buy

KEY = "PL1234567890_-abcdef"
LIST = PLAYLIST_BASE + KEY
WATCH = "https://www.youtube.com/watch?v="
IDS = [f"Video_Num{i:02d}" for i in range(7)]


def payload(n, changes=None):
    records = []
    for i, key in enumerate(IDS[:n]):
        obj = {
            "ie_key": "Youtube",
            "id": key,
            "playlist_id": KEY,
            "playlist_title": "Пример",
            "playlist_index": i + 1,
        }
        obj.update((changes or {}).get(i, {}))
        records.append(json.dumps(obj))
    return "\n".join(records).encode()


def clip(url, sides=(480, 720)):
    return Clip(url, url[-11:], 10, sides, True)


class Links(unittest.IsolatedAsyncioTestCase):
    def test_explicit_and_video_with_list(self):
        for raw in (
            LIST,
            LIST + "&si=token",
            "Вот " + LIST + "!",
            "music.youtube.com/playlist?list=" + KEY,
            WATCH + IDS[0] + "&list=" + KEY + "&index=4",
            "https://youtu.be/" + IDS[0] + "?list=" + KEY,
        ):
            self.assertEqual(playlist_url(raw), LIST)
        self.assertEqual(playlist_url(LIST + "&index=4"), LIST + "&index=4")
        self.assertEqual(video_url(WATCH + IDS[0] + "&list=" + KEY), WATCH + IDS[0])
        for raw in (
            "https://user@youtube.com/playlist?list=" + KEY,
            "https://www.youtube.com.invalid/playlist?list=" + KEY,
            LIST + "&list=" + KEY,
            LIST + "&index=0",
            LIST + " " + LIST,
            PLAYLIST_BASE + "RD" + KEY,
            PLAYLIST_BASE + "bad/../x",
            LIST + "/unsafe",
            "https://example.com/playlist?list=" + KEY,
        ):
            self.assertIsNone(playlist_url(raw), raw)

    async def test_flat_metadata_and_untrusted_entries(self):
        fixture = payload(
            6,
            {
                1: {"availability": "private"},
                2: {"id": "../../bad"},
                3: {"ie_key": "Generic"},
                4: {"live_status": "is_live"},
                5: {"url": "http://127.0.0.1/"},
            },
        )
        with patch("videobot.playlist.run", new_callable=AsyncMock, return_value=fixture) as proc:
            pl = await inspect_playlist(LIST + "&index=2", Path("."))
            args = proc.await_args.args[0]
            self.assertIn("--flat-playlist", args)
            self.assertNotIn("--no-playlist", args)
            self.assertEqual(args[-1], LIST)
            self.assertEqual(pl.cursor, 1)
            self.assertEqual(pl.entries, (WATCH + IDS[0], None, None, None, None, WATCH + IDS[5]))
            with self.assertRaises(MediaError):
                await inspect_playlist("https://example.org", Path("."))
            proc.assert_awaited_once()
        for bad in (
            b"",
            b"not-json",
            payload(1, {0: {"playlist_id": "wrong"}}),
            payload(1, {0: {"id": ""}}),
        ):
            with self.assertRaises(MediaError):
                parse_playlist(LIST, bad)
        with self.assertRaises(MediaError):
            parse_playlist(LIST + "&index=5", payload(1))

    def test_choice_never_upscales_or_switches_to_audio(self):
        small = clip(WATCH + IDS[0], (540,))
        self.assertEqual(choose_format(small, Choice("v", 720)), Choice("v", 540))
        self.assertEqual(choose_format(small, Choice("v", 360)), Choice("v", 360))
        with self.assertRaises(MediaError):
            choose_format(Clip(WATCH + IDS[0], "silent", 10, (720,), False), Choice("a", 192))


class PlaylistTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("videobot.media.YOUTUBE_INTERVAL", 0))
        self.bot = Bot("123456789:offline_only")
        self.service = VideoBot(self.bot, set())
        self.dp = self.service.dispatcher()
        self.addAsyncCleanup(self.bot.session.close)
        self.addAsyncCleanup(self.service.close)
        for method in (
            "send_message",
            "edit_message_text",
            "answer_callback_query",
            "send_video",
            "send_audio",
        ):
            setattr(
                self.bot,
                method,
                AsyncMock(return_value=SimpleNamespace(message_id=15, video=None, audio=None)),
            )
        self.pages = self.enterContext(patch("videobot.playlist.run", new_callable=AsyncMock))
        self.pages.return_value = payload(5)
        self.inspect = self.enterContext(patch("videobot.bot.inspect_link", new_callable=AsyncMock))
        self.inspect.side_effect = lambda url, folder: clip(url)
        self.download = self.enterContext(patch("videobot.bot.download", new_callable=AsyncMock))
        self.folders = []

        async def fetch(item, choice, folder, *, report):
            if self.folders and self.folders[-1].exists():
                raise RuntimeError("previous temporary directory still alive")
            self.folders.append(folder)
            src = folder / "item.mp4"
            src.write_bytes(item.title.encode())
            report("50%")
            return src

        async def encode(src, choice, *, report):
            report("70%")
            return Output(src, 10, 1280, 720)

        self.download.side_effect = fetch
        self.enterContext(patch("videobot.bot.convert", side_effect=encode))

    async def message(self, url=LIST):
        await self.dp.feed_raw_update(self.bot, {"update_id": 5, "message": message_data(text=url)})
        job = self.service.jobs[USER]
        await job.task
        return job

    async def select(self, job, code, wait=True):
        msg = message_data()
        msg["from"] = {"id": self.bot.id, "is_bot": True, "first_name": "Bot"}
        previous = job.task
        await self.dp.feed_raw_update(
            self.bot,
            {
                "update_id": 10,
                "callback_query": {
                    "id": "a",
                    "from": message_data()["from"],
                    "chat_instance": "test",
                    "message": msg,
                    "data": job.key + ":" + code,
                },
            },
        )
        if wait and job.task is not previous:
            await job.task

    async def test_separate_deliveries_pause_and_resume_without_repeating(self):
        self.pages.return_value = payload(7)
        job = await self.message()
        await self.select(job, "v1080")
        self.assertEqual(job.playlist.cursor, 5)
        self.assertEqual(self.inspect.await_count, 5)
        self.assertEqual(self.service.store.balance(USER).remaining, 0)
        self.assertIn("&index=6", self.bot.edit_message_text.await_args.kwargs["text"])
        await self.select(job, "resume")
        self.assertEqual(self.bot.send_video.await_count, 5)
        store = self.service.store
        store.campaign(-10001, "partner", "Welcome")
        store.toggle_ad(True, store.settings()["revision"])
        self.assertTrue(store.grant(USER, store.settings()["revision"]))
        await self.select(job, "resume")
        self.assertTrue(job.playlist.finished)
        self.assertEqual(store.balance(USER).remaining, 3)
        self.assertIn("100%", self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual([x.args[0] for x in self.inspect.await_args_list], [WATCH + k for k in IDS[:7]])
        self.assertEqual(
            [c.kwargs["video"].filename[:3] for c in self.bot.send_video.await_args_list],
            ["001", "002", "003", "004", "005", "006", "007"],
        )
        self.assertTrue(all(c.args[1] == Choice("v", 720) for c in self.download.await_args_list))
        self.assertFalse(any(f.exists() for f in self.folders))
        self.assertIsNone(job.clip)
        await self.select(job, "resume")
        await self.select(job, "v720")
        self.assertEqual(self.bot.send_video.await_count, 7)

    async def test_luck_win_allows_exactly_one_more_playlist_item(self):
        self.pages.return_value = payload(7)
        job = await self.message()
        await self.select(job, "v720")
        store = self.service.store
        self.assertEqual(job.playlist.cursor, 5)
        with patch("videobot.store.secrets.randbelow", return_value=0):
            self.assertTrue(store.free_attempt(USER, store.day()))
        await self.select(job, "resume")
        await self.select(job, "resume")
        self.assertEqual(job.playlist.cursor, 6)
        self.assertEqual(self.bot.send_video.await_count, 6)
        self.assertEqual(store.balance(USER).remaining, 0)
        self.assertFalse(job.playlist.finished)

    async def test_playlist_menu_warns_about_credits_after_daily_allowance(self):
        store = self.service.store
        store.contact("@support")
        store.download_sales(True)
        buy(store)
        await self.message()
        menu = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Из них куплено — 1", menu)
        self.assertIn("Доступно сегодня — 6", menu)

    async def test_single_star_purchase_resumes_one_playlist_item(self):
        self.pages.return_value = payload(7)
        store = self.service.store
        store.contact("@support")
        store.download_sales(True)
        job = await self.message()
        await self.select(job, "v720")
        self.assertEqual(job.playlist.cursor, 5)
        buy(store)
        await self.select(job, "resume")
        await self.select(job, "resume")
        self.assertEqual(job.playlist.cursor, 6)
        self.assertEqual(self.bot.send_video.await_count, 6)
        self.assertFalse(store.balance(USER).allowed)

    async def test_skip_missing_and_failed_files_in_audio_playlist(self):
        self.pages.return_value = payload(5, {1: {"availability": "private"}})
        self.inspect.side_effect = [
            clip(WATCH + IDS[0]),
            MediaError("Недоступно"),
            clip(WATCH + IDS[3]),
            clip(WATCH + IDS[4]),
        ]
        job = await self.message()
        await self.select(job, "a192")
        self.assertEqual(job.playlist.skipped, [2, 3])
        self.assertEqual(job.playlist.sent, 3)
        self.assertTrue(job.playlist.finished)
        self.assertEqual(self.bot.send_audio.await_count, 3)
        self.assertEqual(
            [call.kwargs["caption"][:3] for call in self.bot.send_audio.await_args_list],
            ["001", "004", "005"],
        )
        self.assertEqual(self.service.store.balance(USER).used, 3)
        self.bot.send_video.assert_not_called()

    async def test_link_with_video_has_explicit_selection(self):
        url = WATCH + IDS[0] + "&list=" + KEY
        job = await self.message(url)
        self.pages.assert_not_awaited()
        self.inspect.assert_not_awaited()
        await self.select(job, "one")
        self.inspect.assert_awaited_once()
        self.assertEqual(job.clip.url, WATCH + IDS[0])
        other = await self.message(url)
        await self.select(other, "all")
        self.assertEqual(other.playlist.title, "Пример")
        self.assertIsNone(other.clip)
        self.pages.assert_awaited_once()

    async def test_rate_limit_keeps_position(self):
        job = await self.message(LIST + "&index=4")
        self.inspect.side_effect = [RateLimited("Пауза"), clip(WATCH + IDS[3]), clip(WATCH + IDS[4])]
        await self.select(job, "v720")
        self.assertEqual(job.playlist.cursor, 3)
        self.assertEqual(self.service.store.balance(USER).used, 0)
        await self.select(job, "resume")
        self.assertEqual(self.bot.send_video.await_count, 2)
        self.assertEqual(
            self.inspect.await_args_list[0].args[0], self.inspect.await_args_list[1].args[0]
        )

    async def test_album_challenge_retries_then_resumes_same_track(self):
        key = "OLAK5uy_l3oNfCAi1aJqGqQUAg_1L7khLzhZGqdbE"
        self.pages.return_value = payload(7).replace(KEY.encode(), key.encode())
        job = await self.message(WATCH + IDS[0] + "&list=" + key)
        await self.select(job, "all")
        self.inspect.side_effect = inspect_link
        challenge = ToolError("ERROR: [youtube] Sign in to confirm you’re not a bot. --cookies")
        response = b'{"title":"Test","duration":10,"formats":[{"vcodec":"none","acodec":"aac"}]}'
        with (
            patch.dict("os.environ", YOUTUBE_COOKIES_FILE=""),
            patch(
                "videobot.media.run",
                side_effect=[
                    response,
                    challenge,
                    challenge,
                    response,
                    response,
                    response,
                    response,
                ],
            ) as proc,
        ):
            await self.select(job, "a192")
            self.assertEqual(
                (job.playlist.cursor, job.playlist.sent, job.playlist.skipped), (1, 1, [])
            )
            self.assertEqual(self.service.store.balance(USER).used, 1)
            status = self.bot.edit_message_text.await_args.kwargs
            self.assertIn("Я не робот", status["text"])
            self.assertIn("&index=2", status["text"])
            self.assertNotIn("--cookies", status["text"])
            self.assertEqual(
                status["reply_markup"].inline_keyboard[0][0].callback_data, job.key + ":resume"
            )
            await self.select(job, "resume")
            self.assertEqual(
                [c.args[0][-1] for c in proc.await_args_list],
                [WATCH + IDS[i] for i in [0, 1, 1, 1, 2, 3, 4]],
            )
        self.assertEqual(job.playlist.cursor, 5)
        self.assertEqual(self.bot.send_audio.await_count, 5)
        self.assertEqual(self.service.store.balance(USER).used, 5)

    async def test_challenge_on_download_pauses_without_any_skips(self):
        self.pages.return_value = payload(7)
        job = await self.message()
        self.download.side_effect = explain(
            ToolError("[youtube] Sign in to confirm you're not a bot")
        )
        await self.select(job, "a192")
        self.inspect.assert_awaited_once()
        self.assertEqual(job.playlist.cursor, 0)
        self.assertEqual(job.playlist.skipped, [])
        self.assertEqual(self.service.store.balance(USER).used, 0)
        self.assertIn("&index=1", self.bot.edit_message_text.await_args.kwargs["text"])

    async def test_cancel_stops_all_remaining_files(self):
        started = asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.download.side_effect = block
        job = await self.message()
        await self.select(job, "v360", wait=False)
        await asyncio.wait_for(started.wait(), 2)
        await self.select(job, "cancel")
        self.assertTrue(job.task.cancelled())
        self.assertNotIn(USER, self.service.jobs)
        self.bot.send_video.assert_not_called()
        self.inspect.assert_awaited_once()
        self.assertEqual(self.service.store.balance(USER).remaining, 5)

    async def test_admin_downloads_entire_playlist_without_consuming_quota(self):
        self.service.store.admins = frozenset({USER, USER + 1})
        self.pages.return_value = payload(7)
        job = await self.message()
        self.assertNotIn("Доступно сегодня", self.bot.edit_message_text.await_args.kwargs["text"])
        await self.select(job, "a192")
        self.assertEqual(self.bot.send_audio.await_count, 7)
        self.assertTrue(job.playlist.finished)
        self.assertEqual(self.service.store.stats(), (0, 0, 0, 0))
        self.assertTrue(self.service.store.balance(USER + 1).unlimited)
        self.assertFalse(self.service.store.balance(USER).premium)
        self.assertNotIn("Доступно скачиваний", self.bot.edit_message_text.await_args.kwargs["text"])

    async def test_premium_processes_full_playlist_and_keeps_free_quota(self):
        self.pages.return_value = payload(7)
        job = await self.message()
        with patch.object(self.service.store, "active", return_value={"charge": "test"}):
            await self.select(job, "v720")
        self.assertEqual(self.bot.send_video.await_count, 7)
        self.assertTrue(job.playlist.finished)
        self.assertEqual(self.service.store.balance(USER).remaining, 5)

    async def test_failed_telegram_upload_retries_only_pending_position(self):
        self.pages.return_value = payload(2)
        job = await self.message()
        error = TelegramNetworkError(method=SendVideo(chat_id=USER, video="x"), message="test")
        self.bot.send_video.side_effect = [None, error, None]
        await self.select(job, "v360")
        self.assertEqual(job.playlist.cursor, 1)
        self.assertEqual(self.service.store.balance(USER).used, 1)
        await self.select(job, "resume")
        self.assertEqual(
            [x.args[0] for x in self.inspect.await_args_list],
            [WATCH + IDS[0], WATCH + IDS[1], WATCH + IDS[1]],
        )
        self.assertEqual(self.service.store.balance(USER).used, 2)

    async def test_denied_source_never_shows_success_or_charges(self):
        job = await self.message()
        self.download.side_effect = explain(ToolError("HTTP Error 403: Forbidden"))
        await self.select(job, "v720")
        self.assertEqual(self.service.store.balance(USER).used, 0)
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("HTTP 403", text)
        self.assertNotIn("100%", text)
