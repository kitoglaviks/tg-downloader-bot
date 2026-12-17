"""Public search and private quota checks with Telegram-shaped inline updates."""

import asyncio
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import AnswerInlineQuery, EditMessageMedia, SendAudio
from aiogram.types import InlineQueryResultCachedAudio, InputMediaAudio

from videobot import media
from videobot.__main__ import cache_channel
from videobot.i18n import t
from videobot.media import Choice, MediaError, Output
from videobot.process import run
from videobot.store import AUDIO_TTL, Store

from .test_access import ADMIN, TelegramFixture
from .test_bot import CLIP, USER, message_data
from .test_search import TRACKS

CHANNEL = -1001234567890


class StorageTests(unittest.TestCase):
    def test_channel(self):
        self.assertIsNone(cache_channel("  "))
        self.assertEqual(cache_channel(" -1001234567890 "), CHANNEL)
        for value in ("123456", "@public", "-5", "--100123", "-100", "-10012345x"):
            with self.assertRaises(SystemExit):
                cache_channel(value)

    def test_reuse_expiry_and_limit(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "db")
            now = 1700000000
            store = Store(path, clock=lambda: now)
            with patch("videobot.store.AUDIO_CAP", 2):
                for i in range(3):
                    store.cache_audio(bytes([i]), str(i))
            self.assertIsNone(store.audio_file(bytes([0])))
            store.close()
            store = Store(path, clock=lambda: now)
            self.addCleanup(store.close)
            self.assertEqual(store.audio_file(bytes([2])), "2")
            now += AUDIO_TTL
            self.assertIsNone(store.audio_file(bytes([2])))
            store.clean()
            self.assertFalse(store.db.execute("SELECT * FROM inline_audio").fetchall())


class AudioFormatTests(unittest.IsolatedAsyncioTestCase):
    def test_maximum_bitrate_within_upload_limit(self):
        with patch.object(media, "UPLOAD_LIMIT", 49000000):
            for seconds, bitrate in [(200, 320), (1300, 192), (2100, 128)]:
                self.assertEqual(
                    media.best_audio_choice(replace(CLIP, duration=seconds)), Choice("a", bitrate)
                )
            with self.assertRaises(MediaError):
                media.best_audio_choice(replace(CLIP, duration=3600))
            with self.assertRaises(MediaError):
                media.best_audio_choice(replace(CLIP, has_audio=False))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_real_aac_mp3_and_opus(self):
        def ff(*args):
            return ["ffmpeg", "-v", "error", "-nostdin", *args]

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for codec, ext, want in (
                ("aac", "m4a", "aac"),
                ("libmp3lame", "mp3", "mp3"),
                ("libopus", "webm", "mp3"),
            ):
                with self.subTest(codec=codec):
                    src = d / ("input." + ext)
                    await run(
                        ff(
                            "-f",
                            "lavfi",
                            "-i",
                            "sine=frequency=450:duration=1.5",
                            "-c:a",
                            codec,
                            str(src),
                        ),
                        d,
                        10,
                    )
                    output = await media.inline_audio_file(src)
                    result = await media.probe(output.path)
                    self.assertIsNone(result.video)
                    self.assertEqual(result.audio["codec_name"], want)
                    if codec == "libopus":
                        self.assertEqual(int(result.audio["bit_rate"]), 320000)
                    else:

                        async def payload(path):
                            return await run(
                                ff("-i", str(path), "-map", "0:a:0", "-c:a", "copy", "-f", "hash", "-"),
                                d,
                                10,
                            )

                        self.assertEqual(await payload(src), await payload(output.path))


class InlineTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.audio = self.svc.audio
        self.audio.cache_chat = CHANNEL
        self.bot.answer_inline_query = AsyncMock()
        self.bot.edit_message_media = AsyncMock(return_value=True)
        self.bot.delete_message = AsyncMock(return_value=True)
        self.bot.send_audio = AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="file-id"), message_id=87)
        )
        self.enterContext(patch("videobot.search_ui.TYPING_DELAY", 0))
        self.load = self.enterContext(patch.object(self.svc.search, "_request", return_value=TRACKS))
        self.inspect = self.enterContext(
            patch.object(media, "inspect_link", side_effect=lambda url, folder: replace(CLIP, url=url))
        )
        self.download = self.enterContext(
            patch.object(media, "download", return_value=Path("download.webm"))
        )
        self.encode = self.enterContext(
            patch.object(media, "inline_audio_file", return_value=Output(Path("result.mp3"), 27))
        )

    async def search(self, user=USER, query="music Mozart"):
        await self.feed(
            inline_query={
                "from": message_data(user)["from"],
                "id": "inline",
                "offset": "",
                "query": query,
                "chat_type": "group",
            }
        )
        return self.bot.answer_inline_query.await_args.kwargs

    async def choose(self, result, user=USER, message="inline-id"):
        await self.feed(
            chosen_inline_result={
                "from": message_data(user)["from"],
                "result_id": result.id,
                "query": "ignored",
                "inline_message_id": message,
            }
        )

    async def manual(self, result, user=USER):
        await self.feed(
            callback_query={
                "from": message_data(user)["from"],
                "inline_message_id": "inline-id",
                "id": "cb",
                "chat_instance": "a",
                "data": result.id,
            }
        )

    async def complete(self, user=USER):
        if job := self.audio.active.get(user):
            await job
        await asyncio.sleep(0)

    async def test_first_selection_replaces_message_with_player(self):
        reply = await self.search()
        self.assertEqual(reply["cache_time"], 0)
        self.assertTrue(reply["is_personal"])
        selected = reply["results"][2]
        self.assertEqual(selected.description, "Artist · 3:15")
        self.assertNotIn("http", selected.input_message_content.message_text)
        button = selected.reply_markup.inline_keyboard[0][0]
        self.assertIsNone(button.url)
        self.assertEqual(button.callback_data, selected.id)
        self.inspect.assert_not_awaited()
        self.assertFalse(self.svc.jobs)
        self.assertEqual(self.s.balance(USER).used, 0)
        await self.choose(selected)
        await self.complete()
        self.assertEqual(self.inspect.await_args.args[0], TRACKS[2].url)
        self.assertEqual(self.download.await_args.args[1], Choice("a", 320))
        sent = self.bot.send_audio.await_args.kwargs
        self.assertEqual(sent["chat_id"], CHANNEL)
        self.assertEqual(sent["performer"], "Artist")
        self.assertTrue(sent["disable_notification"])
        edit = self.bot.edit_message_media.await_args.kwargs
        self.assertEqual(edit["inline_message_id"], "inline-id")
        self.assertIsInstance(edit["media"], InputMediaAudio)
        self.assertEqual(edit["media"].media, "file-id")
        self.assertIsNone(edit["reply_markup"])
        self.assertEqual(self.s.balance(USER).used, 1)
        self.bot.delete_message.assert_awaited_once_with(chat_id=CHANNEL, message_id=87)
        self.bot.send_message.assert_not_called()
        await self.choose(selected)
        await self.manual(selected)
        self.assertEqual(self.s.balance(USER).used, 1)
        self.bot.edit_message_media.assert_awaited_once()

    async def test_metered_hit_is_rechecked_and_native_for_admin(self):
        key = self.audio.key(TRACKS[0])
        self.s.cache_audio(key, "warm")
        result = (await self.search(USER, "Mozart"))["results"][0]
        await self.choose(result)
        await self.complete()
        self.assertEqual(self.bot.edit_message_media.await_args.kwargs["media"].media, "warm")
        self.assertEqual(self.s.balance(USER).used, 1)
        admin = (await self.search(ADMIN))["results"][0]
        self.assertIsInstance(admin, InlineQueryResultCachedAudio)
        self.assertEqual(admin.audio_file_id, "warm")
        self.assertIsNone(admin.input_message_content)
        await self.choose(admin, ADMIN, None)
        self.inspect.assert_not_awaited()
        self.bot.send_audio.assert_not_awaited()
        self.bot.edit_message_media.assert_awaited_once()
        self.assertEqual(self.s.balance(ADMIN).used, 0)

    async def test_manual_fallback_same_sender_only_and_no_duplicate(self):
        selected = (await self.search())["results"][0]
        await self.manual(selected, USER + 1)
        self.inspect.assert_not_awaited()
        await self.choose(selected, USER, None)
        self.inspect.assert_not_awaited()
        await self.manual(selected)
        await self.choose(selected)
        await self.complete()
        self.bot.edit_message_media.assert_awaited_once()
        self.assertEqual(self.s.balance(USER).used, 1)
        self.assertEqual(self.s.balance(USER + 1).used, 0)

    async def test_quota_between_typing_and_selection(self):
        selected = (await self.search())["results"][0]
        self.s.db.execute("INSERT INTO daily(day,uid,used) VALUES (?,?,5)", (self.s.day(), USER))
        await self.choose(selected)
        self.inspect.assert_not_awaited()
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["text"], t("inline.limit"))
        reply = await self.search()
        self.assertFalse(reply["results"])
        self.assertEqual(reply["button"].start_parameter, "limits")
        self.assertEqual(self.s.balance(USER).used, 5)

    async def test_concurrent_users_share_one_upload(self):
        one = (await self.search())["results"][0]
        two = (await self.search(USER + 1))["results"][0]
        start, release = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            start.set()
            await release.wait()
            return CLIP

        self.inspect.side_effect = hold
        await self.choose(one)
        await asyncio.wait_for(start.wait(), 1)
        await self.choose(two, USER + 1, "second-id")
        await self.msg("/music another song")
        self.assertNotIn(USER, self.svc.jobs)
        release.set()
        await asyncio.gather(self.complete(), self.complete(USER + 1))
        self.bot.send_audio.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_media.await_count, 2)
        self.assertEqual(self.s.balance(USER).used, 1)
        self.assertEqual(self.s.balance(USER + 1).used, 1)

    async def test_private_staging_and_failed_edit_no_charge(self):
        self.audio.cache_chat = None
        selected = (await self.search())["results"][0]
        self.bot.edit_message_media.side_effect = TelegramBadRequest(
            method=EditMessageMedia(media=InputMediaAudio(media="id")), message="not found"
        )
        with self.assertLogs("videobot.inline_audio", level="WARNING"):
            await self.choose(selected)
            await self.complete()
        self.assertEqual(self.bot.send_audio.await_args.kwargs["chat_id"], USER)
        self.bot.delete_message.assert_awaited_once_with(chat_id=USER, message_id=87)
        self.assertIsNone(self.s.audio_file(self.audio.key(TRACKS[0])))
        self.assertEqual(self.s.balance(USER).used, 0)

    async def test_private_upload_needs_start(self):
        self.audio.cache_chat = None
        self.bot.send_audio.side_effect = TelegramForbiddenError(
            method=SendAudio(chat_id=USER, audio="id"), message="bot can't initiate conversation"
        )
        await self.choose((await self.search())["results"][0])
        await self.complete()
        self.assertIn("/start", self.bot.edit_message_text.await_args.kwargs["text"])
        self.bot.edit_message_media.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(self.s.balance(USER).used, 0)

    async def test_invalid_cached_id_recovers_without_double_charge(self):
        key = self.audio.key(TRACKS[0])
        self.s.cache_audio(key, "expired")
        self.bot.edit_message_media.side_effect = [
            TelegramBadRequest(
                method=EditMessageMedia(media=InputMediaAudio(media="expired")),
                message="wrong file identifier",
            ),
            True,
        ]
        await self.choose((await self.search())["results"][0])
        await self.complete()
        self.assertEqual(self.s.audio_file(key), "file-id")
        self.assertEqual(self.bot.edit_message_media.await_count, 2)
        self.assertEqual(self.s.balance(USER).used, 1)

    async def test_expired_native_results_do_not_break_search(self):
        key = self.audio.key(TRACKS[0])
        self.s.cache_audio(key, "expired")
        self.bot.answer_inline_query.side_effect = [
            TelegramBadRequest(
                method=AnswerInlineQuery(inline_query_id="test", results=[]), message="invalid file_id"
            ),
            True,
        ]
        reply = await self.search(ADMIN)
        self.assertEqual(self.bot.answer_inline_query.await_count, 2)
        self.assertIsNone(self.s.audio_file(key))
        self.assertEqual(reply["results"][0].type, "article")

    async def test_cancel_during_fetch(self):
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        self.inspect.side_effect = wait
        await self.choose((await self.search())["results"][0])
        await asyncio.wait_for(started.wait(), 1)
        await self.msg("/cancel")
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["text"], t("inline.cancelled"))
        self.assertEqual(self.s.balance(USER).used, 0)
        self.bot.send_audio.assert_not_awaited()
        self.assertFalse(self.audio.active)
