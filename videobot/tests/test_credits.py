"""One-off purchases, persistence, delivery priority and refunds without live Stars."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram.methods import GetUpdates
from aiogram.types import SuccessfulPayment, Update

from videobot.bot import FileCaption, Job, SentFile
from videobot.media import Choice, MediaError
from videobot.store import Store

from .test_access import ADMIN, TelegramFixture, receipt
from .test_bot import CLIP, URL, USER, message_data


def purchase(payload, charge="one"):
    return SuccessfulPayment(
        invoice_payload=payload,
        currency="XTR",
        total_amount=1,
        telegram_payment_charge_id=charge,
        provider_payment_charge_id="",
    )


def buy(s, uid=USER, charge="one"):
    payload = s.download_invoice(uid)
    if not payload or not s.approve(uid, payload, "XTR", 1, "q_" + charge):
        raise AssertionError("checkout failed")
    if s.payment(uid, purchase(payload, charge)) != "download":
        raise AssertionError("credit not granted")
    return payload


class CreditTests(unittest.TestCase):
    def setUp(self):
        self.now = 1797100000
        self.path = str(Path(self.enterContext(tempfile.TemporaryDirectory())) / "db.sqlite3")
        self.s = Store(self.path, clock=lambda: self.now)
        self.addCleanup(self.s.close)
        self.s.contact("@support")
        self.s.download_sales(True)

    def test_owner_price_expiry_and_disabled_sales(self):
        s = self.s
        p = s.download_invoice(USER)
        for uid, currency, amount in ((USER + 1, "XTR", 1), (USER, "USD", 1), (USER, "XTR", 3)):
            self.assertFalse(s.approve(uid, p, currency, amount, "q"))
        self.assertEqual(s.payment(USER, purchase(p)), "invalid")
        s.download_sales(False)
        s.price(1)
        s.sales(True, 1)
        self.assertIsNone(s.download_invoice(USER))
        self.assertFalse(s.approve(USER, p, "XTR", 1, "q"))
        s.download_sales(True)
        self.now += 901
        self.assertFalse(s.approve(USER, p, "XTR", 1, "q"))
        self.assertEqual(s.balance(USER).credits, 0)

    def test_receipt_not_checkout_grants_one_even_after_sales_close(self):
        s = self.s
        p = s.download_invoice(USER)
        self.assertTrue(s.approve(USER, p, "XTR", 1, "q"))
        self.assertTrue(s.approve(USER, p, "XTR", 1, "q"))
        self.assertFalse(s.approve(USER, p, "XTR", 1, "other"))
        self.assertFalse(s.approve(USER, s.download_invoice(USER), "XTR", 1, "other"))
        self.assertEqual(s.balance(USER).credits, 0)
        s.download_sales(False)
        self.assertEqual(s.payment(USER, SuccessfulPayment(**receipt(p, amount=1))), "invalid")
        self.assertEqual(s.payment(USER + 1, purchase(p)), "invalid")
        self.assertEqual(s.payment(USER, purchase(p).model_copy(update={"currency": "USD"})), "invalid")
        with patch("videobot.store.draw_prize") as roll:
            self.assertEqual(s.payment(USER, purchase(p)), "download")
            self.assertEqual(s.payment(USER, purchase(p)), "duplicate")
            self.assertEqual(s.payment(USER, purchase(p, "other")), "invalid")
            roll.assert_not_called()
        self.assertEqual(s.balance(USER).credits, 1)
        self.assertFalse(s.balance(USER).premium)
        self.assertFalse(s.balance(USER).free_used)
        self.assertEqual(s.downloads_sold(), 1)
        self.assertEqual(s.luck_stats(), (0, 0, 0))

    def test_balance_survives_daily_reset_retention_and_restart(self):
        s = self.s
        buy(s)
        buy(s, charge="two")
        self.assertEqual(s.balance(USER).remaining, 7)
        self.now += 40 * 86400
        reopened = Store(self.path, clock=lambda: self.now)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.balance(USER).credits, 2)
        self.assertEqual(reopened.downloads_sold(), 0)
        self.assertTrue(reopened.settings()["download_sales"])
        reopened.campaign(-10001, "sponsor", "Test")
        reopened.toggle_ad(True, 1)
        self.assertTrue(reopened.grant(USER, 2))
        with patch("videobot.store.draw_prize", return_value=3):
            self.assertEqual(reopened.free_attempt(USER, reopened.day()), 3)
        for _ in range(13):
            reopened.delivered(USER, reopened.balance(USER))
        self.assertEqual(reopened.balance(USER).remaining, 2)
        self.assertEqual(reopened.balance(USER).credits, 2)
        before = reopened.balance(USER)
        reopened.delivered(USER, before)
        reopened.delivered(USER, before)
        self.assertEqual(reopened.balance(USER).credits, 1)
        self.assertEqual(reopened.balance(USER).used, 13)
        self.assertEqual(reopened.stats()[0], 14)
        self.now += 86400
        self.assertEqual(reopened.balance(USER).remaining, 6)

    def test_refund_is_specific_to_original_charge_even_if_used(self):
        s = self.s
        first = buy(s)
        second = buy(s, charge="two")
        for _ in range(6):
            s.delivered(USER, s.balance(USER))
        self.assertEqual(s.balance(USER).credits, 1)
        self.assertEqual(s.refund_row(first, "one"), "refunded")
        self.assertEqual(s.balance(USER).credits, 1)
        self.assertEqual(s.payment(USER, purchase(second, "two"), refund=True), "refunded")
        self.assertEqual(s.payment(USER, purchase(second, "two")), "duplicate")
        self.assertEqual(s.downloads_sold(), 0)
        self.assertEqual(s.balance(USER).credits, 0)
        self.assertEqual(s.balance(USER).used, 5)

    def test_refund_arrives_before_payment(self):
        s = self.s
        p = s.download_invoice(USER)
        self.assertTrue(s.approve(USER, p, "XTR", 1, "q"))
        self.assertEqual(s.payment(USER, purchase(p), refund=True), "refunded")
        self.assertEqual(s.payment(USER, purchase(p)), "duplicate")
        self.assertEqual(s.balance(USER).credits, 0)

    def test_channel_bonus_arrives_during_transfer_and_premium_pauses_consumption(self):
        s = self.s
        buy(s)
        for _ in range(5):
            s.delivered(USER, s.balance(USER))
        before = s.balance(USER)
        s.campaign(-10001, "sponsor", "Test")
        s.toggle_ad(True, 1)
        s.grant(USER, 2)
        s.delivered(USER, before)
        self.assertEqual(s.balance(USER).daily_remaining, 4)
        self.assertEqual(s.balance(USER).credits, 1)
        s.payment(USER, SuccessfulPayment(**receipt(s.invoice(USER, 1), until=self.now + 300, amount=1)))
        self.assertTrue(s.balance(USER).premium)
        s.delivered(USER, s.balance(USER))
        self.assertEqual(s.balance(USER).credits, 1)
        self.assertEqual(s.balance(USER).daily_remaining, 4)
        self.assertIsNone(s.download_invoice(USER))


class CreditBotTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot.send_invoice = AsyncMock()

    def button(self, substring):
        rows = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        return next(b.callback_data for row in rows for b in row if substring in b.text)

    async def test_toggle_checkout_persist_before_dispatch_and_refund(self):
        await self.msg("/buy")
        self.assertIn("закрыта", self.bot.send_message.await_args.args[1])
        await self.cb("adm:download:1", ADMIN)
        self.assertFalse(self.s.settings()["download_sales"])
        await self.cb("adm:contact", ADMIN)
        await self.msg("@support", ADMIN)
        await self.cb("adm:download:1", USER)
        self.assertFalse(self.s.settings()["download_sales"])
        await self.msg("/admin", ADMIN)
        await self.cb(self.button("Включить скачивания за 1 ⭐"), ADMIN)
        self.assertTrue(self.s.settings()["download_sales"])
        self.assertFalse(self.s.settings()["sales"])
        self.assertFalse(self.s.settings()["wheel_sales"])
        await self.msg("/limits")
        await self.cb(self.button("Купить 1 скачивание · 1 ⭐"))
        self.bot.send_invoice.assert_not_awaited()
        self.assertIn("не сгорает", self.bot.send_message.await_args.args[1])
        await self.cb(self.button("счёт на 1 ⭐"))
        params = self.bot.send_invoice.await_args.kwargs
        self.assertEqual(params["currency"], "XTR")
        self.assertEqual([x.amount for x in params["prices"]], [1])
        self.assertNotIn("subscription_period", params)
        self.assertLessEqual(len(params["description"]), 255)
        p = params["payload"]
        await self.feed(
            pre_checkout_query={
                "id": "q",
                "from": message_data()["from"],
                "currency": "XTR",
                "total_amount": 1,
                "invoice_payload": p,
            }
        )
        self.assertTrue(self.bot.answer_pre_checkout_query.await_args.kwargs["ok"])
        self.assertEqual(self.s.balance(USER).credits, 0)
        event = Update.model_validate(
            {
                "update_id": 88,
                "message": {
                    **message_data(),
                    "successful_payment": purchase(p).model_dump(exclude_none=True),
                },
            }
        )
        self.bot.send_message.reset_mock()
        self.bot.session.middleware.register(self.svc.access.persist_receipts)
        with patch.object(self.bot.session, "make_request", new=AsyncMock(return_value=[event])):
            results = await self.bot(GetUpdates(timeout=1))
        self.assertEqual(self.s.balance(USER).credits, 1)
        self.bot.send_message.assert_not_awaited()
        await self.dp.feed_update(self.bot, results[0])
        await self.dp.feed_update(self.bot, results[0])
        self.bot.send_message.assert_awaited_once()
        self.assertIn("Оплата №1", self.bot.send_message.await_args.args[1])
        await self.msg("/limits")
        self.assertIn("5 из 5", self.bot.send_message.await_args.args[1])
        self.assertIn("Всего доступно — 6", self.bot.send_message.await_args.args[1])
        await self.msg("/admin", ADMIN)
        self.assertIn("продано сегодня — 1", self.bot.send_message.await_args.args[1])
        await self.cb(self.button("Отключить продажу"), ADMIN)
        self.assertEqual(self.s.balance(USER).credits, 1)
        await self.msg("/refund 1", ADMIN)
        self.assertIn("из запаса", self.bot.send_message.await_args.args[1])
        await self.cb(self.button("Подтвердить возврат"), ADMIN)
        self.bot.refund_star_payment.assert_awaited_once_with(
            user_id=USER, telegram_payment_charge_id="one"
        )
        self.assertEqual(self.s.balance(USER).remaining, 5)

    async def test_admin_and_premium_never_offered_a_purchase(self):
        self.s.contact("@support")
        self.s.download_sales(True)
        p = self.s.download_invoice(USER)
        self.s.payment(
            USER, SuccessfulPayment(**receipt(self.s.invoice(USER, 90), until=self.s.now() + 300))
        )
        for uid in (USER, ADMIN):
            await self.msg("/buy", uid)
            self.assertIn("безлимит", self.bot.send_message.await_args.args[1])
            await self.cb("plan:download:confirm", uid)
            self.assertIsNone(self.s.download_invoice(uid))
            self.assertFalse(self.s.approve(uid, p, "XTR", 1, "q"))
        self.bot.send_invoice.assert_not_awaited()

    async def test_credit_used_once_only_on_success_and_cannot_bypass(self):
        self.s.contact("@support")
        self.s.download_sales(True)
        for _ in range(5):
            self.s.delivered(USER, self.s.balance(USER))
        await self.msg(URL)
        self.assertEqual(self.button("Купить 1 скачивание"), "plan:download")
        buy(self.s)
        job = self.svc.jobs[USER] = Job(USER, URL, message_id=15, clip=CLIP)
        with patch("videobot.bot.download", side_effect=MediaError("test")):
            await self.cb(f"{job.key}:v720")
            await job.task
        self.assertEqual(self.s.balance(USER).credits, 1)
        self.svc.files[(USER, URL, Choice("v", 720))] = SentFile(
            "cached", FileCaption("ok", 1, "1280×720"), time.monotonic() + 999
        )
        for _ in range(2):
            await self.cb(f"{job.key}:v720")
            await job.task
        self.bot.send_video.assert_awaited_once()
        self.assertEqual(self.s.balance(USER).credits, 0)
        self.assertFalse(self.s.balance(USER).allowed)
        await self.msg("/refund 1", ADMIN)
        self.assertIn("уже использовано", self.bot.send_message.await_args.args[1])
