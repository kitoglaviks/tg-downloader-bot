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

from .i18n import t
from .luck import Luck, rules
from .store import ATTEMPT_PRICE, BONUS, DOWNLOAD_PRICE, FREE, PERIOD, Store

log = logging.getLogger(__name__)
HANDLE = re.compile(r"@([A-Za-z][A-Za-z0-9_]{3,31})")


def download_terms() -> str:
    return t("access.download_terms", download_price=DOWNLOAD_PRICE)


def terms() -> str:
    return t(
        "access.terms",
        free=FREE,
        bonus=BONUS,
        download_terms=download_terms(),
        rules=rules(),
        attempt_price=ATTEMPT_PRICE,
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
            note = t("access.admin_subscription") if b.premium else ""
            if b.credits:
                note += t("access.admin_credits", credits=b.credits)
            await self.send(uid, t("access.admin") + note)
            return
        if b.premium:
            await self.premium(uid)
            return
        cfg = self.store.settings()
        rows = []
        text = t(
            "limits.daily",
            prefix=prefix,
            daily_remaining=b.daily_remaining,
            limit=b.limit,
            zone=self.store.zone.key,
        )
        if b.credits or cfg["download_sales"]:
            text += t("limits.credits", credits=b.credits, remaining=b.remaining)
        if not b.free_used:
            rows.append((t("limits.play"), "plan:luck:open"))
        else:
            text += t("limits.used", wins=b.wins)
            if cfg["wheel_sales"]:
                rows.append((t("limits.again", attempt_price=ATTEMPT_PRICE), f"plan:luck:offer:{b.day}"))
        if cfg["ads"] and not b.bonus:
            text += t(
                "ad.offer", username=cfg["username"], copy=cfg["copy"] or t("ad.default"), bonus=BONUS
            )
            rows.extend(
                [
                    (t("ad.open"), f"https://t.me/{cfg['username']}"),
                    (t("ad.verify", bonus=BONUS), f"plan:claim:{cfg['revision']}"),
                ]
            )
        if cfg["download_sales"] and cfg["contact"]:
            rows.append((t("limits.buy", download_price=DOWNLOAD_PRICE), "plan:download"))
        if cfg["sales"]:
            rows.append((t("limits.premium", price=cfg["price"]), "plan:premium"))
        await self.send(uid, text, *rows)
        if cfg["ads"] and not b.bonus:
            self.store.impression(uid)

    async def claim(self, uid: int, revision: int):
        cfg = self.store.settings()
        balance = self.store.balance(uid)
        if balance.unlimited or balance.bonus:
            await self.limits(uid, t("ad.granted"))
            return
        if not cfg["ads"] or cfg["revision"] != revision:
            await self.limits(uid, t("ad.changed"))
            return
        try:
            channel = await self.bot.get_chat(cfg["channel"], request_timeout=6)
            if (channel.username or "").lower() != cfg["username"].lower():
                await self.send(uid, t("ad.renamed"))
                return
            member = await self.bot.get_chat_member(cfg["channel"], uid, request_timeout=6)
        except TelegramAPIError:
            await self.send(uid, t("ad.error"))
            return
        if not joined(member):
            await self.send(uid, t("ad.join"))
            return
        if self.store.grant(uid, revision):
            await self.send(
                uid,
                t("ad.success", bonus=BONUS, remaining=self.store.balance(uid).remaining),
            )
        else:
            await self.limits(uid, t("ad.stale"))

    async def panel(self, uid: int, note: str = ""):
        self.pending.pop(uid, None)
        cfg = self.store.settings()
        n, views, claims, paying = self.store.stats()
        free, paid, wins = self.store.luck_stats()
        channel = f"@{cfg['username']}" if cfg["channel"] else t("admin.no_channel")
        text = t(
            "admin.panel",
            note=note,
            day=self.store.day(),
            n=n,
            views=views,
            claims=claims,
            paying=paying,
            download_price=DOWNLOAD_PRICE,
            sold=self.store.downloads_sold(),
            downloads=t("admin.enabled") if cfg["download_sales"] else t("admin.disabled"),
            free=free,
            paid=paid,
            wins=wins,
            attempts=t("admin.enabled") if cfg["wheel_sales"] else t("admin.disabled"),
            attempt_price=ATTEMPT_PRICE,
            ads=t("admin.ads_on") if cfg["ads"] else t("admin.ads_off"),
            channel=channel,
            copy=cfg["copy"] or "",
            sales=t("admin.open") if cfg["sales"] else t("admin.closed"),
            price=cfg["price"] or "—",
            contact=cfg["contact"] or t("admin.no_contact"),
        )
        rows = [(t("admin.ad"), "adm:channel")]
        if cfg["channel"]:
            rows.extend(
                [
                    (t("admin.preview"), "adm:preview"),
                    (
                        t("admin.ad_stop") if cfg["ads"] else t("admin.ad_start"),
                        f"adm:ad:{int(not cfg['ads'])}:{cfg['revision']}",
                    ),
                ]
            )
        rows.extend(
            [
                (t("admin.price"), "adm:price"),
                (t("admin.contact"), "adm:contact"),
                (
                    t("admin.download_stop")
                    if cfg["download_sales"]
                    else t("admin.download_start", download_price=DOWNLOAD_PRICE),
                    f"adm:download:{int(not cfg['download_sales'])}",
                ),
                (
                    t("admin.luck_stop")
                    if cfg["wheel_sales"]
                    else t("admin.luck_start", attempt_price=ATTEMPT_PRICE),
                    f"adm:luck:{int(not cfg['wheel_sales'])}",
                ),
                (t("admin.demo"), "plan:luck:open"),
                (
                    t("admin.premium_stop") if cfg["sales"] else t("admin.premium_start"),
                    f"adm:sales:{int(not cfg['sales'])}:{cfg['price']}",
                ),
                (t("admin.refresh"), "adm:home"),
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
                copy = parts[1] if len(parts) > 1 else ""
                if len(copy) > 350:
                    raise ValueError
                chat = await self.channel(m[1])
                self.store.campaign(chat.id, chat.username, copy)
                await self.panel(uid, t("admin.checked"))
            elif kind == "price":
                if not re.fullmatch(r"[0-9]{1,5}", text):
                    raise ValueError
                self.store.price(int(text))
                await self.panel(
                    uid,
                    t("admin.price_changed"),
                )
            else:
                if not HANDLE.fullmatch(text):
                    raise ValueError
                self.store.contact(text)
                await self.panel(uid, t("admin.saved"))
        except (ValueError, TelegramAPIError):
            self.pending[uid] = kind
            await self.send(
                uid,
                {
                    "channel": t("admin.channel_error"),
                    "price": t("admin.price_error"),
                    "contact": t("admin.contact_error"),
                }[kind]
                + t("admin.retry"),
            )

    async def admin_button(self, uid: int, data: str):
        cfg = self.store.settings()
        prompts = {
            "channel": t("admin.channel_prompt"),
            "price": t("admin.price_prompt"),
            "contact": t("admin.contact_prompt"),
        }
        if data in prompts:
            self.pending[uid] = data
            await self.send(uid, prompts[data], (t("button.back"), "adm:home"))
            return
        if data == "preview" and cfg["channel"]:
            await self.send(
                uid,
                t(
                    "ad.preview",
                    username=cfg["username"],
                    copy=cfg["copy"] or t("ad.default"),
                    bonus=BONUS,
                ),
                (t("ad.open"), f"https://t.me/{cfg['username']}"),
                (t("button.back"), "adm:home"),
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
                    await self.panel(uid, t("admin.verify"))
                    return
            if not self.store.toggle_ad(enabled, int(m[2])):
                note = t("admin.changed")
        elif m := re.fullmatch(r"download:([01])", data):
            if not self.store.download_sales(m[1] == "1"):
                note = t("admin.contact_download")
        elif m := re.fullmatch(r"luck:([01])", data):
            if not self.store.luck_sales(m[1] == "1"):
                note = t("admin.contact_luck")
        elif m := re.fullmatch(r"sales:([01]):(\d{1,5})", data):
            if not self.store.sales(m[1] == "1", int(m[2])):
                note = t("admin.contact_premium")
            elif m[1] == "0":
                note = t("admin.paused")
        elif m := re.fullmatch(r"refund:(\d{1,18})", data):
            await self.refund(uid, int(m[1]), True)
            return
        await self.panel(uid, note)

    async def buy_download(self, uid: int, *, confirmed: bool = False):
        b = self.store.balance(uid)
        if b.unlimited:
            await self.send(uid, t("buy.unlimited"))
            return
        cfg = self.store.settings()
        if not cfg["download_sales"] or not cfg["contact"]:
            await self.send(uid, t("buy.closed"))
            return
        if not confirmed:
            await self.send(
                uid,
                t(
                    "buy.offer",
                    download_terms=download_terms(),
                    daily_remaining=b.daily_remaining,
                    credits=b.credits,
                ),
                (t("buy.accept", download_price=DOWNLOAD_PRICE), "plan:download:confirm"),
            )
            return
        payload = self.store.download_invoice(uid)
        if not payload:
            await self.send(uid, t("buy.refresh"))
            return
        try:
            await self.bot.send_invoice(
                uid,
                title=t("buy.title"),
                description=download_terms(),
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label=t("buy.title"), amount=DOWNLOAD_PRICE)],
                start_parameter="download",
            )
        except TelegramAPIError:
            await self.send(uid, t("buy.invoice_error"))

    async def premium(self, uid: int):
        active = self.store.active(uid)
        if uid in self.admins and not active:
            await self.send(uid, t("access.admin") + t("premium.admin"))
            return
        if active:
            rows = [] if active["stopped"] else [(t("premium.stop"), f"plan:stop:{active['id']}")]
            credits = self.store.balance(uid).credits
            note = t("premium.stopped") if active["stopped"] else t("premium.manage")
            if credits:
                note += t("premium.credits", credits=credits)
            await self.send(
                uid,
                (t("access.admin") + "\n" if uid in self.admins else "")
                + t(
                    "premium.active",
                    expires=self.when(active["expires"]),
                    id=active["id"],
                    amount=active["amount"],
                    note=note,
                ),
                *rows,
            )
            return
        cfg = self.store.settings()
        if not cfg["sales"]:
            await self.send(uid, t("premium.closed"))
            return
        await self.send(
            uid,
            t("premium.offer", price=cfg["price"], terms=terms(), contact=cfg["contact"]),
            (t("premium.accept"), f"plan:buy:{cfg['price']}"),
        )

    async def invoice(self, uid: int, amount: int):
        cfg = self.store.settings()
        if uid in self.admins or not cfg["sales"] or amount != cfg["price"] or self.store.active(uid):
            await self.premium(uid)
            return
        payload = self.store.invoice(uid, amount)
        try:
            url = await self.bot.create_invoice_link(
                title=t("premium.title"),
                description=t("premium.description"),
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="Premium", amount=amount)],
                subscription_period=PERIOD,
            )
        except TelegramAPIError:
            await self.send(uid, t("premium.error"))
            return
        await self.send(
            uid,
            t("premium.invoice"),
            (t("premium.subscribe", amount=amount), url),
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
            error_message=None if ok else t("payment.invalid", command=command),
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
            await self.send(uid, t("payment.unmatched"))
        elif status == "spin":
            await self.luck.paid(uid, p.telegram_payment_charge_id)
        elif status == "download":
            receipt = self.store.db.execute(
                "SELECT id,refunded FROM charges WHERE charge=?", (p.telegram_payment_charge_id,)
            ).fetchone()
            if receipt["refunded"]:
                await self.send(uid, t("payment.refunded"))
                return
            await self.send(
                uid,
                t(
                    "payment.download",
                    id=receipt["id"],
                    download_price=DOWNLOAD_PRICE,
                    credits=self.store.balance(uid).credits,
                ),
            )
        elif status == "paid":
            receipt = self.store.db.execute(
                "SELECT id FROM charges WHERE charge=?", (p.telegram_payment_charge_id,)
            ).fetchone()
            await self.send(
                uid,
                t(
                    "payment.premium",
                    id=receipt["id"],
                    expires=self.when(p.subscription_expiration_date),
                ),
            )
        else:
            await self.send(uid, t("payment.refund"))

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
                await self.send(uid, t("premium.unconfirmed"))
                return
        except TelegramAPIError:
            await self.send(
                uid,
                t("premium.stop_error"),
            )
            return
        self.store.stop(row["payload"])
        await self.premium(uid)

    async def refund(self, uid: int, number: int, confirmed: bool):
        row = self.store.receipt(number)
        if not row or row["refunded"]:
            await self.send(uid, t("refund.missing"))
            return
        if not confirmed:
            if row["payload"].startswith("download_"):
                credit = self.store.db.execute(
                    "SELECT spent FROM download_credits WHERE receipt=?", (number,)
                ).fetchone()
                effect = t("refund.used") if credit and credit["spent"] else t("refund.credit")
            elif row["payload"].startswith("spin_"):
                effect = t("refund.luck")
            else:
                effect = t("refund.premium")
            await self.send(
                uid,
                t("refund.prompt", amount=row["amount"], number=number, uid=row["uid"], effect=effect),
                (t("refund.confirm"), f"adm:refund:{number}"),
                (t("button.back"), "adm:home"),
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
            t("refund.success") if ok else t("refund.error"),
        )

    async def message(self, uid: int, text: str, cmd: str) -> bool:
        if cmd == "/admin" or cmd == "/refund":
            if uid not in self.admins:
                await self.send(uid, t("admin.only"))
            elif cmd == "/admin":
                await self.panel(uid)
            elif m := re.fullmatch(r"/refund\s+(\d{1,18})", text):
                await self.refund(uid, int(m[1]), False)
            else:
                await self.send(uid, t("refund.usage"))
        elif uid in self.admins and uid in self.pending and not text.startswith("/") and text:
            await self.edit(uid, text)
        elif cmd == "/cancel" and uid in self.pending:
            self.pending.pop(uid, None)
            await self.send(uid, t("admin.cancelled"))
        elif cmd == "/limits":
            await self.limits(uid)
        elif cmd == "/buy":
            await self.buy_download(uid)
        elif cmd in {"/luck", "/wheel"}:  # Existing chat history may still contain the old command.
            await self.luck.show(uid)
        elif cmd == "/premium":
            await self.premium(uid)
        elif cmd == "/terms":
            await self.send(uid, terms())
        elif cmd == "/privacy":
            await self.send(uid, t("access.privacy"))
        elif cmd in {"/paysupport", "/support"}:
            name = self.store.settings()["contact"]
            await self.send(
                uid,
                t("support.contact", name=name) if name else t("support.missing"),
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
            await self.bot.answer_callback_query(cb.id, text=t("error.forbidden"), show_alert=True)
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
