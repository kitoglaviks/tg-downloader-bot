import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot

from videobot.__main__ import allowed_users
from videobot.bot import BAD_LINK, BUSY, DENIED, EXPIRED, MENU_LIFETIME, VideoBot
from videobot.media import Clip, MediaError, Output

USER = 12345
URL = "https://www.youtube.com/watch?v=Abc123DE_f-"
CLIP = Clip(URL, "Проба <&>", 27, (360, 720, 1080), True)


def message_data(user=USER, text=URL):
    return {
        "message_id": 15,
        "date": 1700000000,
        "text": text,
        "chat": {"id": user, "type": "private"},
        "from": {"id": user, "is_bot": False, "first_name": "Анна"},
    }


class BotTests(unittest.IsolatedAsyncioTestCase):
    """Pass real Telegram-shaped updates through aiogram, mocking just I/O."""

    async def asyncSetUp(self):
        self.bot = Bot(token="1111111111:offline-test")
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
            setattr(self.bot, method, AsyncMock(return_value=SimpleNamespace(message_id=15)))
        self.inspect = self.enterContext(patch("videobot.bot.inspect_link", new_callable=AsyncMock))
        self.inspect.return_value = CLIP

    async def message(self, text=URL):
        await self.dp.feed_raw_update(self.bot, {"update_id": 1, "message": message_data(text=text)})

    async def callback(self, key, value, user=USER):
        msg = message_data(user)
        msg["from"] = {"id": self.bot.id, "is_bot": True, "first_name": "Bot"}
        await self.dp.feed_raw_update(
            self.bot,
            {
                "update_id": 2,
                "callback_query": {
                    "id": "cb123",
                    "from": message_data(user)["from"],
                    "chat_instance": "abc",
                    "message": msg,
                    "data": f"{key}:{value}",
                },
            },
        )

    async def open_menu(self):
        await self.message()
        job = self.service.jobs[USER]
        await job.task
        self.assertIsNotNone(job.clip)
        markup = self.bot.edit_message_text.call_args.kwargs["reply_markup"]
        callbacks = {item.callback_data for row in markup.inline_keyboard for item in row}
        self.assertEqual(
            callbacks,
            {
                f"{job.key}:{c}"
                for c in ["v1080", "v720", "v480", "v360", "a128", "a192", "a320", "cancel"]
            },
        )
        return job

    async def test_start_and_allowlist(self):
        self.assertEqual(allowed_users(" 123, 345 "), {123, 345})
        self.assertEqual(allowed_users(""), set())
        with self.assertRaises(SystemExit):
            allowed_users("invalid")
        await self.message("/start")
        self.assertIn("MP3", self.bot.send_message.call_args.args[1])
        await self.message("https://unknown.example/img")
        self.bot.send_message.assert_awaited_with(USER, BAD_LINK)
        self.service.allowed = {999}
        await self.message()
        self.bot.send_message.assert_awaited_with(USER, DENIED)
        await self.message("/id")
        self.assertIn(str(USER), self.bot.send_message.call_args.args[1])
        self.inspect.assert_not_awaited()

    async def test_reject_invalid_or_old_button(self):
        job = await self.open_menu()
        for key, option, user in [
            (job.key, "v720", 456),
            (job.key, "v999", USER),
            ("wrong", "a192", USER),
        ]:
            await self.callback(key, option, user)
            self.bot.answer_callback_query.assert_awaited_with("cb123", text=EXPIRED, show_alert=True)
        job.updated -= MENU_LIFETIME + 1
        await self.callback(job.key, "v720")
        self.assertNotIn(USER, self.service.jobs)
        self.bot.answer_callback_query.assert_awaited_with("cb123", text=EXPIRED, show_alert=True)

    async def test_both_uploads_and_cleanup(self):
        folders = []

        async def fetch(clip, choice, folder):
            folders.append(folder)
            source = folder / "demo.mp4"
            source.touch()
            return source

        async def encode(source, choice):
            target = source.with_suffix(".mp3" if choice.kind == "a" else ".mp4")
            target.write_bytes(b"test")
            return Output(target, 27, 1280, 720)

        async def check_upload(uid, **kwargs):
            self.assertEqual(uid, USER)
            file = kwargs.get("video") or kwargs["audio"]
            self.assertEqual(Path(file.path).read_bytes(), b"test")
            self.assertEqual(kwargs["duration"], 27)

        self.bot.send_video.side_effect = check_upload
        self.bot.send_audio.side_effect = check_upload
        with (
            patch("videobot.bot.download", side_effect=fetch),
            patch("videobot.bot.convert", side_effect=encode),
        ):
            job = await self.open_menu()
            await self.callback(job.key, "v720")
            await job.task
            self.bot.send_video.assert_awaited_once()
            self.assertIn("1280×720", self.bot.send_video.call_args.kwargs["caption"])
            self.assertTrue(self.bot.send_video.call_args.kwargs["supports_streaming"])
            await self.callback(job.key, "more")
            await self.callback(job.key, "a192")
            await job.task
            self.bot.send_audio.assert_awaited_once()
            self.assertTrue(self.bot.send_audio.call_args.kwargs["audio"].filename.endswith(".mp3"))
        self.assertEqual(len(folders), 2)
        self.assertTrue(all(not path.exists() for path in folders))

    async def test_failed_download_allows_retry(self):
        job = await self.open_menu()
        with patch("videobot.bot.download", side_effect=MediaError("Слишком большой файл")):
            await self.callback(job.key, "v1080")
            await job.task
        last = self.bot.edit_message_text.call_args.kwargs
        self.assertIn("Слишком большой", last["text"])
        self.assertTrue(last["reply_markup"].inline_keyboard)
        self.assertFalse(job.busy)

    async def test_cancel_and_duplicate(self):
        started = asyncio.Event()
        waiting = asyncio.Event()

        async def delay(*_):
            started.set()
            await waiting.wait()

        job = await self.open_menu()
        with patch("videobot.bot.download", side_effect=delay) as fetch:
            await self.callback(job.key, "v1080")
            await asyncio.wait_for(started.wait(), 2)
            await self.callback(job.key, "v1080")
            self.bot.answer_callback_query.assert_awaited_with("cb123", text=BUSY)
            await self.message("/cancel")
            self.assertTrue(job.task.cancelled())
            self.assertNotIn(USER, self.service.jobs)
            fetch.assert_awaited_once()
        self.bot.send_video.assert_not_awaited()

    async def test_repeat_formats_scoped_and_expiring(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendVideo

        from videobot.bot import Job
        from videobot.media import Choice

        async def fetch(clip, choice, folder):
            path = folder / "test.bin"
            path.write_bytes(b"fixture")
            return path

        async def encode(path, choice):
            return Output(path, 27, 1280, 720)

        video = SimpleNamespace(video=SimpleNamespace(file_id="telegram-video"))
        audio = SimpleNamespace(audio=SimpleNamespace(file_id="telegram-audio"))
        self.bot.send_video.return_value = video
        self.bot.send_audio.return_value = audio
        with (
            patch("videobot.bot.download", side_effect=fetch) as load,
            patch("videobot.bot.convert", side_effect=encode) as transcode,
        ):
            job = await self.open_menu()
            # Five deliveries are expected here. Give this user the real +3 allowance.
            store = self.service.store
            store.campaign(-10001, "partner", "Welcome")
            store.toggle_ad(True, store.settings()["revision"])
            self.assertTrue(store.grant(USER, store.settings()["revision"]))
            for code in ("v720", "a192", "v720", "a192"):
                await self.callback(job.key, code)
                await job.task
            self.assertEqual(load.await_count, 2)
            self.assertEqual(transcode.await_count, 2)
            self.assertEqual(self.bot.send_video.call_args.kwargs["video"], "telegram-video")
            self.assertEqual(self.bot.send_audio.call_args.kwargs["audio"], "telegram-audio")
            self.assertFalse(await self.service.resend(Job(USER + 1, URL), Choice("v", 720)))
            self.assertFalse(await self.service.resend(job, Choice("v", 480)))
            self.assertFalse(await self.service.resend(Job(USER, URL[:-1] + "1"), Choice("a", 192)))
            # The next copy of the exact same link reuses metadata but gets a fresh menu key.
            await self.message()
            repeated = self.service.jobs[USER]
            await repeated.task
            self.assertNotEqual(job.key, repeated.key)
            self.inspect.assert_awaited_once()
            self.assertEqual(repeated.clip, CLIP)
            bad = TelegramBadRequest(
                method=SendVideo(chat_id=USER, video="expired"),
                message="Bad Request: wrong file identifier/HTTP URL specified",
            )
            self.bot.send_video.side_effect = [bad, video]
            await self.callback(repeated.key, "v720")
            await repeated.task
            self.assertEqual(load.await_count, 3)
            self.assertEqual(transcode.await_count, 3)
            self.assertEqual(len(self.service.files), 2)
            self.assertEqual(store.balance(USER).used, 5)
            now = max(item.expires for item in self.service.files.values())
            with patch("videobot.bot.time.monotonic", return_value=now + 1):
                self.service.prune()
            self.assertEqual(len(self.service.files), 0)

    async def test_metadata_can_run_during_encoding_and_upload(self):
        from videobot.bot import Job
        from videobot.media import Choice

        entered = asyncio.Event()
        release = asyncio.Event()
        second_ready = asyncio.Event()
        started = []

        async def fetch(clip, choice, folder):
            path = folder / "demo.mp4"
            path.touch()
            if choice.value == 360:
                second_ready.set()
            return path

        async def encode(source, choice):
            started.append(choice.value)
            entered.set()
            await release.wait()
            return Output(source, 1, 1280, 720)

        self.bot.send_video.return_value = SimpleNamespace(video=SimpleNamespace(file_id="test-id"))
        with (
            patch("videobot.bot.download", side_effect=fetch),
            patch("videobot.bot.convert", side_effect=encode),
        ):
            tasks = []
            for uid, edge in [(1, 720), (2, 360)]:
                job = Job(uid, URL, message_id=15, clip=CLIP)
                self.service.jobs[uid] = job
                job.task = asyncio.create_task(self.service.process(job, Choice("v", edge)))
                tasks.append(job.task)
                await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(second_ready.wait(), 2)
            try:
                await asyncio.wait_for(self.open_menu(), 2)
                self.assertEqual(started, [720])
                self.inspect.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(*tasks)
            self.assertEqual(started, [720, 360])

    async def test_avatar_upload_offline(self):
        from videobot.avatar import install

        self.bot.set_my_profile_photo = AsyncMock(return_value=True)
        self.assertTrue(await install(self.bot))
        photo = self.bot.set_my_profile_photo.call_args.kwargs["photo"].photo
        self.assertEqual(photo.filename, "avatar.jpg")
        self.assertTrue(photo.data.startswith(b"\xff\xd8"))
        self.assertTrue(photo.data.endswith(b"\xff\xd9"))
