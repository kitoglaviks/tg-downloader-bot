"""Text-only daily luck bonus and optional one-off Stars purchases."""

import re
from asyncio import sleep
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
)

from .i18n import t
from .store import ATTEMPT_PRICE, DOWNLOAD_PRICE, WIN_ONE_IN, Store, draw_prize

CHANCE = f"{100 // WIN_ONE_IN}%"


def rules() -> str:
    return t("luck.rules", chance=CHANCE)


# These are short fixed-width text frames. No files, rendering service or media uploads.
FRAMES = (
    r"""        __  __
        \ \/ /
     +---+==+---+
     |   |  |   |
     +---+--+---+
     |   |  |   |
     +---+--+---+""",
    r"""   *    __  __   .
       _\ \/ /_
     +---+==+---+
   .    \  /     *
     +---+--+---+
     |   |  |   |
     +---+--+---+""",
)
REVEAL = r"""     .   *    .
   *    \|/     *
      [ {value} ]  .
    .    |    *
     +---+--+---+
     |   |  |   |
     +---+--+---+"""
FRAME_DELAY = 1.1


def action(label: str, code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"plan:luck:{code}")]]
    )


class Luck:
    def __init__(self, bot: Bot, store: Store):
        self.bot = bot
        self.store = store

    def offer(self, uid: int, day: str):
        if self.store.can_buy_attempt(uid, day):
            return action(t("luck.again", attempt_price=ATTEMPT_PRICE), f"offer:{day}")
        return None

    async def show(self, uid: int):
        b = self.store.balance(uid)
        zone = self.store.zone.key
        text = t("luck.main", rules=rules(), zone=zone)
        if b.admin:
            text += t("luck.demo")
            markup = action(t("luck.try_demo"), "demo")
        elif b.premium:
            await self.bot.send_message(uid, t("luck.premium"))
            return
        else:
            if b.free_used:
                text += t("luck.used")
                markup = self.offer(uid, b.day)
            else:
                text += t("luck.available")
                markup = action(t("luck.play"), f"free:{b.day}")
            text += t("luck.stats", wins=b.wins, remaining=b.remaining)
            last = self.store.last_paid_attempt(uid, b.day)
            if last:
                result = f"+{last['prize']}" if last["prize"] else t("luck.nothing")
                text += t("luck.last", id=last["id"], result=result)
        await self.bot.send_message(uid, text, reply_markup=markup)

    async def animate(self, uid: int, title: str, message_id: int | None) -> int | None:
        # Payment and outcome are durable before the first edit. Skip to text on API errors.
        try:
            for frame in FRAMES:
                text = t("luck.opening", title=escape(title), frame=frame)
                if message_id is None:
                    msg = await self.bot.send_message(uid, text, parse_mode="HTML")
                    message_id = msg.message_id
                else:
                    await self.bot.edit_message_text(
                        chat_id=uid,
                        message_id=message_id,
                        text=text,
                        parse_mode="HTML",
                        reply_markup=None,
                    )
                await sleep(FRAME_DELAY)
            return message_id
        except TelegramRetryAfter as error:
            await sleep(error.retry_after)
        except TelegramAPIError:
            pass
        return None

    async def result(
        self,
        uid: int,
        day: str,
        prize: int,
        *,
        number: int | None = None,
        message_id: int | None = None,
        demo: bool = False,
    ):
        title = (
            t("luck.paid_title", number=number, attempt_price=ATTEMPT_PRICE)
            if number
            else t("luck.free_title")
        )
        if demo:
            title = t("luck.demo_title")
        if self.store.day() == day:
            message_id = await self.animate(uid, title, message_id)
        b = self.store.balance(uid)
        label = t("luck.download") if prize == 1 else t("luck.downloads")
        markup = None
        if demo:
            outcome = t("luck.demo_win", prize=prize) if prize else t("luck.demo_loss")
            text = t("luck.demo_result", outcome=outcome)
            markup = action(t("luck.repeat_demo"), "demo")
        elif day != b.day:
            result = t("luck.expired", prize=prize) if prize else t("luck.loss")
            text = t("luck.new_day", day=day, result=result)
        elif number and self.store.receipt(number)["refunded"]:
            text = t("luck.refunded")
        else:
            text = (
                t("luck.win", prize=prize, label=label, zone=self.store.zone.key)
                if prize
                else t("luck.no_win")
            )
            text += t("luck.remaining", remaining=b.remaining)
            if prize:
                text += t("luck.resume")
            if b.free_used:
                text += t("luck.next")
            elif not b.unlimited:
                text += t("luck.free_today")
            if number:
                text += t("luck.support")
            markup = self.offer(uid, day)
        if message_id:
            frame = REVEAL.format(value=f"+{prize}" if prize else "--")
            try:
                await self.bot.edit_message_text(
                    text=f"{escape(title)}\n<pre>{frame}</pre>\n{escape(text)}",
                    chat_id=uid,
                    message_id=message_id,
                    reply_markup=markup,
                    parse_mode="HTML",
                )
                return
            except TelegramRetryAfter as error:
                await sleep(error.retry_after)
            except TelegramAPIError:
                pass
        await self.bot.send_message(uid, f"{title}\n{text}", reply_markup=markup)

    async def paid(self, uid: int, charge: str):
        receipt = self.store.attempt_receipt(uid, charge)
        if not receipt or receipt["refunded"]:
            await self.bot.send_message(uid, t("luck.status"))
            return
        await self.result(uid, receipt["day"], receipt["prize"], number=receipt["id"])

    async def callback(self, uid: int, code: str, message_id: int):
        if code == "open":
            await self.show(uid)
            return
        if code == "demo" and uid in self.store.admins:
            await self.result(uid, self.store.day(), draw_prize(), message_id=message_id, demo=True)
            return
        match = re.fullmatch(r"(free|offer|buy):(\d{4}-\d{2}-\d{2})", code)
        if not match or match[2] != self.store.day():
            await self.bot.send_message(uid, t("luck.stale"))
            return
        kind, day = match.groups()
        if kind == "free":
            prize = self.store.free_attempt(uid, day)
            if prize is None:
                await self.bot.send_message(uid, t("luck.unavailable"))
            else:
                await self.result(uid, day, prize, message_id=message_id)
            return
        if not self.store.can_buy_attempt(uid, day):
            await self.bot.send_message(uid, t("luck.paid_unavailable"))
            return
        if kind == "offer":
            alternative = (
                t("luck.alternative", download_price=DOWNLOAD_PRICE)
                if self.store.settings()["download_sales"]
                else ""
            )
            await self.bot.send_message(
                uid,
                t(
                    "luck.offer",
                    attempt_price=ATTEMPT_PRICE,
                    rules=rules(),
                    zone=self.store.zone.key,
                    alternative=alternative,
                ),
                reply_markup=action(t("luck.accept", attempt_price=ATTEMPT_PRICE), f"buy:{day}"),
            )
            return
        payload = self.store.attempt_invoice(uid, day)
        if not payload:
            await self.bot.send_message(uid, t("luck.refresh"))
            return
        try:
            await self.bot.send_invoice(
                uid,
                title=t("luck.invoice_title"),
                description=t("luck.invoice_description", rules=rules(), zone=self.store.zone.key),
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label=t("luck.one"), amount=ATTEMPT_PRICE)],
                start_parameter="luck",
            )
        except TelegramAPIError:
            await self.bot.send_message(uid, t("luck.invoice_error"))
