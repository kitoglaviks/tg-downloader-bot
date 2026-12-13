"""Offline regression tests for TikTok shares that point at /photo/ instead of /video/."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from aiogram.types import InputMediaDocument, InputMediaPhoto

from videobot import tiktok
from videobot.bot import Job, VideoBot, keyboard, menu_text
from videobot.links import video_url
from videobot.media import Choice, MediaError, download, download_photos, inspect_link
from videobot.process import ToolError

SHORT = "https://vt.tiktok.com/ZSGrdkhqP/"
PHOTO = "https://www.tiktok.com/@demo/photo/7718096608088411412"
VIDEO = PHOTO.replace("/photo/", "/video/")
CDN = "https://p16-common-sign.tiktokcdn-eu.com/"
SOUND = "https://v45.tiktokcdn-eu.com/sound?sig=private-test-value"
JPEG = b"\xff\xd8\xff"
HTML = b'<script type="application/json" id="__UNIVERSAL_DATA_FOR_REHYDRATION__">%s</script>'


def page(n=1, **overrides):
    item = {
        "id": PHOTO.rsplit("/", 1)[1],
        "desc": "Лето",
        "music": {"playUrl": SOUND, "duration": 14},
        "imagePost": {
            "images": [
                {"imageURL": {"urlList": [CDN + str(i), CDN + str(i) + "-mirror"]}} for i in range(n)
            ]
        },
        **overrides,
    }
    detail = {"itemInfo": {"itemStruct": item}, "statusCode": 0}
    return HTML % json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}}).encode()


class ShareTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.get = self.enterContext(patch("videobot.tiktok._get", new_callable=AsyncMock))
        self.run = self.enterContext(patch("videobot.media.run", new_callable=AsyncMock))

    async def test_short_photo_post_separate_files(self):
        url = video_url("Смотри " + SHORT + "?_r=1\u200b")
        self.get.side_effect = [PHOTO + "?tracking=1", page(), JPEG + b"img", b"ID3music"]
        clip = await inspect_link(url, self.folder)
        self.assertEqual(clip.url, PHOTO)
        self.assertEqual(clip.title, "Лето")
        self.assertEqual([x.code for x in clip.choices()], ["p1", "a128", "a192", "a320"])
        self.assertNotIn("MP4", menu_text(clip))
        self.assertNotIn("private-test-value", repr(clip))
        grid = keyboard("key", clip.choices()).inline_keyboard
        self.assertIn("Скачать фото", grid[0][0].text)
        self.assertEqual(grid[0][0].callback_data, "key:p1")
        self.assertEqual(grid[1][0].callback_data, "key:a128")
        files = await download_photos(clip, Choice("p", 1), self.folder)
        self.assertEqual([p.read_bytes() for p in files], [JPEG + b"img"])
        self.assertEqual([c.args[1] for c in self.get.await_args_list], [SHORT, VIDEO, CDN + "0"])
        audio = await download(clip, Choice("a", 192), self.folder)
        self.assertEqual(audio.read_bytes(), b"ID3music")
        self.assertEqual(self.get.await_args.args[1], SOUND)
        self.assertEqual(self.get.await_count, 4)
        self.run.assert_not_awaited()

    async def test_sound_only_request_skips_photos(self):
        self.get.side_effect = [page(n=10), b"\x00\x00\x00\x18ftypM4A "]
        clip = await inspect_link(PHOTO, self.folder)
        path = await download(clip, Choice("a", 128), self.folder)
        self.assertEqual(path.suffix, ".m4a")
        self.assertEqual([c.args[1] for c in self.get.await_args_list], [VIDEO, SOUND])
        self.assertEqual(list(self.folder.iterdir()), [path])

    async def test_silent_and_private_sound(self):
        for music in ({}, {"playUrl": SOUND, "private": True}, {"playUrl": "https://other.invalid/x"}):
            self.get.return_value = page(music=music)
            clip = await inspect_link(PHOTO, self.folder)
            self.assertEqual(clip.choices(), [Choice("p", 1)])
            with self.assertRaises(MediaError):
                await download(clip, Choice("a", 192), self.folder)

    async def test_rejects_mismatched_hidden_or_malformed_posts(self):
        for body in (
            page(privateItem=True),
            page(forFriend=True),
            page(id=12345),
            page(n=41),
            page(imagePost={"images": [{"imageURL": {"urlList": ["file:///tmp/x"]}}]}),
            HTML % b"{invalid",
        ):
            with self.assertRaises(MediaError):
                tiktok.parse_post(body, VIDEO)

    async def test_rejects_wrong_redirects_and_loops(self):
        for dest in (
            SHORT,
            "http://www.tiktok.com/@demo/photo/123456",
            "https://127.0.0.1/x",
            "https://other.invalid/?url=" + PHOTO,
            "https://www.tiktok.com:8000/@demo/photo/123456",
            "https://user@www.tiktok.com/@demo/video/123456",
            "https://www.tiktok.com/@demo",
            "https://www.tiktok.com.invalid/@demo/video/123456",
        ):
            self.get.reset_mock()
            self.get.return_value = dest
            with self.assertRaisesRegex(MediaError, "полный адрес"):
                await inspect_link(SHORT, self.folder)
            self.get.assert_awaited_once()
        self.run.assert_not_awaited()

    async def test_short_get_without_location_tries_head(self):
        self.get.side_effect = [b"", PHOTO, page()]
        clip = await inspect_link(SHORT, self.folder)
        self.assertTrue(clip.post)
        self.assertTrue(self.get.await_args_list[1].kwargs["head"])

    async def test_ordinary_video_and_redirect_chain(self):
        self.get.side_effect = [
            "https://www.tiktok.com/t/abcd1234/?r=1",
            "/@demo/video/7718096608088411412?x=5",
        ]
        self.run.return_value = b'{"formats":[{"vcodec":"h264","width":720,"height":1280}]}'
        clip = await inspect_link("https://vm.tiktok.com/Abcd12/", self.folder)
        self.assertEqual(clip.url, VIDEO)
        self.assertEqual(self.run.await_args.args[0][-1], VIDEO)
        self.assertEqual(clip.choices()[0], Choice("v", 720))
        await inspect_link(VIDEO, self.folder)
        self.assertEqual(self.get.await_count, 2)
        self.assertEqual(video_url("m.tiktok.com/@demo/photo/7718096608088411412?x=y"), PHOTO)
        self.assertEqual(
            video_url("m.tiktok.com/v/123456789.html"), "https://www.tiktok.com/share/video/123456789"
        )

    async def test_video_alias_audio_only_and_missing_format(self):
        self.run.side_effect = [
            b'{"formats":[{"vcodec":"none"}]}',
            ToolError("Requested format is not available"),
        ]
        self.get.return_value = page()
        for _ in range(2):
            clip = await inspect_link(VIDEO, self.folder)
            self.assertEqual(clip.choices()[0].kind, "p")

    async def test_outside_cdn_is_not_followed(self):
        self.get.side_effect = [
            page(),
            "https://127.0.0.1/secret",
            "https://tiktokcdn.com.other.invalid/x",
        ]
        clip = await inspect_link(PHOTO, self.folder)
        with self.assertRaises(MediaError):
            await download_photos(clip, Choice("p", 1), self.folder)
        self.assertEqual(
            [c.args[1] for c in self.get.await_args_list], [VIDEO, CDN + "0", CDN + "0-mirror"]
        )
        self.assertFalse(list(self.folder.iterdir()))

    async def test_album_order_with_mirror_and_quota(self):
        async def fetch(client, url, limit, **kwargs):
            if url == VIDEO:
                return page(n=12)
            if url == CDN + "0":
                return b"not an image"
            if url == CDN + "0-mirror":
                await asyncio.sleep(0.01)
                return JPEG + b"0"
            return JPEG + url.rsplit("/", 1)[1].encode()

        self.get.side_effect = fetch
        bot = AsyncMock()
        service = VideoBot(bot, set())
        self.addAsyncCleanup(service.close)
        job = Job(17, SHORT, message_id=1, clip=await inspect_link(PHOTO, self.folder))
        groups = []

        async def album(uid, media, **kwargs):
            self.assertEqual(uid, 17)
            self.assertTrue(all(isinstance(item, InputMediaPhoto) for item in media))
            groups.append([int(Path(item.media.path).read_bytes()[3:]) for item in media])

        bot.send_media_group.side_effect = album
        with patch("videobot.bot.convert", new_callable=AsyncMock) as convert:
            await service.process(job, Choice("p", 12))
            convert.assert_not_awaited()
        self.assertEqual(groups, [list(range(10)), [10, 11]])
        bot.send_audio.assert_not_called()
        bot.send_video.assert_not_called()
        if hasattr(service, "store"):
            self.assertEqual(service.store.balance(17).remaining, 4)
            self.get.side_effect = MediaError("ошибка")
            await service.process(job, Choice("p", 12))
            self.assertEqual(service.store.balance(17).remaining, 4)

    async def test_single_photo_and_formats_sent_as_files(self):
        bot = AsyncMock()
        service = VideoBot(bot, set())
        self.addAsyncCleanup(service.close)
        await service.send_photos(17, [self.folder / "one.jpg"])
        bot.send_photo.assert_awaited_once()
        bot.send_photo.side_effect = TelegramBadRequest(
            method=SendPhoto(chat_id=17, photo="test"), message="PHOTO_INVALID_DIMENSIONS"
        )
        await service.send_photos(17, [self.folder / "wide.png"])
        bot.send_document.assert_awaited_once()
        await service.send_photos(17, [self.folder / "one.webp", self.folder / "two.webp"])
        group = bot.send_media_group.await_args.kwargs["media"]
        self.assertTrue(all(isinstance(item, InputMediaDocument) for item in group))
        bot.send_video.assert_not_called()


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_redirect_and_body_limit(self):
        client = MagicMock()
        response = client.get.return_value.__aenter__.return_value
        response.status = 301
        response.headers = {"Location": PHOTO}
        self.assertEqual(await tiktok._get(client, SHORT, 0), PHOTO)
        self.assertFalse(client.get.call_args.kwargs["allow_redirects"])
        response.status = 200

        async def chunks():
            yield b"1234"
            yield b"5"

        response.content = MagicMock()
        response.content.iter_chunked.return_value = chunks()
        with self.assertRaisesRegex(MediaError, "большой"):
            await tiktok._get(client, PHOTO, 4)
        response.status = 429
        with self.assertRaisesRegex(MediaError, "ограничил"):
            await tiktok._get(client, SHORT, 0)
