import asyncio
import tempfile
import unittest
from pathlib import Path
from string import Formatter
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SetMyCommands

from videobot.access import download_terms, terms
from videobot.i18n import CATALOGS, t, telegram_language, use_language
from videobot.language import commands, register_commands
from videobot.luck import rules
from videobot.media import Choice, MediaError
from videobot.playlist import Playlist
from videobot.progress import byte_count
from videobot.store import Store

from .test_access import ADMIN, TelegramFixture
from .test_bot import URL, USER, message_data


class CatalogTests(unittest.TestCase):
    def test_complete_translations_and_fields(self):
        def fields(value):
            return sorted(k for _, k, _, _ in Formatter().parse(value) if k)

        ru, en = CATALOGS["ru"], CATALOGS["en"]
        self.assertEqual(ru.keys(), en.keys())
        for key in ru:
            with self.subTest(key=key):
                self.assertEqual(fields(ru[key]), fields(en[key]))
                self.assertTrue(en[key].strip() and ru[key].strip())
        for lang in ("ru", "en"):
            with use_language(lang):
                self.assertLessEqual(len(terms()), 4096)
                self.assertLessEqual(len(download_terms()), 255)
                self.assertLessEqual(
                    len(t("luck.invoice_description", rules=rules(), zone="Europe/Moscow")), 255
                )
                self.assertTrue(all(0 < len(c.description) <= 256 for c in commands(lang)))

    def test_tags_and_translating_on_demand(self):
        for tag in ("ru", "ru-RU", "RU_by", None):
            self.assertEqual(telegram_language(tag), "ru")
        for tag in ("en", "fr-CA", "de", "en-GB"):
            self.assertEqual(telegram_language(tag), "en")
        choice = Choice("a", 192)
        playlist = Playlist("url", "Demo", (URL,))
        with use_language("en"):
            self.assertEqual(choice.label, "MP3 · 192 kbps")
            self.assertIn("1 of 1", playlist.heading)
            self.assertEqual(byte_count(1_500_000), "1.5 MB")
        self.assertEqual(choice.label, "MP3 · 192 кбит/с")
        self.assertIn("1 из 1", playlist.heading)
        self.assertEqual(byte_count(1_500_000), "1,5 МБ")

    def test_upgrade_and_persistence_without_resetting_quota(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "bot.sqlite3")
            old = Store(path)
            old.delivered(USER, old.balance(USER))
            old.db.execute("DROP TABLE user_languages")
            old.close()
            store = Store(path)
            self.assertIsNone(store.language(USER))
            store.set_language(USER, "en")
            store.close()
            reopened = Store(path)
            try:
                self.assertEqual(reopened.language(USER), "en")
                self.assertEqual(reopened.balance(USER).used, 1)
                reopened.set_language(USER, None)
                self.assertIsNone(reopened.language(USER))
            finally:
                reopened.close()


class LanguageTests(TelegramFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot.set_my_commands = AsyncMock()
        self.bot.delete_my_commands = AsyncMock()
        self.bot.send_invoice = AsyncMock()

    async def tagged(self, text, lang="en-US", uid=USER):
        msg = message_data(uid, text)
        msg["from"]["language_code"] = lang
        await self.feed(message=msg)

    async def test_language_selection_reset_and_menu(self):
        await register_commands(self.bot)
        first, second = self.bot.set_my_commands.await_args_list
        self.assertIn("language", [c.command for c in first.args[0]])
        self.assertIn("Download", first.args[0][0].description)
        self.assertEqual(second.kwargs["language_code"], "ru")
        self.assertIn("скачать", second.args[0][0].description)
        await self.tagged("/language", "ru")
        keyboard = self.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [row[0].callback_data for row in keyboard.inline_keyboard],
            ["language:ru", "language:en", "language:auto"],
        )
        await self.cb("language:en")
        self.assertEqual(self.s.language(USER), "en")
        self.assertIn("English", self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(self.bot.set_my_commands.await_args.kwargs["scope"].chat_id, USER)
        await self.tagged("/start", "ru")
        self.assertIn("Send a public", self.bot.send_message.await_args.args[1])
        await self.cb("language:auto")
        self.assertIsNone(self.s.language(USER))
        self.assertEqual(self.bot.delete_my_commands.await_args.kwargs["scope"].chat_id, USER)
        await self.tagged("/start", "ru-RU")
        self.assertIn("Пришлите", self.bot.send_message.await_args.args[1])
        await self.tagged("/start", "de")
        self.assertIn("Send a public", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.s.balance(USER).used, 0)

    async def test_invalid_or_forwarded_language_callbacks_cannot_change_settings(self):
        await self.cb("language:invalid")
        await self.feed(
            callback_query={
                "id": "call",
                "chat_instance": "a",
                "from": message_data(ADMIN)["from"],
                "message": message_data(USER),
                "data": "language:en",
            }
        )
        self.assertIsNone(self.s.language(ADMIN))
        self.assertIsNone(self.s.language(USER))
        self.bot.set_my_commands.assert_not_awaited()

    async def test_command_sync_failure_keeps_preference(self):
        self.bot.set_my_commands.side_effect = TelegramBadRequest(
            method=SetMyCommands(commands=[]), message="menu unavailable"
        )
        await self.cb("language:ru")
        await self.tagged("/limits")
        self.assertIn("Дневной остаток", self.bot.send_message.await_args.args[1])

    async def test_concurrent_background_tasks_keep_the_triggering_language(self):
        gate = asyncio.Event()

        async def fail(url, folder):
            await gate.wait()
            raise MediaError(t("media.unavailable"))

        with patch("videobot.bot.inspect_link", side_effect=fail):
            await asyncio.gather(self.tagged(URL, "ru", USER), self.tagged(URL, "en", USER + 1))
            gate.set()
            await asyncio.gather(*(job.task for job in list(self.svc.jobs.values())))
        texts = {
            call.kwargs["chat_id"]: call.kwargs["text"]
            for call in self.bot.edit_message_text.await_args_list
        }
        self.assertIn("Не удалось", texts[USER])
        self.assertIn("Couldn't fetch", texts[USER + 1])
        self.assertIsNone(self.s.language(USER + 1))

    async def test_english_ad_admin_and_payments(self):
        self.s.contact("@support")
        self.s.price(90)
        self.s.sales(True, 90)
        self.s.download_sales(True)
        self.s.campaign(-10001, "sponsor", "Custom {text}")
        self.s.toggle_ad(True, 1)
        await self.tagged("/admin", uid=ADMIN)
        self.assertIn("Bot admin", self.bot.send_message.await_args.args[1])
        await self.tagged("/limits")
        current = self.bot.send_message.await_args
        self.assertIn("Custom {text}", current.args[1])
        self.assertIn("5 extra downloads", current.args[1])
        buttons = {
            row[0].text: row[0].callback_data for row in current.kwargs["reply_markup"].inline_keyboard
        }
        self.assertEqual(buttons["Buy 1 download · 1 ⭐"], "plan:download")
        await self.tagged("/luck")
        self.assertIn("25% chance", self.bot.send_message.await_args.args[1])
        await self.tagged("/premium")
        self.assertIn("90 ⭐ every 30 days", self.bot.send_message.await_args.args[1])
        self.s.set_language(USER, "en")
        await self.cb("plan:download:confirm")
        invoice = self.bot.send_invoice.await_args.kwargs
        self.assertEqual(invoice["title"], "One download")
        self.assertEqual(invoice["prices"][0].amount, 1)
        await self.feed(
            pre_checkout_query={
                "id": "q",
                "from": message_data()["from"],
                "currency": "XTR",
                "total_amount": 2,
                "invoice_payload": invoice["payload"],
            }
        )
        answer = self.bot.answer_pre_checkout_query.await_args.kwargs
        self.assertFalse(answer["ok"])
        self.assertIn("invoice", answer["error_message"])
        self.assertIn("/buy", answer["error_message"])
