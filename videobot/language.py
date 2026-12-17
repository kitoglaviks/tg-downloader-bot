"""Per-user language preferences, command descriptions and inline language picker."""

from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)

from .i18n import CATALOGS, t, telegram_language, use_language
from .store import DOWNLOAD_PRICE, Store

COMMANDS = (
    "start",
    "search",
    "music",
    "help",
    "language",
    "limits",
    "buy",
    "luck",
    "premium",
    "terms",
    "paysupport",
    "privacy",
    "cancel",
    "id",
)


def commands(lang: str) -> list[BotCommand]:
    with use_language(lang):
        return [
            BotCommand(command=cmd, description=t(f"command.{cmd}", download_price=DOWNLOAD_PRICE))
            for cmd in COMMANDS
        ]


async def register_commands(bot: Bot) -> None:
    await bot.set_my_commands(commands("en"))
    await bot.set_my_commands(commands("ru"), language_code="ru")


class Language:
    def __init__(self, bot: Bot, store: Store):
        self.bot = bot
        self.store = store

    async def middleware(self, handler, event: Update, data):
        user = data.get("event_from_user")
        uid = user.id if user else None
        # A payment service message may have a different sender from the private chat.
        msg = event.message
        if msg and msg.chat.type == "private" and (msg.successful_payment or msg.refunded_payment):
            uid = msg.chat.id
        selected = self.store.language(uid) if uid else None
        with use_language(selected or telegram_language(user.language_code if user else None)):
            return await handler(event, data)

    async def show(self, uid: int) -> None:
        selected = self.store.language(uid) or "auto"
        options = [("ru", "Русский"), ("en", "English"), ("auto", t("language.auto"))]
        rows = [
            [
                InlineKeyboardButton(
                    text=("✓ " if code == selected else "") + label, callback_data="language:" + code
                )
            ]
            for code, label in options
        ]
        await self.bot.send_message(
            uid, t("language.prompt"), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )

    async def callback(self, query: CallbackQuery) -> None:
        uid = query.from_user.id
        msg = query.message
        code = (query.data or "").removeprefix("language:")
        if (
            not msg
            or msg.chat.type != "private"
            or msg.chat.id != uid
            or (code != "auto" and code not in CATALOGS)
        ):
            await self.bot.answer_callback_query(query.id, text=t("error.expired"), show_alert=True)
            return
        selected = None if code == "auto" else code
        self.store.set_language(uid, selected)
        with suppress(TelegramAPIError):
            await self.bot.answer_callback_query(query.id)
        lang = selected or telegram_language(query.from_user.language_code)
        with use_language(lang):
            confirmation = t("language.saved") if selected else t("language.reset")
            try:
                await self.bot.edit_message_text(
                    chat_id=uid, message_id=msg.message_id, text=confirmation, reply_markup=None
                )
            except TelegramAPIError:
                await self.bot.send_message(uid, confirmation)
        # A client may reject a command-menu refresh. Keep the saved UI preference.
        scope = BotCommandScopeChat(chat_id=uid)
        with suppress(TelegramAPIError):
            if selected:
                await self.bot.set_my_commands(commands(lang), scope=scope)
            else:
                await self.bot.delete_my_commands(scope=scope)
