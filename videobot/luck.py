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

from .store import ATTEMPT_PRICE, DOWNLOAD_PRICE, WIN_ONE_IN, Store, draw_prize

CHANCE = f"{100 // WIN_ONE_IN}%"
RULES = f"Шанс выиграть от 1 до 3 скачиваний — {CHANCE}. При выигрыше все три приза равновероятны."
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
            return action(f"Ещё одна попытка · {ATTEMPT_PRICE} ⭐", f"offer:{day}")
        return None

    async def show(self, uid: int):
        b = self.store.balance(uid)
        zone = self.store.zone.key
        text = f"🍀 Бонус дня\n\n{RULES}\nБонус действует до 00:00 ({zone})."
        if b.admin:
            text += "\n\nДемо для администратора. Списаний и призов нет."
            markup = action("Пробная попытка", "demo")
        elif b.premium:
            await self.bot.send_message(uid, "У вас Premium. Скачивания уже без дневного лимита.")
            return
        else:
            if b.free_used:
                text += "\n\nБесплатная попытка использована. Следующая — после полуночи."
                markup = self.offer(uid, b.day)
            else:
                text += "\n\nСегодня доступна одна бесплатная попытка."
                markup = action("🍀 Испытать удачу бесплатно", f"free:{b.day}")
            text += f"\nВыиграно сегодня — {b.wins}. Осталось скачиваний — {b.remaining}."
            last = self.store.last_paid_attempt(uid, b.day)
            if last:
                result = f"+{last['prize']}" if last["prize"] else "без приза"
                text += f"\nПоследняя платная попытка №{last['id']} — {result}."
        await self.bot.send_message(uid, text, reply_markup=markup)

    async def animate(self, uid: int, title: str, message_id: int | None) -> int | None:
        # Payment and outcome are durable before the first edit. Skip to text on API errors.
        try:
            for frame in FRAMES:
                text = f"{escape(title)}\n<pre>{frame}</pre>\nОткрываем подарок…"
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
        title = f"Попытка №{number} · {ATTEMPT_PRICE} ⭐" if number else "Бесплатная попытка"
        if demo:
            title = "Демо для администратора"
        if self.store.day() == day:
            message_id = await self.animate(uid, title, message_id)
        b = self.store.balance(uid)
        label = "скачивание" if prize == 1 else "скачивания"
        markup = None
        if demo:
            outcome = f"Выпало +{prize}" if prize else "В этот раз без приза"
            text = f"{outcome}. Лимит не менялся."
            markup = action("Повторить демо", "demo")
        elif day != b.day:
            result = f"Выигрыш +{prize} действовал до полуночи." if prize else "Без приза."
            text = f"{day} · {result} Новая попытка — /luck."
        elif number and self.store.receipt(number)["refunded"]:
            text = "Оплата возвращена. Проверьте остаток через /limits."
        else:
            text = (
                f"🎉 +{prize} {label} до 00:00 ({self.store.zone.key})!"
                if prize
                else "В этот раз без приза."
            )
            text += f"\nДоступно скачиваний — {b.remaining}."
            if prize:
                text += "\nПришлите ссылку или нажмите «Продолжить» под плейлистом."
            if b.free_used:
                text += "\nСледующая бесплатная попытка — после полуночи."
            elif not b.unlimited:
                text += "\nДоступна бесплатная попытка на сегодня — /luck."
            if number:
                text += "\nПоддержка — /paysupport."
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
            await self.bot.send_message(uid, "Проверьте статус попытки через /luck или /paysupport.")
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
            await self.bot.send_message(uid, "Кнопка устарела. Откройте /luck заново.")
            return
        kind, day = match.groups()
        if kind == "free":
            prize = self.store.free_attempt(uid, day)
            if prize is None:
                await self.bot.send_message(
                    uid, "Бесплатная попытка недоступна. Текущий результат — /luck."
                )
            else:
                await self.result(uid, day, prize, message_id=message_id)
            return
        if not self.store.can_buy_attempt(uid, day):
            await self.bot.send_message(uid, "Платная попытка сейчас недоступна. Проверьте /luck.")
            return
        if kind == "offer":
            alternative = (
                f"\n\nГарантированное скачивание за {DOWNLOAD_PRICE} ⭐ — /buy."
                if self.store.settings()["download_sales"]
                else ""
            )
            await self.bot.send_message(
                uid,
                f"🍀 Одна попытка за {ATTEMPT_PRICE} ⭐\n\n{RULES} Звёзды списываются и при проигрыше. "
                f"Приз действует до ближайшей полуночи ({self.store.zone.key}). "
                "Вывести приз в деньги или передать его нельзя. Автопродления нет.\n\n"
                f"Условия — /terms. Поддержка и возвраты — /paysupport.{alternative}",
                reply_markup=action(f"Принимаю условия · счёт на {ATTEMPT_PRICE} ⭐", f"buy:{day}"),
            )
            return
        payload = self.store.attempt_invoice(uid, day)
        if not payload:
            await self.bot.send_message(uid, "Обновите меню командой /luck.")
            return
        try:
            await self.bot.send_invoice(
                uid,
                title="Испытать удачу · одна попытка",
                description=f"{RULES} Бонус до 00:00 ({self.store.zone.key}). Разовая оплата, без подписки.",
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="Одна попытка", amount=ATTEMPT_PRICE)],
                start_parameter="luck",
            )
        except TelegramAPIError:
            await self.bot.send_message(uid, "Не удалось выставить счёт. Повторите /luck позже.")
