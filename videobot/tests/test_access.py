import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChatMember
from aiogram.types import SuccessfulPayment

from videobot import media
from videobot.bot import FileCaption, Job, SentFile, VideoBot, menu_text
from videobot.media import Choice, MediaError
from videobot.runtime import api_settings, make_bot
from videobot.store import PERIOD, Store

from .test_bot import CLIP, URL, USER, message_data

ADMIN = 9567


def receipt(payload, charge="ch1", until=1900000000, amount=90, first=True):
    return {
        "currency": "XTR",
        "total_amount": amount,
        "invoice_payload": payload,
        "telegram_payment_charge_id": charge,
        "provider_payment_charge_id": "",
        "subscription_expiration_date": until,
        "is_recurring": True,
        "is_first_recurring": first or None,
    }


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.now = 1797120000
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "db.sqlite3")
        self.s = Store(self.path, clock=lambda: self.now)
        self.addCleanup(self.s.close)
        self.s.price(90)
        self.s.contact("@support")
        self.s.sales(True, 90)

    def test_persistence_midnight_and_grant(self):
        self.s.campaign(-10001, "sponsor", "Test")
        self.s.toggle_ad(True, 1)
        for _ in range(5):
            self.s.delivered(USER, self.s.balance(USER))
        self.assertFalse(self.s.balance(USER).allowed)
        self.assertTrue(self.s.grant(USER, 2))
        self.assertFalse(self.s.grant(USER, 2))
        self.s.campaign(-10002, "another", "Test")
        self.s.toggle_ad(True, 3)
        self.assertFalse(self.s.grant(USER, 4))
        reopened = Store(self.path, clock=lambda: self.now)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.balance(USER).remaining, 5)
        self.assertEqual(reopened.settings()["channel"], -10002)
        self.now += 86400
        self.assertFalse(reopened.balance(USER).bonus)
        self.assertEqual(reopened.balance(USER).used, 0)
        self.assertTrue(reopened.grant(USER, 4))
        self.now += 32 * 86400
        reopened.clean()
        self.assertEqual(reopened.db.execute("SELECT COUNT(*) FROM daily").fetchone()[0], 0)

    def test_checkout_and_renewal(self):
        pay = self.s.invoice(USER, 90)
        for uid, currency, amount in ((USER + 1, "XTR", 90), (USER, "RUB", 90), (USER, "XTR", 1)):
            self.assertFalse(self.s.approve(uid, pay, currency, amount, "q"))
        self.assertTrue(self.s.approve(USER, pay, "XTR", 90, "q"))
        self.assertTrue(self.s.approve(USER, pay, "XTR", 90, "q"))
        self.assertFalse(self.s.approve(USER, self.s.invoice(USER, 90), "XTR", 90, "other"))
        self.assertFalse(self.s.balance(USER).premium)
        first = SuccessfulPayment(**receipt(pay, until=self.now + PERIOD))
        self.assertEqual(self.s.payment(USER + 1, first), "invalid")
        self.assertEqual(self.s.payment(USER, first), "paid")
        self.assertEqual(self.s.payment(USER, first), "duplicate")
        self.assertTrue(self.s.balance(USER).premium)
        self.assertFalse(self.s.approve(USER, pay, "XTR", 90, "another"))
        self.s.price(200)
        renewal = SuccessfulPayment(**receipt(pay, "ch2", self.now + 2 * PERIOD, first=False))
        self.assertEqual(self.s.payment(USER, renewal), "paid")
        self.assertEqual(self.s.active(USER)["first_charge"], "ch1")
        self.assertEqual(self.s.active(USER)["charge"], "ch2")
        self.assertEqual(self.s.refund_row(pay, "ch2"), "refunded")
        self.assertEqual(self.s.active(USER)["charge"], "ch1")
        self.assertEqual(self.s.payment(USER, renewal), "duplicate")
        self.now += PERIOD
        self.assertFalse(self.s.balance(USER).premium)

    def test_expired_price_and_refund_before_success(self):
        old = self.s.invoice(USER, 90)
        self.now += 901
        self.assertFalse(self.s.approve(USER, old, "XTR", 90, "q"))
        new = self.s.invoice(USER, 90)
        self.s.price(111)
        self.assertFalse(self.s.sales(True, 90))
        self.assertTrue(self.s.sales(True, 111))
        self.assertFalse(self.s.approve(USER, new, "XTR", 90, "q"))
        self.s.refund_row(new, "ch1")
        self.assertEqual(self.s.payment(USER, SuccessfulPayment(**receipt(new))), "duplicate")
        self.assertFalse(self.s.balance(USER).premium)


class TelegramFixture:
    async def asyncSetUp(self):
        self.bot = Bot("123456789:offline_only")
        self.s = Store()
        self.svc = VideoBot(self.bot, set(), admins={ADMIN}, store=self.s)
        self.dp = self.svc.dispatcher()
        self.addAsyncCleanup(self.bot.session.close)
        self.addAsyncCleanup(self.svc.close)
        for name in (
            "send_message",
            "send_video",
            "edit_message_text",
            "get_chat",
            "get_chat_member",
            "answer_callback_query",
            "create_invoice_link",
            "answer_pre_checkout_query",
            "refund_star_payment",
            "edit_user_star_subscription",
        ):
            setattr(self.bot, name, AsyncMock(return_value=SimpleNamespace(message_id=15)))
        self.bot.get_chat.return_value = SimpleNamespace(id=-10001, username="sponsor", type="channel")
        self.bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
        self.bot.create_invoice_link.return_value = "https://t.me/$test"
        self.bot.edit_user_star_subscription.return_value = True
        self.bot.refund_star_payment.return_value = True

    async def feed(self, **kwargs):
        await self.dp.feed_raw_update(self.bot, {"update_id": 123, **kwargs})

    async def msg(self, text, uid=USER):
        await self.feed(message=message_data(uid, text))

    async def cb(self, data, uid=USER):
        msg = message_data(uid)
        original = msg["from"]
        msg["from"] = {"id": self.bot.id, "is_bot": True, "first_name": "Bot"}
        await self.feed(
            callback_query=dict(
                id="id1", chat_instance="a", data=data, message=msg, **{"from": original}
            )
        )


class AccessTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def test_admin_unlimited_even_after_quota_was_exhausted(self):
        self.svc.allowed = {USER}
        self.s.db.execute("INSERT INTO daily(day,uid,used) VALUES (?,?,5)", (self.s.day(), ADMIN))
        self.assertTrue(self.s.balance(ADMIN).allowed)
        self.assertFalse(self.s.balance(ADMIN).premium)
        with patch("videobot.bot.inspect_link", return_value=CLIP):
            await self.msg(URL, ADMIN)
            job = self.svc.jobs[ADMIN]
            await job.task
        self.svc.files[(ADMIN, URL, Choice("v", 720))] = SentFile(
            "cached", FileCaption("ok", 1, "1280×720"), time.monotonic() + 999
        )
        for _ in range(10):
            await self.cb(f"{job.key}:v720", ADMIN)
            await job.task
        self.assertEqual(self.bot.send_video.await_count, 10)
        self.assertEqual(self.s.balance(ADMIN).used, 5)
        self.assertEqual(self.s.stats(), (5, 0, 0, 0))
        self.assertNotIn("Доступно скачиваний", self.bot.edit_message_text.await_args.kwargs["text"])
        for _ in range(5):
            self.s.delivered(USER, self.s.balance(USER))
        self.assertFalse(self.s.balance(USER).allowed)

    async def test_admin_has_no_ads_or_new_star_invoices(self):
        self.s.campaign(-10001, "partner", "Test")
        self.s.toggle_ad(True, 1)
        self.s.contact("@support")
        self.s.sales(True, 90)
        for command in ("/start", "/limits", "/premium"):
            await self.msg(command, ADMIN)
            text = self.bot.send_message.await_args.args[1]
            self.assertIn("без дневного лимита", text)
            self.assertNotIn("5 скачиваний", text)
            self.assertNotIn("@partner", text)
        await self.cb("plan:claim:1", ADMIN)
        await self.cb("plan:buy:90", ADMIN)
        self.bot.get_chat_member.assert_not_awaited()
        self.bot.create_invoice_link.assert_not_awaited()
        self.assertEqual(self.s.stats(), (0, 0, 0, 0))
        # A previously issued but unpaid invoice must also be rejected.
        await self.feed(
            pre_checkout_query={
                "id": "stale",
                "from": message_data(ADMIN)["from"],
                "currency": "XTR",
                "total_amount": 90,
                "invoice_payload": self.s.invoice(ADMIN, 90),
            }
        )
        self.assertFalse(self.bot.answer_pre_checkout_query.await_args.kwargs["ok"])

    async def test_admin_can_still_manage_existing_subscription(self):
        payload = self.s.invoice(ADMIN, 90)
        payment = SuccessfulPayment(**receipt(payload, until=self.s.now() + PERIOD))
        self.assertEqual(self.s.payment(ADMIN, payment), "paid")
        await self.msg("/premium", ADMIN)
        self.assertIn("Premium до", self.bot.send_message.await_args.args[1])
        self.bot.edit_user_star_subscription.assert_not_awaited()
        await self.cb("plan:stop:1", ADMIN)
        self.assertTrue(self.s.active(ADMIN)["stopped"])
        self.assertTrue(self.s.balance(ADMIN).unlimited)

    async def test_admin_permissions_and_campaign(self):
        await self.msg("/admin")
        await self.cb("adm:channel")
        self.assertNotIn(USER, self.svc.access.pending)
        self.assertTrue(self.bot.answer_callback_query.await_args.kwargs["show_alert"])
        await self.msg("/admin", ADMIN)
        await self.cb("adm:channel", ADMIN)
        self.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        await self.msg("@sponsor Description", ADMIN)
        self.assertIsNone(self.s.settings()["channel"])
        self.bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
        await self.msg("@sponsor Description", ADMIN)
        self.assertEqual(self.s.settings()["copy"], "Description")
        self.assertFalse(self.s.settings()["ads"])
        await self.cb("adm:ad:1:1", ADMIN)
        self.assertTrue(self.s.settings()["ads"])
        await self.msg("/limits")
        self.assertEqual(self.s.stats()[1], 1)
        self.bot.get_chat_member.return_value = SimpleNamespace(status="left")
        await self.cb("plan:claim:2")
        self.assertFalse(self.s.balance(USER).bonus)
        self.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        await asyncio.gather(self.cb("plan:claim:2"), self.cb("plan:claim:2"))
        self.assertEqual(self.s.balance(USER).remaining, 10)
        self.assertEqual(self.s.stats()[2], 1)
        await self.cb("adm:ad:0:2", ADMIN)
        await self.cb("plan:claim:2", USER + 1)
        self.assertFalse(self.s.balance(USER + 1).bonus)
        self.assertEqual(self.s.balance(USER).remaining, 10)

    async def test_public_limits_campaign_preview_and_receipt(self):
        for command in ("/start", "/terms"):
            await self.msg(command)
            text = self.bot.send_message.await_args.args[1]
            self.assertIn("5 скачиваний", text)
            self.assertIn("/luck", text)
            self.assertNotIn("/wheel", text)
        self.s.campaign(-10001, "sponsor", "Test")
        self.s.toggle_ad(True, 1)
        await self.cb("adm:preview", ADMIN)
        self.assertIn("ещё 5 скачиваний", self.bot.send_message.await_args.args[1])
        await self.msg("/limits")
        msg = self.bot.send_message.await_args
        self.assertIn("5 из 5", msg.args[1])
        self.assertIn("ещё 5 скачиваний", msg.args[1])
        buttons = {
            row[0].text: row[0].callback_data for row in msg.kwargs["reply_markup"].inline_keyboard
        }
        await self.cb(buttons["Проверить подписку · +5"])
        self.assertIn("+5 скачиваний", self.bot.send_message.await_args.args[1])
        await self.msg("/limits")
        self.assertIn("10 из 10", self.bot.send_message.await_args.args[1])

    async def test_failed_membership_check(self):
        self.s.campaign(-10001, "sponsor", "Test")
        self.s.toggle_ad(True, 1)
        self.bot.get_chat_member.side_effect = TelegramBadRequest(
            method=GetChatMember(chat_id=-10001, user_id=USER), message="forbidden"
        )
        await self.cb("plan:claim:2")
        self.assertFalse(self.s.balance(USER).bonus)
        self.assertIn("проверить", self.bot.send_message.await_args.args[1])

    async def test_ten_deliveries_no_bypass_and_no_spend_on_error(self):
        job = self.svc.jobs[USER] = Job(USER, URL, message_id=15, clip=CLIP)
        with patch("videobot.bot.download", side_effect=MediaError("test")):
            await self.cb(f"{job.key}:v720")
            await job.task
        self.assertEqual(self.s.balance(USER).used, 0)
        self.svc.files[(USER, URL, Choice("v", 720))] = SentFile(
            "cached", FileCaption("ok", 1, "1280×720"), time.monotonic() + 999
        )
        for _ in range(6):
            await self.cb(f"{job.key}:v720")
            await job.task
        self.assertEqual(self.bot.send_video.await_count, 5)
        self.assertEqual(self.s.balance(USER).remaining, 0)
        with patch("videobot.bot.inspect_link") as inspect:
            await self.msg(URL)
            inspect.assert_not_called()
        self.s.campaign(-10001, "sponsor", "Test")
        self.s.toggle_ad(True, 1)
        await self.cb("plan:claim:2")
        for _ in range(6):
            await self.cb(f"{job.key}:v720")
            await job.task
        self.assertEqual(self.bot.send_video.await_count, 10)
        self.assertEqual(self.s.balance(USER).remaining, 0)
        payload = self.s.invoice(USER, 90)
        await self.feed(
            message={
                **message_data(),
                "successful_payment": receipt(payload, until=self.s.now() + PERIOD),
            }
        )
        await self.cb(f"{job.key}:v720")
        await job.task
        self.assertEqual(self.bot.send_video.await_count, 11)
        self.assertEqual(self.s.balance(USER).used, 10)

    async def test_stars_flow_and_cancel(self):
        await self.cb("adm:price", ADMIN)
        await self.msg("90", ADMIN)
        await self.cb("adm:sales:1:90", ADMIN)
        self.assertFalse(self.s.settings()["sales"])
        await self.cb("adm:contact", ADMIN)
        await self.msg("@support", ADMIN)
        await self.cb("adm:sales:1:90", ADMIN)
        self.assertTrue(self.s.settings()["sales"])
        await self.msg("/premium")
        await self.cb("plan:buy:90")
        args = self.bot.create_invoice_link.await_args.kwargs
        self.assertEqual(
            (args["currency"], args["subscription_period"], args["prices"][0].amount),
            ("XTR", 2592000, 90),
        )
        payload = args["payload"]
        for uid in (USER + 1, USER):
            await self.feed(
                pre_checkout_query={
                    "id": str(uid),
                    "from": message_data(uid)["from"],
                    "currency": "XTR",
                    "total_amount": 90,
                    "invoice_payload": payload,
                }
            )
            self.assertEqual(self.bot.answer_pre_checkout_query.await_args.kwargs["ok"], uid == USER)
        self.assertFalse(self.s.balance(USER).premium)
        payment = receipt(payload, until=self.s.now() + PERIOD)
        for _ in range(2):
            await self.feed(message={**message_data(), "successful_payment": payment})
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM charges").fetchone()[0], 1)
        self.assertTrue(self.s.balance(USER).premium)
        await self.cb("plan:stop:1")
        self.bot.edit_user_star_subscription.assert_awaited_once_with(
            user_id=USER, telegram_payment_charge_id="ch1", is_canceled=True
        )
        self.assertTrue(self.s.active(USER)["stopped"])
        await self.cb("adm:refund:1", USER)
        self.bot.refund_star_payment.assert_not_awaited()
        await self.msg("/refund 1", ADMIN)
        self.bot.refund_star_payment.assert_not_awaited()
        await self.cb("adm:refund:1", ADMIN)
        self.bot.refund_star_payment.assert_awaited_once()
        self.assertFalse(self.s.balance(USER).premium)
        await self.feed(message={**message_data(), "refunded_payment": payment})
        await self.feed(message={**message_data(), "successful_payment": payment})
        self.assertFalse(self.s.balance(USER).premium)

    async def test_local_api_limits(self):
        with (
            patch.dict(os.environ, {"BOT_API_BASE": "", "UPLOAD_LIMIT_MB": "2000"}),
            self.assertRaises(SystemExit),
        ):
            api_settings()
        with patch.dict(
            os.environ, {"BOT_API_BASE": "http://api.internal:8081", "UPLOAD_LIMIT_MB": "2000"}
        ):
            self.assertEqual(api_settings(), ("http://api.internal:8081", 2000))
            async with make_bot("123456789:offline_test") as bot:
                self.assertIn("api.internal:8081", bot.session.api.api_url("TOKEN", "getMe"))
        try:
            media.configure_limits(2000)
            self.assertIn("2000 МБ", menu_text(CLIP))
            self.assertGreaterEqual(media.SOURCE_LIMIT, 2_000_000_000)
            self.assertTrue(media.fits_audio(320, 3600))
        finally:
            media.configure_limits(49)
        self.assertFalse(media.fits_audio(320, 3600))

    async def test_polling_saves_charge_before_dispatch(self):
        from aiogram.methods import GetUpdates
        from aiogram.types import Update

        payload = self.s.invoice(USER, 90)
        event = Update.model_validate(
            {
                "update_id": 88,
                "message": {
                    **message_data(),
                    "successful_payment": receipt(payload, until=self.s.now() + PERIOD),
                },
            }
        )
        self.bot.session.middleware.register(self.svc.access.persist_receipts)
        with patch.object(self.bot.session, "make_request", new=AsyncMock(return_value=[event])):
            results = await self.bot(GetUpdates(timeout=1))
        self.assertTrue(self.s.balance(USER).premium)
        self.bot.send_message.assert_not_awaited()
        await self.dp.feed_update(self.bot, results[0])
        self.assertIn("Оплата №1", self.bot.send_message.await_args.args[1])
        await self.dp.feed_update(self.bot, results[0])
        self.bot.send_message.assert_awaited_once()

    async def test_large_multipart_to_local_server(self):
        # Only the transport is under test. Stream a sparse 51 MB fixture and discard each chunk.
        from aiohttp import web

        from videobot.media import Output

        received = []

        async def handler(request):
            reader = await request.multipart()
            attachment = None
            async for field in reader:
                if field.name == "video":
                    attachment = (await field.text()).removeprefix("attach://")
                    continue
                if field.name != attachment or not field.filename:
                    await field.release()
                    continue
                count = 0
                while chunk := await field.read_chunk(65536):
                    count += len(chunk)
                received.append(count)
            msg = message_data()
            msg["video"] = {
                "file_id": "local",
                "file_unique_id": "unique",
                "width": 1280,
                "height": 720,
                "duration": 2,
            }
            return web.json_response({"ok": True, "result": msg})

        app = web.Application()
        app.router.add_post("/bot123456789:offline_only/sendVideo", handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        server = web.TCPSite(runner, "127.0.0.1", 0)
        await server.start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"BOT_API_BASE": base, "UPLOAD_LIMIT_MB": "2000"}),
        ):
            path = Path(folder) / "transport.mp4"
            with path.open("wb") as file:
                file.truncate(51_000_000)
            async with make_bot("123456789:offline_only") as bot:
                svc = VideoBot(bot, set())
                try:
                    await svc.upload(USER, CLIP, Choice("v", 720), Output(path, 2, 1280, 720))
                    self.assertEqual(received, [51_000_000])
                    self.assertEqual(next(iter(svc.files.values())).file_id, "local")
                finally:
                    await svc.close()
