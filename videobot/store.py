"""Small, durable single-instance ledger. No media URLs or titles are stored here."""

import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

FREE = 5
BONUS = 5
DOWNLOAD_PRICE = 1
ATTEMPT_PRICE = 3
WIN_ONE_IN = 4  # Same 1 in 4 chance for the daily and paid attempts.
MAX_PRIZE = 3
PERIOD = 30 * 86400
INVOICE_TTL = 900


def draw_prize() -> int:
    # One equally likely slot for each prize, the other nine slots are empty.
    slot = secrets.randbelow(WIN_ONE_IN * MAX_PRIZE)
    return slot + 1 if slot < MAX_PRIZE else 0


@dataclass(frozen=True)
class Balance:
    day: str
    used: int
    bonus: bool
    premium: bool
    admin: bool = False
    free_used: bool = False
    wins: int = 0
    credits: int = 0
    next_credit: int | None = None

    @property
    def limit(self) -> int:
        return FREE + BONUS * self.bonus + self.wins

    @property
    def unlimited(self) -> bool:
        return self.admin or self.premium

    @property
    def daily_remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def remaining(self) -> int:
        return self.daily_remaining + self.credits

    @property
    def allowed(self) -> bool:
        return self.unlimited or self.remaining > 0


AUDIO_TTL = 7 * 86400
AUDIO_CAP = 2000


class Store:
    def __init__(self, path: str = ":memory:", timezone: str = "Europe/Moscow", clock=time.time):
        self.zone = ZoneInfo(timezone)
        self.clock = clock
        # Admin privileges come only from the running bot's configuration, never from SQLite.
        self.admins: frozenset[int] = frozenset()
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
            CREATE TABLE IF NOT EXISTS inline_audio (
                cache_key BLOB PRIMARY KEY, file_id TEXT NOT NULL, created INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS audio_age ON inline_audio(created);
            CREATE TABLE IF NOT EXISTS user_languages (
                uid INTEGER PRIMARY KEY, language TEXT NOT NULL CHECK(language IN ('ru','en'))
            );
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
            CREATE TABLE IF NOT EXISTS download_credits (
                receipt INTEGER PRIMARY KEY REFERENCES charges(id), uid INTEGER NOT NULL,
                purchased TEXT NOT NULL, spent TEXT
            );
            CREATE INDEX IF NOT EXISTS available_credits ON download_credits(uid) WHERE spent IS NULL;
            CREATE INDEX IF NOT EXISTS daily_purchases ON download_credits(purchased);
            CREATE TABLE IF NOT EXISTS spins (
                day TEXT NOT NULL, uid INTEGER NOT NULL, source TEXT NOT NULL,
                won INTEGER NOT NULL CHECK(won IN (0,1)),
                charge TEXT UNIQUE REFERENCES charges(charge),
                PRIMARY KEY(day,uid,source)
            );
        """)
        # Keep the v3.3 storage names and invoice prefix for outstanding payments and refunds.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = dict(self.settings())
            if "wheel_sales" not in columns:
                self.db.execute("ALTER TABLE settings ADD COLUMN wheel_sales INTEGER NOT NULL DEFAULT 0")
            if "download_sales" not in columns:
                self.db.execute(
                    "ALTER TABLE settings ADD COLUMN download_sales INTEGER NOT NULL DEFAULT 0"
                )
            # Old spins record won=0/1. Keep that bit for statistics and add only the extra units.
            if "extra" not in {r["name"] for r in self.db.execute("PRAGMA table_info(spins)")}:
                self.db.execute(
                    "ALTER TABLE spins ADD COLUMN extra INTEGER NOT NULL DEFAULT 0 CHECK(extra BETWEEN 0 AND 2*won)"
                )
        self.clean()

    def now(self) -> int:
        return int(self.clock())

    def day(self, offset: int = 0) -> str:
        return (
            datetime.fromtimestamp(self.now(), self.zone).date() + timedelta(days=offset)
        ).isoformat()

    def clean(self):
        with self.db:
            self.db.execute("DELETE FROM inline_audio WHERE created <= ?", (self.now() - AUDIO_TTL,))
            self.db.execute("DELETE FROM daily WHERE day < ?", (self.day(-30),))
            self.db.execute("DELETE FROM spins WHERE day < ?", (self.day(-30),))
            self.db.execute(
                """DELETE FROM invoices WHERE created < ? AND approved IS NULL
                            AND NOT EXISTS(SELECT 1 FROM charges WHERE payload=invoices.payload)""",
                (self.now() - 7 * 86400,),
            )

    def audio_file(self, key: bytes) -> str | None:
        row = self.db.execute(
            "SELECT file_id FROM inline_audio WHERE cache_key=? AND created>?",
            (key, self.now() - AUDIO_TTL),
        ).fetchone()
        return row[0] if row else None

    def cache_audio(self, key: bytes, file_id: str | None):
        with self.db:
            if not file_id:
                self.db.execute("DELETE FROM inline_audio WHERE cache_key=?", (key,))
                return
            self.db.execute(
                "INSERT OR REPLACE INTO inline_audio VALUES (?,?,?)", (key, file_id, self.now())
            )
            self.db.execute(
                """DELETE FROM inline_audio WHERE rowid IN
                (SELECT rowid FROM inline_audio ORDER BY created DESC, rowid DESC LIMIT -1 OFFSET ?)""",
                (AUDIO_CAP,),
            )

    def language(self, uid: int) -> str | None:
        row = self.db.execute("SELECT language FROM user_languages WHERE uid=?", (uid,)).fetchone()
        return row["language"] if row else None

    def set_language(self, uid: int, language: str | None) -> None:
        with self.db:
            if language is None:
                self.db.execute("DELETE FROM user_languages WHERE uid=?", (uid,))
            else:
                self.db.execute(
                    """INSERT INTO user_languages(uid, language) VALUES(?, ?)
                    ON CONFLICT(uid) DO UPDATE SET language=excluded.language""",
                    (uid, language),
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
        attempts = self.db.execute(
            """SELECT MAX(s.source='free'), COALESCE(SUM(s.won+s.extra),0)
               FROM spins s LEFT JOIN charges c ON c.charge=s.charge
               WHERE s.day=? AND s.uid=? AND COALESCE(c.refunded,0)=0""",
            (day, uid),
        ).fetchone()
        credits = self.db.execute(
            """SELECT COUNT(*),MIN(d.receipt) FROM download_credits d JOIN charges c ON c.id=d.receipt
               WHERE d.uid=? AND d.spent IS NULL AND NOT c.refunded""",
            (uid,),
        ).fetchone()
        return Balance(
            day,
            row["used"] if row else 0,
            bool(row and row["bonus_channel"] is not None),
            self.active(uid) is not None,
            uid in self.admins,
            bool(attempts[0]),
            attempts[1],
            credits[0],
            credits[1],
        )

    def download_sales(self, enabled: bool) -> bool:
        with self.db:
            return (
                self.db.execute(
                    "UPDATE settings SET download_sales=? WHERE id=1 AND (?=0 OR contact<>'')",
                    (int(enabled), int(enabled)),
                ).rowcount
                == 1
            )

    def download_invoice(self, uid: int) -> str | None:
        cfg = self.settings()
        if not cfg["download_sales"] or not cfg["contact"] or uid in self.admins or self.active(uid):
            return None
        return self.invoice(uid, DOWNLOAD_PRICE, prefix="download_")

    def downloads_sold(self) -> int:
        return self.db.execute(
            """SELECT COUNT(*) FROM download_credits d JOIN charges c ON c.id=d.receipt
               WHERE d.purchased=? AND NOT c.refunded""",
            (self.day(),),
        ).fetchone()[0]

    def luck_sales(self, enabled: bool) -> bool:
        with self.db:
            return (
                self.db.execute(
                    "UPDATE settings SET wheel_sales=? WHERE id=1 AND (?=0 OR contact<>'')",
                    (int(enabled), int(enabled)),
                ).rowcount
                == 1
            )

    def luck_stats(self):
        return tuple(
            self.db.execute(
                """SELECT COUNT(*)-COUNT(s.charge), COUNT(s.charge), COALESCE(SUM(s.won),0)
               FROM spins s LEFT JOIN charges c ON c.charge=s.charge
               WHERE s.day=? AND COALESCE(c.refunded,0)=0""",
                (self.day(),),
            ).fetchone()
        )

    def free_attempt(self, uid: int, day: str) -> int | None:
        balance = self.balance(uid)
        if balance.unlimited or balance.free_used or day != balance.day:
            return None
        prize = draw_prize()
        with self.db:
            inserted = self.db.execute(
                """INSERT INTO spins(day,uid,source,won,extra) VALUES (?,?,'free',?,?)
                   ON CONFLICT(day,uid,source) DO NOTHING""",
                (day, uid, int(prize > 0), max(0, prize - 1)),
            )
            return prize if inserted.rowcount else None

    def can_buy_attempt(self, uid: int, day: str) -> bool:
        balance = self.balance(uid)
        cfg = self.settings()
        return bool(
            not balance.unlimited
            and balance.free_used
            and day == balance.day
            and cfg["wheel_sales"]
            and cfg["contact"]
        )

    def attempt_invoice(self, uid: int, day: str) -> str | None:
        if not self.can_buy_attempt(uid, day):
            return None
        return self.invoice(uid, ATTEMPT_PRICE, prefix=f"spin_{day}_")

    def last_paid_attempt(self, uid: int, day: str):
        return self.db.execute(
            """SELECT c.id,s.won+s.extra AS prize FROM spins s JOIN charges c ON c.charge=s.charge
               WHERE s.uid=? AND s.day=? AND NOT c.refunded ORDER BY c.id DESC LIMIT 1""",
            (uid, day),
        ).fetchone()

    def attempt_receipt(self, uid: int, charge: str):
        return self.db.execute(
            """SELECT c.id,c.refunded,s.day,s.won+s.extra AS prize FROM spins s JOIN charges c ON c.charge=s.charge
               WHERE s.uid=? AND s.charge=?""",
            (uid, charge),
        ).fetchone()

    def delivered(self, uid: int, balance: Balance):
        if balance.admin:
            return
        # The bot allows one active task per user. Only a successful Telegram delivery consumes it.
        with self.db:
            if not balance.premium and not balance.daily_remaining:
                # A daily bonus or Premium may have arrived while Telegram was uploading the file.
                current = self.balance(uid)
                if current.day == balance.day and (current.unlimited or current.daily_remaining):
                    balance = current
                    if balance.admin:
                        return
            paid = balance.premium or not balance.daily_remaining
            if paid and not balance.premium:
                spent = self.db.execute(
                    """UPDATE download_credits SET spent=? WHERE uid=? AND receipt=? AND spent IS NULL
                       AND EXISTS (SELECT 1 FROM charges WHERE id=receipt AND NOT refunded)""",
                    (balance.day, uid, balance.next_credit),
                ).rowcount
                if not spent:
                    return
            self.db.execute(
                """INSERT INTO daily(day,uid,used,paid) VALUES (?,?,?,?)
                ON CONFLICT(day,uid) DO UPDATE SET used=used+excluded.used, paid=paid+excluded.paid""",
                (balance.day, uid, int(not paid), int(paid)),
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

    def invoice(self, uid: int, amount: int, *, prefix: str = "pro_") -> str:
        payload = prefix + secrets.token_urlsafe(22)
        with self.db:
            self.db.execute(
                "INSERT INTO invoices(payload,uid,amount,created) VALUES(?,?,?,?)",
                (payload, uid, amount, self.now()),
            )
        return payload

    def approve(self, uid: int, payload: str, currency: str, amount: int, query: str) -> bool:
        if currency != "XTR" or uid in self.admins or self.active(uid):
            return False
        spin = payload.startswith("spin_")
        download = payload.startswith("download_")
        if download and amount != DOWNLOAD_PRICE:
            return False
        if spin and (amount != ATTEMPT_PRICE or not self.can_buy_attempt(uid, payload.split("_", 2)[1])):
            return False
        now = self.now()
        with self.db:
            # One pending checkout per buyer. Repeated delivery of the same query is harmless.
            return (
                self.db.execute(
                    """UPDATE invoices SET approved=?,query=?
                WHERE payload=? AND uid=? AND amount=? AND created>=? AND first_charge IS NULL
                AND (?=0 OR approved IS NULL OR query=?)
                AND EXISTS (SELECT 1 FROM settings WHERE
                   CASE WHEN ? THEN download_sales=1 AND contact<>''
                        WHEN ? THEN wheel_sales=1 AND contact<>'' ELSE sales=1 AND price=? END)
                AND NOT EXISTS (SELECT 1 FROM invoices WHERE uid=? AND approved>? AND query<>? AND first_charge IS NULL)
                AND NOT EXISTS (SELECT 1 FROM charges WHERE payload=?)""",
                    (
                        now,
                        query,
                        payload,
                        uid,
                        amount,
                        now - INVOICE_TTL,
                        int(spin or download),
                        query,
                        int(download),
                        int(spin),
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
            "SELECT first_charge,approved FROM invoices WHERE payload=? AND uid=? AND amount=?",
            (payload, uid, payment.total_amount),
        ).fetchone()
        if not valid or payment.currency != "XTR" or not charge:
            return "invalid"
        if payload.startswith(("spin_", "download_")):
            download = payload.startswith("download_")
            if refund:
                return self.refund_row(payload, charge)
            if (
                payment.total_amount != (DOWNLOAD_PRICE if download else ATTEMPT_PRICE)
                or payment.is_recurring
                or payment.is_first_recurring
                or payment.subscription_expiration_date
                or valid["approved"] is None
            ):
                return "invalid"
            # The outcome and the 0-expiry receipt commit together before polling advances.
            with self.db:
                if self.db.execute("SELECT 1 FROM charges WHERE charge=?", (charge,)).fetchone():
                    return "duplicate"
                if valid["first_charge"] is not None:
                    return "invalid"
                receipt = self.db.execute(
                    "INSERT INTO charges(charge,payload,expires) VALUES (?,?,0)", (charge, payload)
                ).lastrowid
                self.db.execute("UPDATE invoices SET first_charge=? WHERE payload=?", (charge, payload))
                if download:
                    self.db.execute(
                        "INSERT INTO download_credits(receipt,uid,purchased) VALUES (?,?,?)",
                        (receipt, uid, self.day()),
                    )
                    return "download"
                prize = draw_prize()
                self.db.execute(
                    "INSERT INTO spins(day,uid,source,won,charge,extra) VALUES (?,?,?,?,?,?)",
                    (self.day(), uid, payload, int(prize > 0), charge, max(0, prize - 1)),
                )
                return "spin"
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
