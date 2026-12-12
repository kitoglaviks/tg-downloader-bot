"""Small, durable single-instance ledger. No media URLs or titles are stored here."""

import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

FREE = 3
BONUS = 3
PERIOD = 30 * 86400
INVOICE_TTL = 900


@dataclass(frozen=True)
class Balance:
    day: str
    used: int
    bonus: bool
    premium: bool

    @property
    def remaining(self) -> int:
        return max(0, FREE + BONUS * self.bonus - self.used)

    @property
    def allowed(self) -> bool:
        return self.premium or self.remaining > 0


class Store:
    def __init__(self, path: str = ":memory:", timezone: str = "Europe/Moscow", clock=time.time):
        self.zone = ZoneInfo(timezone)
        self.clock = clock
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1), price INTEGER NOT NULL DEFAULT 0,
                sales INTEGER NOT NULL DEFAULT 0, contact TEXT NOT NULL DEFAULT '',
                channel INTEGER, username TEXT, copy TEXT, ads INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO settings(id) VALUES(1);
            CREATE TABLE IF NOT EXISTS daily (
                day TEXT NOT NULL, uid INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0,
                paid INTEGER NOT NULL DEFAULT 0, bonus_channel INTEGER, shown INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,uid)
            );
            CREATE TABLE IF NOT EXISTS invoices (
                payload TEXT PRIMARY KEY, uid INTEGER NOT NULL, amount INTEGER NOT NULL,
                created INTEGER NOT NULL, approved INTEGER, query TEXT,
                first_charge TEXT, stopped INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS invoice_user ON invoices(uid,approved);
            CREATE TABLE IF NOT EXISTS charges (
                id INTEGER PRIMARY KEY AUTOINCREMENT, charge TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL REFERENCES invoices(payload), expires INTEGER NOT NULL,
                refunded INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS charge_invoice ON charges(payload,expires);
        """)
        self.clean()

    def now(self) -> int:
        return int(self.clock())

    def day(self, offset: int = 0) -> str:
        return (
            datetime.fromtimestamp(self.now(), self.zone).date() + timedelta(days=offset)
        ).isoformat()

    def clean(self):
        with self.db:
            self.db.execute("DELETE FROM daily WHERE day < ?", (self.day(-30),))
            self.db.execute(
                """DELETE FROM invoices WHERE created < ? AND approved IS NULL
                            AND NOT EXISTS(SELECT 1 FROM charges WHERE payload=invoices.payload)""",
                (self.now() - 7 * 86400,),
            )

    def settings(self):
        return self.db.execute("SELECT * FROM settings WHERE id=1").fetchone()

    def campaign(self, channel: int, username: str, text: str):
        with self.db:
            self.db.execute(
                """UPDATE settings SET channel=?,username=?, copy=?, ads=0,
                            revision=revision+1""",
                (channel, username, text),
            )

    def toggle_ad(self, enabled: bool, revision: int) -> bool:
        with self.db:
            return (
                self.db.execute(
                    """UPDATE settings SET ads=?, revision=revision+1
                WHERE revision=? AND channel IS NOT NULL""",
                    (enabled, revision),
                ).rowcount
                == 1
            )

    def price(self, price: int):
        if not 1 <= price <= 10000:
            raise ValueError("Invalid Stars price")
        with self.db:
            self.db.execute("UPDATE settings SET price=?,sales=0", (price,))

    def contact(self, contact: str):
        with self.db:
            self.db.execute("UPDATE settings SET contact=?", (contact,))

    def sales(self, enabled: bool, price: int) -> bool:
        with self.db:
            return (
                self.db.execute(
                    """UPDATE settings SET sales=?
                    WHERE ?=0 OR (price=? AND price>0 AND contact<>'')""",
                    (enabled, enabled, price),
                ).rowcount
                == 1
            )

    def active(self, uid: int):
        return self.db.execute(
            """SELECT i.*,c.expires,c.id,c.charge FROM invoices i
                JOIN charges c ON i.payload=c.payload WHERE i.uid=? AND c.expires>?
                AND NOT c.refunded ORDER BY c.expires DESC, c.id DESC LIMIT 1""",
            (uid, self.now()),
        ).fetchone()

    def balance(self, uid: int) -> Balance:
        day = self.day()
        row = self.db.execute("SELECT * FROM daily WHERE uid=? AND day=?", (uid, day)).fetchone()
        return Balance(
            day,
            row["used"] if row else 0,
            bool(row and row["bonus_channel"] is not None),
            self.active(uid) is not None,
        )

    def delivered(self, uid: int, balance: Balance):
        # The bot allows one active task per user. Only a successful Telegram delivery consumes it.
        with self.db:
            self.db.execute(
                """INSERT INTO daily(day,uid,used,paid) VALUES (?,?,?,?)
                ON CONFLICT(day,uid) DO UPDATE SET used=used+excluded.used, paid=paid+excluded.paid""",
                (balance.day, uid, int(not balance.premium), int(balance.premium)),
            )

    def impression(self, uid: int):
        with self.db:
            self.db.execute(
                """INSERT INTO daily(day,uid,shown) VALUES (?,?,1)
                ON CONFLICT(day,uid) DO UPDATE SET shown=1""",
                (self.day(), uid),
            )

    def grant(self, uid: int, revision: int) -> bool:
        # Atomic even for two callbacks interleaved while getChatMember is running.
        with self.db:
            return (
                self.db.execute(
                    """INSERT INTO daily(day,uid,bonus_channel)
                SELECT ?,?,channel FROM settings WHERE ads=1 AND revision=? AND channel IS NOT NULL
                ON CONFLICT(day,uid) DO UPDATE SET bonus_channel=excluded.bonus_channel
                WHERE daily.bonus_channel IS NULL""",
                    (self.day(), uid, revision),
                ).rowcount
                == 1
            )

    def stats(self):
        today = self.db.execute(
            """SELECT COALESCE(SUM(used+paid),0), COALESCE(SUM(shown),0),
            COUNT(bonus_channel) FROM daily WHERE day=?""",
            (self.day(),),
        ).fetchone()
        active = self.db.execute(
            """SELECT COUNT(DISTINCT i.uid) FROM invoices i JOIN charges c
             ON c.payload=i.payload WHERE NOT c.refunded AND c.expires>?""",
            (self.now(),),
        ).fetchone()[0]
        return (*today, active)

    def invoice(self, uid: int, amount: int) -> str:
        payload = "pro_" + secrets.token_urlsafe(22)
        with self.db:
            self.db.execute(
                "INSERT INTO invoices(payload,uid,amount,created) VALUES(?,?,?,?)",
                (payload, uid, amount, self.now()),
            )
        return payload

    def approve(self, uid: int, payload: str, currency: str, amount: int, query: str) -> bool:
        if currency != "XTR" or self.active(uid):
            return False
        now = self.now()
        with self.db:
            # One pending checkout per buyer. Repeated delivery of the same query is harmless.
            return (
                self.db.execute(
                    """UPDATE invoices SET approved=?,query=?
                WHERE payload=? AND uid=? AND amount=? AND created>=? AND first_charge IS NULL
                AND EXISTS (SELECT 1 FROM settings WHERE sales=1 AND price=?)
                AND NOT EXISTS (SELECT 1 FROM invoices WHERE uid=? AND approved>? AND query<>?)
                AND NOT EXISTS (SELECT 1 FROM charges WHERE payload=?)""",
                    (
                        now,
                        query,
                        payload,
                        uid,
                        amount,
                        now - INVOICE_TTL,
                        amount,
                        uid,
                        now - 120,
                        query,
                        payload,
                    ),
                ).rowcount
                == 1
            )

    def payment(self, uid: int, payment, refund: bool = False) -> str:
        # Trust Telegram's confirmed receipt and recorded contract, even after a price change.
        payload, charge = payment.invoice_payload, payment.telegram_payment_charge_id
        valid = self.db.execute(
            "SELECT 1 FROM invoices WHERE payload=? AND uid=? AND amount=?",
            (payload, uid, payment.total_amount),
        ).fetchone()
        if not valid or payment.currency != "XTR" or not charge:
            return "invalid"
        expiry = 0 if refund else payment.subscription_expiration_date
        if not refund and (not expiry or not (payment.is_recurring or payment.is_first_recurring)):
            return "invalid"
        with self.db:
            if refund:
                return self.refund_row(payload, charge)
            added = self.db.execute(
                """INSERT OR IGNORE INTO charges(charge,payload,expires)
                VALUES (?,?,?)""",
                (charge, payload, expiry),
            ).rowcount
            if not added:
                return "duplicate"
            if payment.is_first_recurring:
                self.db.execute("UPDATE invoices SET first_charge=? WHERE payload=?", (charge, payload))
            return "paid"

    def refund_row(self, payload: str, charge: str) -> str:
        # Also record an out-of-order refund before any redelivered success.
        with self.db:
            changed = self.db.execute(
                """INSERT INTO charges(charge,payload,expires,refunded)
                VALUES (?,?,0,1) ON CONFLICT(charge) DO UPDATE SET refunded=1
                WHERE charges.payload=excluded.payload AND charges.refunded=0""",
                (charge, payload),
            ).rowcount
            return "refunded" if changed else "duplicate"

    def receipt(self, number: int):
        return self.db.execute(
            """SELECT c.*,i.uid,i.amount,i.first_charge,i.stopped FROM charges c
            JOIN invoices i ON c.payload=i.payload WHERE c.id=?""",
            (number,),
        ).fetchone()

    def stop(self, payload: str):
        with self.db:
            self.db.execute("UPDATE invoices SET stopped=1 WHERE payload=?", (payload,))

    def close(self):
        self.db.close()
