import asyncio
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, GetUpdates
from aiogram.types import SuccessfulPayment, Update

from tests.test_access import ADMIN, TelegramFixture, receipt
from tests.test_bot import USER, message_data
from videobot.store import Store, draw_prize


def spin_payment(payload, charge="stars1"):
    return SuccessfulPayment(
        currency="XTR",
        total_amount=3,
        invoice_payload=payload,
        telegram_payment_charge_id=charge,
        provider_payment_charge_id="",
    )


class LuckLedgerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, 20, 59, 59, tzinfo=UTC).timestamp()
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(temp) / "db.sqlite3")
        self.s = self.connect()
        self.day = self.s.day()
        self.roll = self.enterContext(patch("videobot.store.secrets.randbelow", return_value=0))

    def connect(self):
        store = Store(self.path, clock=lambda: self.now)
        self.addCleanup(store.close)
        return store

    def enable(self):
        self.s.contact("@support")
        self.assertTrue(self.s.luck_sales(True))

    def test_prize_distribution_and_multiple_units(self):
        self.roll.side_effect = range(12)
        self.assertCountEqual([draw_prize() for _ in range(12)], [1, 2, 3] + [0] * 9)
        self.assertTrue(all(call.args == (12,) for call in self.roll.call_args_list))
        self.roll.side_effect = [1, 2]
        self.enable()
        self.assertEqual(self.s.free_attempt(USER, self.day), 2)
        p = self.s.attempt_invoice(USER, self.day)
        self.assertTrue(self.s.approve(USER, p, "XTR", 3, "q"))
        self.assertEqual(self.s.payment(USER, spin_payment(p)), "spin")
        reopened = self.connect()
        self.assertEqual(reopened.luck_stats(), (1, 1, 2))
        self.assertEqual(reopened.balance(USER).wins, 5)
        self.assertEqual(reopened.balance(USER).remaining, 10)
        self.assertEqual(reopened.last_paid_attempt(USER, self.day)["prize"], 3)
        self.assertEqual(reopened.refund_row(p, "stars1"), "refunded")
        self.assertEqual(reopened.balance(USER).remaining, 7)
        self.now += 1
        self.assertEqual(reopened.balance(USER).remaining, 5)

    def test_free_only_once_and_reset_at_local_midnight(self):
        self.assertEqual(self.day, "2026-12-12")
        s = self.s
        for _ in range(5):
            s.delivered(USER, s.balance(USER))
        self.assertFalse(s.balance(USER).allowed)
        self.assertTrue(s.free_attempt(USER, self.day))
        self.assertEqual(s.balance(USER).remaining, 1)
        reopened = self.connect()
        self.assertIsNone(reopened.free_attempt(USER, self.day))
        self.assertEqual(reopened.balance(USER).remaining, 1)
        self.roll.assert_called_once_with(12)
        self.now += 1
        self.assertEqual(s.day(), "2026-12-13")
        self.assertIsNone(s.free_attempt(USER, self.day))
        self.assertEqual(s.balance(USER).remaining, 5)
        self.assertFalse(s.balance(USER).free_used)
        self.roll.return_value = 11
        self.assertFalse(s.free_attempt(USER, s.day()))
        self.assertTrue(s.balance(USER).free_used)
        self.assertEqual(s.balance(USER).wins, 0)
        self.assertEqual(s.balance(USER).remaining, 5)

    def test_require_free_and_contact_validate_buyer_price_and_expiry(self):
        s = self.s
        self.assertFalse(s.luck_sales(True))
        self.enable()
        self.assertIsNone(s.attempt_invoice(USER, self.day))
        s.free_attempt(USER, self.day)
        p = s.attempt_invoice(USER, self.day)
        self.assertEqual(s.payment(USER, spin_payment(p)), "invalid")
        for uid, currency, amount in ((USER + 1, "XTR", 3), (USER, "RUB", 3), (USER, "XTR", 1)):
            self.assertFalse(s.approve(uid, p, currency, amount, "q"))
        s.luck_sales(False)
        self.assertFalse(s.approve(USER, p, "XTR", 3, "q"))
        self.enable()
        self.now += 1
        s.free_attempt(USER, s.day())
        self.assertFalse(s.approve(USER, p, "XTR", 3, "q"))
        p = s.attempt_invoice(USER, s.day())
        self.now += 901
        self.assertFalse(s.approve(USER, p, "XTR", 3, "q"))

    def test_separate_paid_wins_stack_with_channel_refund_removes_only_one(self):
        s = self.s
        self.enable()
        s.campaign(-10001, "sponsor", "Test")
        s.toggle_ad(True, 1)
        self.assertTrue(s.grant(USER, 2))
        s.free_attempt(USER, self.day)
        self.assertEqual(s.balance(USER).limit, 11)
        for i in range(2):
            payload = s.attempt_invoice(USER, self.day)
            self.assertTrue(s.approve(USER, payload, "XTR", 3, f"q{i}"))
            self.assertTrue(s.approve(USER, payload, "XTR", 3, f"q{i}"))
            self.assertFalse(s.approve(USER, payload, "XTR", 3, "different"))
            other = s.attempt_invoice(USER, self.day)
            self.assertFalse(s.approve(USER, other, "XTR", 3, "other"))
            self.assertEqual(s.payment(USER, SuccessfulPayment(**receipt(payload, amount=3))), "invalid")
            payment = spin_payment(payload, f"stars{i}")
            self.assertEqual(s.payment(USER, payment), "spin")
            self.assertEqual(s.payment(USER, payment), "duplicate")
            self.assertEqual(s.payment(USER, spin_payment(payload, "another")), "invalid")
            self.assertFalse(s.approve(USER, payload, "XTR", 3, "other"))
        self.assertEqual(self.roll.call_count, 3)
        self.assertEqual(s.luck_stats(), (1, 2, 3))
        self.assertEqual(s.balance(USER).limit, 13)
        self.assertIsNone(s.active(USER))
        self.assertEqual(s.refund_row(payload, "stars1"), "refunded")
        self.assertEqual(s.payment(USER, payment), "duplicate")
        self.assertEqual(s.luck_stats(), (1, 1, 2))
        self.assertEqual(self.connect().balance(USER).limit, 12)
        self.now += 1
        self.assertEqual(s.balance(USER).limit, 5)
        self.assertEqual(s.luck_stats(), (0, 0, 0))
        self.now += 31 * 86400
        s.clean()
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM spins").fetchone()[0], 0)
        self.assertTrue(s.receipt(2)["refunded"])

    def test_late_payment_after_midnight_does_not_consume_new_free_attempt(self):
        s = self.s
        self.enable()
        s.free_attempt(USER, self.day)
        p = s.attempt_invoice(USER, self.day)
        self.assertTrue(s.approve(USER, p, "XTR", 3, "q"))
        self.now += 1
        s.luck_sales(False)
        self.assertEqual(s.payment(USER, spin_payment(p)), "spin")
        self.assertFalse(s.balance(USER).free_used)
        self.assertEqual(s.balance(USER).wins, 1)
        self.assertTrue(s.free_attempt(USER, s.day()))
        self.assertEqual(s.balance(USER).limit, 7)

    def test_failed_result_commit_rolls_back_receipt(self):
        s = self.s
        self.enable()
        s.free_attempt(USER, self.day)
        p = s.attempt_invoice(USER, self.day)
        self.assertTrue(s.approve(USER, p, "XTR", 3, "q"))
        self.roll.side_effect = RuntimeError("test")
        with self.assertRaises(RuntimeError):
            s.payment(USER, spin_payment(p))
        self.assertIsNone(s.receipt(1))
        self.roll.side_effect = None
        self.roll.return_value = 3
        self.assertEqual(s.payment(USER, spin_payment(p)), "spin")
        self.assertEqual(s.luck_stats(), (1, 1, 1))
        self.assertFalse(s.last_paid_attempt(USER, s.day())["prize"])

    def test_refund_arrives_first(self):
        s = self.s
        self.enable()
        s.free_attempt(USER, self.day)
        p = s.attempt_invoice(USER, self.day)
        self.assertTrue(s.approve(USER, p, "XTR", 3, "q"))
        self.assertEqual(s.payment(USER, spin_payment(p), refund=True), "refunded")
        self.assertEqual(s.payment(USER, spin_payment(p)), "duplicate")
        self.assertEqual(s.luck_stats(), (1, 0, 1))
        self.roll.assert_called_once_with(12)


class LuckBotTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.day = self.s.day()
        for name in ("send_photo", "send_animation", "send_video", "send_dice", "send_document"):
            method = AsyncMock()
            setattr(self.bot, name, method)
            self.addCleanup(method.assert_not_awaited)
        self.bot.send_invoice = AsyncMock()
        self.sleep = self.enterContext(patch("videobot.luck.sleep", new_callable=AsyncMock))
        self.roll = self.enterContext(patch("videobot.store.secrets.randbelow", return_value=0))

    @staticmethod
    def button(method):
        return method.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    async def test_ascii_in_one_message_and_prize_before_first_frame(self):
        async def verify_committed(**kwargs):
            self.assertEqual(self.s.balance(USER).wins, 2)

        self.bot.edit_message_text.side_effect = verify_committed
        self.roll.return_value = 1
        await self.cb(f"plan:luck:free:{self.day}")
        frames = [c.kwargs for c in self.bot.edit_message_text.await_args_list]
        self.assertEqual(len(frames), 3)
        self.assertEqual({f["message_id"] for f in frames}, {15})
        self.assertEqual({f["chat_id"] for f in frames}, {USER})
        self.assertTrue(all(f["parse_mode"] == "HTML" for f in frames))
        art = [f["text"].split("<pre>")[1].split("</pre>")[0] for f in frames]
        self.assertEqual(len(set(art)), 3)
        self.assertTrue(all(block.isascii() for block in art))
        self.assertIn("+2 скачивания", frames[-1]["text"])
        self.assertEqual(self.sleep.await_count, 2)
        self.bot.send_message.assert_not_awaited()

    async def test_daily_button_double_click_and_stale_button(self):
        await self.msg("/limits")
        await self.cb(self.button(self.bot.send_message))
        self.assertIn("25%", self.bot.send_message.await_args.args[1])
        code = self.button(self.bot.send_message)
        self.assertEqual(code, f"plan:luck:free:{self.day}")
        await self.cb("plan:luck:free:2000-01-01")
        self.assertFalse(self.s.balance(USER).free_used)
        await asyncio.gather(self.cb(code), self.cb(code))
        self.assertEqual(self.bot.edit_message_text.await_count, 3)
        self.assertIsNone(self.bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertIn("+1", self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(self.s.balance(USER).remaining, 6)
        self.roll.assert_called_once_with(12)
        await self.msg("/limits")
        self.assertIn("6 из 6", self.bot.send_message.await_args.args[1])
        self.assertIsNone(self.bot.send_message.await_args.kwargs["reply_markup"])

    async def test_stars_invoice_only_after_free_confirmed_outcome_before_delivery_and_refund(self):
        await self.cb("adm:luck:1", ADMIN)
        self.assertFalse(self.s.settings()["wheel_sales"])
        await self.cb("adm:contact", ADMIN)
        await self.msg("@support", ADMIN)
        await self.cb("adm:luck:1", USER)
        self.assertFalse(self.s.settings()["wheel_sales"])
        await self.cb("adm:luck:1", ADMIN)
        self.assertTrue(self.s.settings()["wheel_sales"])
        self.assertFalse(self.s.settings()["sales"])
        await self.cb(f"plan:luck:buy:{self.day}")
        self.bot.send_invoice.assert_not_awaited()
        self.roll.return_value = 4
        await self.msg("/luck")
        await self.cb(self.button(self.bot.send_message))
        self.assertIn("без приза", self.bot.edit_message_text.await_args.kwargs["text"])
        await self.cb(self.button(self.bot.edit_message_text))
        self.bot.send_invoice.assert_not_awaited()
        self.assertIn("25%", self.bot.send_message.await_args.args[1])
        await self.cb(self.button(self.bot.send_message))
        invoice = self.bot.send_invoice.await_args.kwargs
        self.assertEqual(invoice["currency"], "XTR")
        self.assertEqual([x.amount for x in invoice["prices"]], [3])
        payload = invoice["payload"]
        await self.feed(
            pre_checkout_query={
                "id": "q",
                "from": message_data()["from"],
                "currency": "XTR",
                "total_amount": 3,
                "invoice_payload": payload,
            }
        )
        self.assertTrue(self.bot.answer_pre_checkout_query.await_args.kwargs["ok"])
        self.assertEqual(self.s.luck_stats(), (1, 0, 0))
        self.roll.return_value = 2
        event = Update.model_validate(
            {
                "update_id": 88,
                "message": {
                    **message_data(),
                    "successful_payment": spin_payment(payload).model_dump(exclude_none=True),
                },
            }
        )
        self.bot.send_message.reset_mock()
        self.bot.session.middleware.register(self.svc.access.persist_receipts)
        with patch.object(self.bot.session, "make_request", new=AsyncMock(return_value=[event])):
            results = await self.bot(GetUpdates(timeout=1))
        self.assertEqual(self.s.luck_stats(), (1, 1, 1))
        self.assertEqual(self.bot.edit_message_text.await_count, 3)
        await self.dp.feed_update(self.bot, results[0])
        await self.dp.feed_update(self.bot, results[0])
        self.assertEqual(self.roll.call_count, 2)
        self.bot.send_message.assert_awaited_once()
        self.assertIn("Попытка №1", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.bot.edit_message_text.await_count, 5)
        self.assertIn("+3 скачивания", self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(self.s.balance(USER).remaining, 8)
        self.assertFalse(self.s.balance(USER).premium)
        await self.msg("/luck")
        self.assertIn("№1 — +3", self.bot.send_message.await_args.args[1])
        await self.msg("/refund 1", ADMIN)
        self.assertIn("попытки", self.bot.send_message.await_args.args[1])
        await self.cb(self.button(self.bot.send_message), ADMIN)
        self.bot.refund_star_payment.assert_awaited_once_with(
            user_id=USER, telegram_payment_charge_id="stars1"
        )
        self.assertEqual(self.s.balance(USER).remaining, 5)
        self.assertTrue(self.s.balance(USER).free_used)

    async def test_admin_demo_and_premium_cannot_pay_or_use_free_attempt(self):
        self.s.contact("@support")
        self.s.luck_sales(True)
        self.s.payment(
            USER, SuccessfulPayment(**receipt(self.s.invoice(USER, 90), until=self.s.now() + 300))
        )
        await self.msg("/luck", ADMIN)
        await self.cb(self.button(self.bot.send_message), ADMIN)
        self.assertIn("Демо", self.bot.edit_message_text.await_args.kwargs["text"])
        await self.msg("/luck")
        self.assertIn("Premium", self.bot.send_message.await_args.args[1])
        for uid in (ADMIN, USER):
            await self.cb(f"plan:luck:free:{self.day}", uid)
            await self.cb(f"plan:luck:buy:{self.day}", uid)
            self.assertTrue(self.s.balance(uid).unlimited)
        self.bot.send_invoice.assert_not_awaited()
        self.assertEqual(self.s.luck_stats(), (0, 0, 0))

    async def test_edit_failure_falls_back_to_text_without_second_attempt(self):
        self.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=EditMessageText(chat_id=USER, message_id=15, text="x"), message="test"
        )
        await self.cb(f"plan:luck:free:{self.day}")
        self.bot.edit_message_text.assert_awaited_once()
        self.bot.send_message.assert_awaited_once()
        self.assertIn("+1", self.bot.send_message.await_args.args[1])
        await self.msg("/luck")
        self.assertIn("Выиграно сегодня — 1", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.s.balance(USER).remaining, 6)
        self.roll.assert_called_once_with(12)

    async def test_legacy_chat_buttons_only_open_text_menu(self):
        self.s.contact("@support")
        self.s.luck_sales(True)
        await self.msg("/wheel")
        code = self.button(self.bot.send_message)
        self.assertEqual(code, f"plan:luck:free:{self.day}")
        await self.cb(f"plan:wheel:free:{self.day}")
        self.roll.assert_not_called()
        await self.cb(code)
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 15)
        await self.cb(f"plan:wheel:buy:{self.day}")
        self.bot.send_invoice.assert_not_awaited()
        self.assertEqual(self.button(self.bot.send_message), f"plan:luck:offer:{self.day}")
        self.roll.assert_called_once_with(12)

    async def test_legacy_limits_and_paid_receipt_are_reused(self):
        db = self.s.db
        with db:
            db.execute(
                "INSERT INTO daily(day,uid,used,bonus_channel) VALUES (?,?,6,-10001)", (self.day, USER)
            )
            db.execute("INSERT INTO spins(day,uid,source,won) VALUES (?,?,'free',0)", (self.day, USER))
            db.execute("UPDATE settings SET contact='@support',wheel_sales=1")
            key = f"spin_{self.day}_v33"
            db.execute(
                "INSERT INTO invoices(payload,uid,amount,created,approved,query) VALUES (?,?,3,?,?,'test')",
                (key, USER, self.s.now(), self.s.now()),
            )
        self.assertEqual(self.s.balance(USER).remaining, 4)
        self.assertIsNone(self.s.free_attempt(USER, self.day))
        self.assertEqual(self.s.payment(USER, spin_payment(key)), "spin")
        self.assertEqual(self.s.balance(USER).remaining, 5)
        await self.msg("/luck")
        self.assertIn("№1 — +1", self.bot.send_message.await_args.args[1])
        self.assertIn(
            "3 ⭐", self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text
        )
        self.assertEqual(self.s.payment(USER, spin_payment(key)), "duplicate")
        self.roll.assert_called_once_with(12)
