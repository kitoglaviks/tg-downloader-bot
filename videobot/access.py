"""Private Telegram UI for sponsorship, quota, and recurring Stars subscriptions."""

import logging
import re
from contextlib import suppress
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import GetUpdates
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from .luck import RULES, Luck
from .store import ATTEMPT_PRICE, BONUS, DOWNLOAD_PRICE, FREE, PERIOD, Store

log = logging.getLogger(__name__)
HANDLE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")
ADMIN_ACCESS = "♾ Вы администратор. Скачивания без дневного лимита и рекламы."
DOWNLOAD_TERMS = (
    f"Одно скачивание за {DOWNLOAD_PRICE} ⭐. Разовая оплата без автопродления. "
    "Покупка не сгорает в полночь. Сначала расходуются дневной лимит и бонусы. "
    "Купленное скачивание списывается только после успешной отправки. "
    "В плейлисте каждый файл считается отдельно."
)
TERMS = (
    "У администраторов нет дневного лимита. "
    f"Бесплатно — {FREE} скачиваний в сутки, включая повторы. Ошибки и отмена до отправки бесплатны. "
    "Для плейлиста каждый отправленный ролик или аудиофайл считается отдельно. "
    "Все фото одного поста за одно нажатие считаются одной отправкой, MP3 — отдельной. "
    f"Во время акции за подписку на канал можно получить ещё {BONUS} скачиваний до полуночи, "
    "один раз в день.\n\n"
    f"Покупка через /buy. {DOWNLOAD_TERMS}\n\n"
    f"Испытать удачу — /luck. Одна бесплатная попытка в день. {RULES} "
    f"При открытых продажах следующая попытка стоит {ATTEMPT_PRICE} ⭐, без автопродления. "
    "Оплачивается попытка, выигрыш не гарантирован. Призы суммируются до полуночи по времени "
    "бота (/limits). Обменять их на деньги или передать нельзя.\n\n"
    "Premium снимает дневную квоту и убирает рекламу. Ограничения на размер, "
    "доступность ролика и один активный запрос остаются. Оплата в Stars каждые 30 дней. "
    "Отключить автопродление можно в /premium. Доступ сохранится до конца оплаченного срока.\n\n"
    "Используйте только материалы, которые вам разрешено скачивать и преобразовывать. "
    "Поддержка и запросы на возврат — /paysupport. Данные — /privacy."
)
PRIVACY = (
    "Для квот и статистики бот хранит числовой Telegram ID, результаты попыток, дневные счётчики и ID канала бонуса "
    "за сегодня и 30 прошлых дней. При проверке подписки бот запрашивает у Telegram статус участия. "
    "Для учёта покупок, подписки и возвратов в базе остаются сведения о счетах, платежах "
    "и использовании купленных скачиваний. "
    "Ссылки на ролики и названия в базу не записываются. Меню и идентификаторы готовых файлов "
    "хранятся в памяти до 10 минут после использования. Для обработки ссылки бот обращается к площадке. "
    "Временные файлы удаляются после обработки. Отправленные файлы остаются в Telegram. "
    "По вопросам о данных напишите в /paysupport."
)


def buttons(*rows: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=text, url=value)
                if value.startswith("https://")
                else InlineKeyboardButton(text=text, callback_data=value)
            ]
            for text, value in rows
        ]
    )


def joined(member) -> bool:
    return member.status in {"member", "creator", "administrator"} or (
        member.status == "restricted" and member.is_member
    )


class Access:
    def __init__(self, bot: Bot, store: Store, admins: set[int], allowed: set[int]):
        self.bot = bot
        self.store = store
        self.store.admins = frozenset(admins)
        self.luck = Luck(bot, store)
        self.allowed = allowed
        self.pending: dict[int, str] = {}
        self.receipts: dict[tuple[int, int], str] = {}

    async def persist_receipts(self, make_request, bot, method):
        """Commit payment events before polling can confirm their update IDs."""
        result = await make_request(bot, method)
        if isinstance(method, GetUpdates):
            for update in result:
                msg = update.message
                if not msg or msg.chat.type != "private":
                    continue
                payment = msg.successful_payment or msg.refunded_payment
                if payment:
                    status = self.store.payment(msg.chat.id, payment, bool(msg.refunded_payment))
                    self.receipts.setdefault((msg.chat.id, msg.message_id), status)
        return result

    @property
    def admins(self) -> frozenset[int]:
        return self.store.admins

    def permitted(self, uid: int) -> bool:
        return not self.allowed or uid in self.allowed or uid in self.admins

    def when(self, ts: int) -> str:
        return datetime.fromtimestamp(ts, self.store.zone).strftime("%d.%m.%Y %H:%M %Z")

    async def send(self, uid: int, text: str, *rows: tuple[str, str]):
        await self.bot.send_message(uid, text, reply_markup=buttons(*rows) if rows else None)

    async def limits(self, uid: int, prefix: str = ""):
        b = self.store.balance(uid)
        if b.admin:
            note = "\nУправление действующей платной подпиской — /premium." if b.premium else ""
            if b.credits:
                note += f"\nКупленных скачиваний в запасе — {b.credits}. Пока действует безлимит, они сохраняются."
            await self.send(uid, ADMIN_ACCESS + note)
            return
        if b.premium:
            await self.premium(uid)
            return
        cfg = self.store.settings()
        rows = []
        text = f"{prefix}Дневной остаток — {b.daily_remaining} из {b.limit}.\nСброс в 00:00 ({self.store.zone.key})."
        if b.credits or cfg["download_sales"]:
            text += f"\nКупленные скачивания без срока действия — {b.credits}.\nВсего доступно — {b.remaining}."
        if not b.free_used:
            rows.append(("🍀 Выиграть 1–3 скачивания · бесплатно", "plan:luck:open"))
        else:
            text += f"\n🍀 Бесплатная попытка использована. Выиграно скачиваний — {b.wins}."
            if cfg["wheel_sales"]:
                rows.append((f"🍀 Ещё одна попытка · {ATTEMPT_PRICE} ⭐", f"plan:luck:offer:{b.day}"))
        if cfg["ads"] and not b.bonus:
            text += (
                f"\n\nРеклама · @{cfg['username']}\n{cfg['copy']}\n"
                f"Подпишитесь и подтвердите участие, чтобы получить ещё {BONUS} скачиваний сегодня."
            )
            rows.extend(
                [
                    ("Перейти в канал", f"https://t.me/{cfg['username']}"),
                    (f"Проверить подписку · +{BONUS}", f"plan:claim:{cfg['revision']}"),
                ]
            )
        if cfg["download_sales"] and cfg["contact"]:
            rows.append((f"Купить 1 скачивание · {DOWNLOAD_PRICE} ⭐", "plan:download"))
        if cfg["sales"]:
            rows.append((f"Premium · {cfg['price']} ⭐ за 30 дней", "plan:premium"))
        await self.send(uid, text, *rows)
        if cfg["ads"] and not b.bonus:
            self.store.impression(uid)

    async def claim(self, uid: int, revision: int):
        cfg = self.store.settings()
        balance = self.store.balance(uid)
        if balance.unlimited or balance.bonus:
            await self.limits(uid, "Бонус уже учтён. ")
            return
        if not cfg["ads"] or cfg["revision"] != revision:
            await self.limits(uid, "Условия изменились. ")
            return
        try:
            channel = await self.bot.get_chat(cfg["channel"], request_timeout=6)
            if (channel.username or "").lower() != cfg["username"].lower():
                await self.send(uid, "Адрес канала изменился. Сообщите администратору.")
                return
            member = await self.bot.get_chat_member(cfg["channel"], uid, request_timeout=6)
        except TelegramAPIError:
            await self.send(uid, "Не удалось проверить участие. Попробуйте позже. Бонус не списан.")
            return
        if not joined(member):
            await self.send(uid, "Подписка пока не подтверждена. Вступите в канал и повторите проверку.")
            return
        if self.store.grant(uid, revision):
            await self.send(
                uid,
                f"Начислено +{BONUS} скачиваний до полуночи. Осталось {self.store.balance(uid).remaining}. "
                "Пришлите ссылку или выберите формат в предыдущем меню.",
            )
        else:
            await self.limits(uid, "Условия изменились или бонус уже выдан. ")

    async def panel(self, uid: int, note: str = ""):
        self.pending.pop(uid, None)
        cfg = self.store.settings()
        n, views, claims, paying = self.store.stats()
        free, paid, wins = self.store.luck_stats()
        channel = f"@{cfg['username']}" if cfg["channel"] else "не задан"
        text = (
            f"{note}Управление ботом\n\nСегодня · {self.store.day()}\n"
            f"Успешных скачиваний — {n}\nУвидели рекламу — {views} чел.\nПолучили бонус — {claims} чел.\n"
            f"Активных Premium — {paying}\n\n"
            f"Разовые скачивания · {DOWNLOAD_PRICE} ⭐ · продано сегодня — {self.store.downloads_sold()}\n"
            f"Продажи скачиваний {'включены' if cfg['download_sales'] else 'выключены'}\n\n"
            f"🍀 Попытки за сегодня · бесплатных {free}, платных {paid}, выигрышей {wins}\n"
            f"Платные попытки {'включены' if cfg['wheel_sales'] else 'выключены'} · {ATTEMPT_PRICE} ⭐\n\n"
            f"Реклама {'включена' if cfg['ads'] else 'выключена'} · {channel}\n{cfg['copy'] or ''}\n\n"
            f"Новые подписки {'открыты' if cfg['sales'] else 'закрыты'} · {cfg['price'] or '—'} ⭐ / 30 дней\n"
            f"Поддержка — {cfg['contact'] or 'не задана'}"
        )
        rows = [("Канал и текст рекламы", "adm:channel")]
        if cfg["channel"]:
            rows.extend(
                [
                    ("Предпросмотр", "adm:preview"),
                    (
                        "Остановить рекламу" if cfg["ads"] else "Запустить рекламу",
                        f"adm:ad:{int(not cfg['ads'])}:{cfg['revision']}",
                    ),
                ]
            )
        rows.extend(
            [
                ("Цена Premium", "adm:price"),
                ("Контакт поддержки", "adm:contact"),
                (
                    "Отключить продажу скачиваний"
                    if cfg["download_sales"]
                    else f"Включить скачивания за {DOWNLOAD_PRICE} ⭐",
                    f"adm:download:{int(not cfg['download_sales'])}",
                ),
                (
                    "Отключить платные попытки"
                    if cfg["wheel_sales"]
                    else f"Включить попытки за {ATTEMPT_PRICE} ⭐",
                    f"adm:luck:{int(not cfg['wheel_sales'])}",
                ),
                ("Испытать удачу · демо", "plan:luck:open"),
                (
                    "Приостановить продажи Premium" if cfg["sales"] else "Открыть продажи Premium",
                    f"adm:sales:{int(not cfg['sales'])}:{cfg['price']}",
                ),
                ("Обновить статистику", "adm:home"),
            ]
        )
        await self.send(uid, text, *rows)

    async def channel(self, name: str):
        chat = await self.bot.get_chat("@" + name, request_timeout=6)
        if chat.type != "channel" or not chat.username or chat.username.lower() != name.lower():
            raise ValueError
        me = await self.bot.get_chat_member(chat.id, self.bot.id, request_timeout=6)
        if me.status not in {"administrator", "creator"}:
            raise ValueError
        return chat

    async def edit(self, uid: int, text: str):
        kind = self.pending.pop(uid)
        try:
            if kind == "channel":
                parts = text.strip().split(maxsplit=1)
                if not parts or not (m := HANDLE.fullmatch(parts[0])):
                    raise ValueError
                copy = parts[1] if len(parts) > 1 else "Канал партнёра"
                if len(copy) > 350:
                    raise ValueError
                chat = await self.channel(m[1])
                self.store.campaign(chat.id, chat.username, copy)
                await self.panel(uid, "Канал проверен. Посмотрите объявление перед запуском.\n\n")
            elif kind == "price":
                if not re.fullmatch(r"[0-9]{1,5}", text):
                    raise ValueError
                self.store.price(int(text))
                await self.panel(
                    uid,
                    "Цена изменена. Откройте продажи для новых подписок. Действующие сохраняют условия.\n\n",
                )
            else:
                if not HANDLE.fullmatch(text):
                    raise ValueError
                self.store.contact(text)
                await self.panel(uid, "Контакт сохранён.\n\n")
        except (ValueError, TelegramAPIError):
            self.pending[uid] = kind
            await self.send(
                uid,
                {
                    "channel": "Проверьте @имя публичного канала, права администратора у бота и текст до 350 символов.",
                    "price": "Введите целое число от 1 до 10 000.",
                    "contact": "Введите @имя пользователя поддержки.",
                }[kind]
                + " Повторите ввод или отправьте /admin.",
            )

    async def admin_button(self, uid: int, data: str):
        cfg = self.store.settings()
        prompts = {
            "channel": "Добавьте бота в администраторы публичного канала. Отправьте @имя и текст до 350 символов одним сообщением. Замена канала остановит текущую рекламу.",
            "price": "Укажите цену в Stars за 30 дней, от 1 до 10 000. Изменение приостановит новые продажи до подтверждения.",
            "contact": "Отправьте публичное @имя, по которому можно связаться с поддержкой.",
        }
        if data in prompts:
            self.pending[uid] = data
            await self.send(uid, prompts[data], ("Назад", "adm:home"))
            return
        if data == "preview" and cfg["channel"]:
            await self.send(
                uid,
                f"Реклама · @{cfg['username']}\n{cfg['copy']}\nПодпишитесь и подтвердите участие, чтобы получить ещё {BONUS} скачиваний сегодня.",
                ("Перейти в канал", f"https://t.me/{cfg['username']}"),
                ("Назад", "adm:home"),
            )
            return
        note = ""
        if m := re.fullmatch(r"ad:([01]):(\d{1,15})", data):
            enabled = m[1] == "1"
            if enabled and cfg["username"]:
                try:
                    if (await self.channel(cfg["username"])).id != cfg["channel"]:
                        raise ValueError
                except (TelegramAPIError, ValueError):
                    await self.panel(uid, "Проверьте имя канала и права бота.\n\n")
                    return
            if not self.store.toggle_ad(enabled, int(m[2])):
                note = "Настройки обновились. Проверьте канал.\n\n"
        elif m := re.fullmatch(r"download:([01])", data):
            if not self.store.download_sales(m[1] == "1"):
                note = "Для продажи скачиваний сначала укажите контакт поддержки.\n\n"
        elif m := re.fullmatch(r"luck:([01])", data):
            if not self.store.luck_sales(m[1] == "1"):
                note = "Для платных попыток сначала укажите контакт поддержки.\n\n"
        elif m := re.fullmatch(r"sales:([01]):(\d{1,5})", data):
            if not self.store.sales(m[1] == "1", int(m[2])):
                note = "Сначала задайте цену и контакт поддержки, затем подтвердите актуальную цену.\n\n"
            elif m[1] == "0":
                note = "Продажи Premium остановлены. Действующие подписки сохраняются.\n\n"
        elif m := re.fullmatch(r"refund:(\d{1,18})", data):
            await self.refund(uid, int(m[1]), True)
            return
        await self.panel(uid, note)

    async def buy_download(self, uid: int, *, confirmed: bool = False):
        b = self.store.balance(uid)
        if b.unlimited:
            await self.send(uid, "У вас уже безлимитные скачивания. Покупка не нужна.")
            return
        cfg = self.store.settings()
        if not cfg["download_sales"] or not cfg["contact"]:
            await self.send(uid, "Продажа скачиваний сейчас закрыта. Проверить остаток — /limits.")
            return
        if not confirmed:
            await self.send(
                uid,
                f"{DOWNLOAD_TERMS}\n\nДневной остаток — {b.daily_remaining}. "
                f"Купленных скачиваний в запасе — {b.credits}.\n"
                "Счёт действует 15 минут. Условия — /terms. Поддержка — /paysupport.",
                (f"Принимаю условия · счёт на {DOWNLOAD_PRICE} ⭐", "plan:download:confirm"),
            )
            return
        payload = self.store.download_invoice(uid)
        if not payload:
            await self.send(uid, "Обновите предложение командой /buy.")
            return
        try:
            await self.bot.send_invoice(
                uid,
                title="Одно скачивание",
                description=DOWNLOAD_TERMS,
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="Одно скачивание", amount=DOWNLOAD_PRICE)],
                start_parameter="download",
            )
        except TelegramAPIError:
            await self.send(uid, "Не удалось выставить счёт. Повторите /buy позже.")

    async def premium(self, uid: int):
        active = self.store.active(uid)
        if uid in self.admins and not active:
            await self.send(uid, ADMIN_ACCESS + "\nПокупать Premium не нужно.")
            return
        if active:
            rows = [] if active["stopped"] else [("Отключить продление", f"plan:stop:{active['id']}")]
            credits = self.store.balance(uid).credits
            note = (
                "Продление отключено."
                if active["stopped"]
                else "Управление продлением доступно и в Telegram."
            )
            if credits:
                note += f"\nКупленных скачиваний в запасе — {credits}. На время Premium они сохраняются."
            await self.send(
                uid,
                (ADMIN_ACCESS + "\n" if uid in self.admins else "")
                + f"Premium до {self.when(active['expires'])}. Без дневной квоты и рекламы.\n"
                f"Оплата №{active['id']} · {active['amount']} ⭐ за 30 дней. {note}",
                *rows,
            )
            return
        cfg = self.store.settings()
        if not cfg["sales"]:
            await self.send(uid, "Сейчас новые подписки закрыты. Бесплатный остаток — /limits.")
            return
        await self.send(
            uid,
            f"Premium · {cfg['price']} ⭐ каждые 30 дней\n\n{TERMS}\n\n"
            f"Поддержка — {cfg['contact']}. Подтвердите условия, чтобы получить счёт.",
            ("Принимаю условия · получить счёт", f"plan:buy:{cfg['price']}"),
        )

    async def invoice(self, uid: int, amount: int):
        cfg = self.store.settings()
        if uid in self.admins or not cfg["sales"] or amount != cfg["price"] or self.store.active(uid):
            await self.premium(uid)
            return
        payload = self.store.invoice(uid, amount)
        try:
            url = await self.bot.create_invoice_link(
                title="Premium на 30 дней",
                description="Без дневной квоты и рекламы. Автопродление каждые 30 дней. Управление в /premium.",
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="Premium", amount=amount)],
                subscription_period=PERIOD,
            )
        except TelegramAPIError:
            await self.send(uid, "Не удалось открыть оплату. Повторите /premium позже.")
            return
        await self.send(
            uid,
            "Персональный счёт действителен 15 минут. Автопродление каждые 30 дней.",
            (f"Оформить за {amount} ⭐", url),
        )

    async def checkout(self, query: PreCheckoutQuery):
        uid = query.from_user.id
        ok = (
            uid not in self.admins
            and self.permitted(uid)
            and self.store.approve(
                uid, query.invoice_payload, query.currency, query.total_amount, query.id
            )
        )
        command = {"spin": "/luck", "download": "/buy"}.get(
            query.invoice_payload.partition("_")[0], "/premium"
        )
        await self.bot.answer_pre_checkout_query(
            query.id,
            ok=ok,
            error_message=None
            if ok
            else f"Счёт устарел, уже оплачен или недоступен. Проверьте {command}.",
        )

    async def payment(self, message: Message):
        uid = message.chat.id
        p = message.successful_payment or message.refunded_payment
        status = self.receipts.pop((uid, message.message_id), None)
        if status is None:
            status = self.store.payment(uid, p, bool(message.refunded_payment))
        if status == "duplicate":
            return
        if status == "invalid":
            log.error("Не удалось сопоставить платёж. Нужна сверка с журналом Stars.")
            await self.send(
                uid, "Не удалось сопоставить платёж. Сохраните чек и обратитесь в /paysupport."
            )
        elif status == "spin":
            await self.luck.paid(uid, p.telegram_payment_charge_id)
        elif status == "download":
            receipt = self.store.db.execute(
                "SELECT id,refunded FROM charges WHERE charge=?", (p.telegram_payment_charge_id,)
            ).fetchone()
            if receipt["refunded"]:
                await self.send(uid, "Оплата уже возвращена. Проверить остаток — /limits.")
                return
            await self.send(
                uid,
                f"Оплата №{receipt['id']} · {DOWNLOAD_PRICE} ⭐. Начислено +1 скачивание без срока действия.\n"
                f"Купленных скачиваний в запасе — {self.store.balance(uid).credits}.\n"
                "Пришлите ссылку или нажмите «Продолжить» под плейлистом.\n"
                "Остаток — /limits. Помощь — /paysupport.",
            )
        elif status == "paid":
            receipt = self.store.db.execute(
                "SELECT id FROM charges WHERE charge=?", (p.telegram_payment_charge_id,)
            ).fetchone()
            await self.send(
                uid,
                f"Оплата №{receipt['id']} получена. Premium до {self.when(p.subscription_expiration_date)}. "
                "Управление подпиской — /premium. Пришлите ссылку на ролик.",
            )
        else:
            await self.send(uid, "Возврат зарегистрирован. Текущий доступ — /limits.")

    async def stop(self, uid: int, number: int):
        row = self.store.active(uid)
        if not row or row["id"] != number or row["stopped"]:
            await self.premium(uid)
            return
        try:
            if not await self.bot.edit_user_star_subscription(
                user_id=uid,
                telegram_payment_charge_id=row["first_charge"] or row["charge"],
                is_canceled=True,
            ):
                await self.send(uid, "Telegram не подтвердил отмену. Обратитесь в /paysupport.")
                return
        except TelegramAPIError:
            await self.send(
                uid,
                "Не удалось отключить продление. Проверьте подписки в Telegram или напишите в /paysupport.",
            )
            return
        self.store.stop(row["payload"])
        await self.premium(uid)

    async def refund(self, uid: int, number: int, confirmed: bool):
        row = self.store.receipt(number)
        if not row or row["refunded"]:
            await self.send(uid, "Платёж не найден или уже возвращён.")
            return
        if not confirmed:
            if row["payload"].startswith("download_"):
                credit = self.store.db.execute(
                    "SELECT spent FROM download_credits WHERE receipt=?", (number,)
                ).fetchone()
                effect = (
                    "Скачивание уже использовано. Другие покупки и дневной лимит сохранятся."
                    if credit and credit["spent"]
                    else "Это скачивание будет удалено из запаса."
                )
            elif row["payload"].startswith("spin_"):
                effect = "Бонус этой попытки перестанет учитываться в дневном лимите."
            else:
                effect = "Оплаченный период будет аннулирован. Автопродление отключается отдельно."
            await self.send(
                uid,
                f"Вернуть {row['amount']} ⭐ за платёж №{number} пользователю {row['uid']}? {effect}",
                ("Подтвердить возврат", f"adm:refund:{number}"),
                ("Назад", "adm:home"),
            )
            return
        try:
            ok = await self.bot.refund_star_payment(
                user_id=row["uid"], telegram_payment_charge_id=row["charge"]
            )
        except TelegramAPIError:
            ok = False
        if ok:
            self.store.refund_row(row["payload"], row["charge"])
        await self.send(
            uid,
            "Возврат подтверждён."
            if ok
            else "Нет подтверждения. Сверьте операцию в Telegram перед повтором.",
        )

    async def message(self, uid: int, text: str, cmd: str) -> bool:
        if cmd == "/admin" or cmd == "/refund":
            if uid not in self.admins:
                await self.send(uid, "Эта команда доступна администратору.")
            elif cmd == "/admin":
                await self.panel(uid)
            elif m := re.fullmatch(r"/refund\s+(\d{1,18})", text):
                await self.refund(uid, int(m[1]), False)
            else:
                await self.send(uid, "Укажите номер платежа из чека бота, например /refund 17.")
        elif uid in self.admins and uid in self.pending and not text.startswith("/") and text:
            await self.edit(uid, text)
        elif cmd == "/cancel" and uid in self.pending:
            self.pending.pop(uid, None)
            await self.send(uid, "Изменение отменено.")
        elif cmd == "/limits":
            await self.limits(uid)
        elif cmd == "/buy":
            await self.buy_download(uid)
        elif cmd in {"/luck", "/wheel"}:  # Existing chat history may still contain the old command.
            await self.luck.show(uid)
        elif cmd == "/premium":
            await self.premium(uid)
        elif cmd == "/terms":
            await self.send(uid, TERMS)
        elif cmd == "/privacy":
            await self.send(uid, PRIVACY)
        elif cmd in {"/paysupport", "/support"}:
            name = self.store.settings()["contact"]
            await self.send(
                uid,
                f"Напишите {name}. Укажите номер оплаты из сообщения бота, дату и сумму. Не отправляйте пароли или коды."
                if name
                else "Контакт поддержки ещё не задан. Новые продажи закрыты.",
            )
        else:
            return False
        return True

    async def callback(self, cb: CallbackQuery) -> bool:
        data = cb.data or ""
        if not data.startswith(("adm:", "plan:")):
            return False
        uid = cb.from_user.id
        if (
            not cb.message
            or cb.message.chat.type != "private"
            or cb.message.chat.id != uid
            or (data.startswith("adm:") and uid not in self.admins)
            or (not self.permitted(uid) and not data.startswith("plan:stop:"))
        ):
            await self.bot.answer_callback_query(cb.id, text="Нет доступа", show_alert=True)
            return True
        with suppress(TelegramAPIError):
            await self.bot.answer_callback_query(cb.id)
        if data.startswith("adm:"):
            await self.admin_button(uid, data[4:])
        elif data.startswith("plan:luck:"):
            await self.luck.callback(uid, data.removeprefix("plan:luck:"), cb.message.message_id)
        elif data.startswith("plan:wheel:"):
            # Never spend an attempt or issue an invoice from an obsolete button.
            await self.luck.show(uid)
        elif data == "plan:premium":
            await self.premium(uid)
        elif data in {"plan:download", "plan:download:confirm"}:
            await self.buy_download(uid, confirmed=data == "plan:download:confirm")
        elif m := re.fullmatch(r"plan:(claim|buy|stop):(\d{1,18})", data):
            await {"claim": self.claim, "buy": self.invoice, "stop": self.stop}[m[1]](uid, int(m[2]))
        return True
