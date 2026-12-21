"""Слой работы с БД (SQLite через aiosqlite).

Инварианты безопасности оплаты:
  * Один платёж Prodamus — не более одной записи в `payments` и максимум одно
    зачисление доступа (`applied = 1`), независимо от параллельных доставок.
  * Проверка дубликата, продление `paid_until`, отметка заказа `paid` и запись
    платежа происходят в ОДНОЙ транзакции `BEGIN IMMEDIATE` под `asyncio.Lock`.
    Если дата `paid_until` повреждена или случился сбой — всё откатывается целиком.
  * Непривязанный к человеку платёж сохраняется один раз (`applied = 0`, `tg_id = NULL`),
    чтобы найтись позже по надёжному идентификатору (`profile_id` или явное
    подтверждение человеком в боте), а не потеряться и не зачислиться дважды.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable

import aiosqlite

from .utils import from_iso, now_iso, to_iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id             INTEGER PRIMARY KEY,
    username          TEXT,
    first_name        TEXT,
    status            TEXT NOT NULL DEFAULT 'new',   -- new | active | expired
    paid_until        TEXT,
    exact_access_end  INTEGER NOT NULL DEFAULT 0,    -- ручная дата без отсрочки автосписания
    last_payment_at   TEXT,
    reminder_sent_for TEXT,                          -- дата paid_until, за которую уже напомнили
    reminder_stage    INTEGER NOT NULL DEFAULT 0,    -- 0 нет / 1 за N дней / 2 в день окончания / 3 после
    access_source     TEXT,                          -- prodamus | manual | promo
    auto_renew        INTEGER NOT NULL DEFAULT 1,    -- 1 = автопродление включено
    last_currency     TEXT,                          -- валюта прошлой оплаты (eur/usd/byn)
    cancelled_at      TEXT,                          -- когда пользователь отменил подписку
    phone             TEXT,
    email             TEXT,
    phone_verified    INTEGER NOT NULL DEFAULT 0,
    email_verified    INTEGER NOT NULL DEFAULT 0,
    prodamus_profile_id TEXT,                        -- subscription.profile_id (профиль подписчика в Prodamus)
    prodamus_subscription_id TEXT,                   -- ID тарифа подписки (не пользователя!)
    prodamus_active   INTEGER NOT NULL DEFAULT 0,    -- подписка активна в Prodamus (подтверждено событиями)
    next_payment_at   TEXT,                          -- следующая дата списания по данным Prodamus (UTC iso)
    grace_until       TEXT,                          -- точка отсчёта отсрочки после попыток списания (UTC iso)
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);
CREATE INDEX IF NOT EXISTS idx_users_paid_until ON users(paid_until);

CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,
    tg_id        INTEGER NOT NULL,
    amount       INTEGER NOT NULL,
    promo_code   TEXT,
    status       TEXT NOT NULL DEFAULT 'pending',    -- pending | paid | failed | cancelled
    is_recurring INTEGER NOT NULL DEFAULT 0,
    currency     TEXT NOT NULL DEFAULT 'rub',         -- валюта счёта (подписка — только rub)
    checkout_url TEXT,                                -- точная ссылка на Prodamus
    checkout_token TEXT,                              -- случайный идентификатор перехода
    checkout_notified INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    paid_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_tg ON orders(tg_id);

CREATE TABLE IF NOT EXISTS payments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT,                                -- внутренний ID платежа Prodamus (для /raw и аудита)
    tg_id       INTEGER,
    amount      REAL,                                -- сумма в рублях (базовая, для статистики в рублях)
    kind        TEXT,                                -- paid | failed | cancelled | info
    is_renewal  INTEGER NOT NULL DEFAULT 0,
    status_text TEXT,
    raw         TEXT,
    created_at  TEXT NOT NULL,
    local_order_id TEXT,                             -- наш номер заказа из order_num (orders.order_id)
    dedup_key   TEXT,                                 -- ключ идемпотентности платежа
    applied     INTEGER NOT NULL DEFAULT 0,          -- 1 = доступ уже выдан/продлён по этому платежу
    profile_id  TEXT,                                -- subscription.profile_id из уведомления
    payment_num INTEGER                              -- subscription.payment_num (номер платежа по подписке)
);
CREATE INDEX IF NOT EXISTS idx_payments_tg ON payments(tg_id);

CREATE TABLE IF NOT EXISTS admin_access_changes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_tg_id    INTEGER NOT NULL,
    tg_id          INTEGER NOT NULL,
    old_paid_until TEXT,
    new_paid_until TEXT NOT NULL,
    old_status     TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_dedup (
    key        TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS admins (
    tg_id     INTEGER PRIMARY KEY,
    title     TEXT,
    added_by  INTEGER,
    added_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS promos (
    code             TEXT PRIMARY KEY COLLATE NOCASE,
    discount_percent INTEGER NOT NULL DEFAULT 0,
    max_uses         INTEGER NOT NULL DEFAULT 1,
    used_count       INTEGER NOT NULL DEFAULT 0,
    active           INTEGER NOT NULL DEFAULT 1,
    expires_at       TEXT,
    created_at       TEXT NOT NULL
);
"""


def _digits(value: str) -> str:
    return "".join(ch for ch in str(value) if ch.isdigit())


def _days(n: int):
    return timedelta(days=n)


class Database:
    """Обёртка над SQLite: одно соединение + блокировка записи."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    # --------------------------------------------------------------- служебное

    async def connect(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=10000")

    async def init(self) -> None:
        assert self._conn is not None, "Database.connect() не вызван"
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        await self._migrate()

    async def _migrate(self) -> None:
        """Безопасно досоздаёт новые колонки и индексы у существующей базы.

        Индексы по новым колонкам создаются ТОЛЬКО здесь, после ALTER TABLE, а не
        в SCHEMA: иначе на старой базе CREATE INDEX упадёт до добавления колонки.
        """
        user_additions = {
            "exact_access_end": "ALTER TABLE users ADD COLUMN exact_access_end INTEGER NOT NULL DEFAULT 0",
            "phone_verified": "ALTER TABLE users ADD COLUMN phone_verified INTEGER NOT NULL DEFAULT 0",
            "email_verified": "ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0",
            "auto_renew": "ALTER TABLE users ADD COLUMN auto_renew INTEGER NOT NULL DEFAULT 1",
            "cancelled_at": "ALTER TABLE users ADD COLUMN cancelled_at TEXT",
            "last_currency": "ALTER TABLE users ADD COLUMN last_currency TEXT",
            "reminder_stage": "ALTER TABLE users ADD COLUMN reminder_stage INTEGER NOT NULL DEFAULT 0",
            "access_source": "ALTER TABLE users ADD COLUMN access_source TEXT",
            "last_payment_at": "ALTER TABLE users ADD COLUMN last_payment_at TEXT",
            "reminder_sent_for": "ALTER TABLE users ADD COLUMN reminder_sent_for TEXT",
            "prodamus_profile_id": "ALTER TABLE users ADD COLUMN prodamus_profile_id TEXT",
            "prodamus_subscription_id": "ALTER TABLE users ADD COLUMN prodamus_subscription_id TEXT",
            "prodamus_active": "ALTER TABLE users ADD COLUMN prodamus_active INTEGER NOT NULL DEFAULT 0",
            "next_payment_at": "ALTER TABLE users ADD COLUMN next_payment_at TEXT",
            "grace_until": "ALTER TABLE users ADD COLUMN grace_until TEXT",
        }
        async with self.conn.execute("PRAGMA table_info(users)") as cur:
            ucols = {row[1] for row in await cur.fetchall()}
        for column, sql in user_additions.items():
            if column not in ucols:
                await self.conn.execute(sql)

        order_additions = {
            "currency": "ALTER TABLE orders ADD COLUMN currency TEXT NOT NULL DEFAULT 'rub'",
            "is_recurring": "ALTER TABLE orders ADD COLUMN is_recurring INTEGER NOT NULL DEFAULT 0",
            "promo_code": "ALTER TABLE orders ADD COLUMN promo_code TEXT",
            "checkout_url": "ALTER TABLE orders ADD COLUMN checkout_url TEXT",
            "checkout_token": "ALTER TABLE orders ADD COLUMN checkout_token TEXT",
            "checkout_notified": "ALTER TABLE orders ADD COLUMN checkout_notified INTEGER NOT NULL DEFAULT 0",
            "paid_at": "ALTER TABLE orders ADD COLUMN paid_at TEXT",
        }
        async with self.conn.execute("PRAGMA table_info(orders)") as cur:
            ocols = {row[1] for row in await cur.fetchall()}
        for column, sql in order_additions.items():
            if column not in ocols:
                await self.conn.execute(sql)

        payment_additions = {
            "local_order_id": "ALTER TABLE payments ADD COLUMN local_order_id TEXT",
            "dedup_key": "ALTER TABLE payments ADD COLUMN dedup_key TEXT",
            "applied": "ALTER TABLE payments ADD COLUMN applied INTEGER NOT NULL DEFAULT 0",
            "profile_id": "ALTER TABLE payments ADD COLUMN profile_id TEXT",
            "payment_num": "ALTER TABLE payments ADD COLUMN payment_num INTEGER",
            "is_renewal": "ALTER TABLE payments ADD COLUMN is_renewal INTEGER NOT NULL DEFAULT 0",
        }
        async with self.conn.execute("PRAGMA table_info(payments)") as cur:
            pcols = {row[1] for row in await cur.fetchall()}
        for column, sql in payment_additions.items():
            if column not in pcols:
                await self.conn.execute(sql)

        # Уже зачисленные исторические платежи из старой базы имеют applied=0 по умолчанию —
        # помечаем их applied=1, если они реально привязаны к участнику, чтобы реплей их не переоткрыл.
        await self.conn.execute(
            "UPDATE payments SET applied = 1 WHERE kind = 'paid' AND tg_id IS NOT NULL AND COALESCE(applied, 0) = 0"
        )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_profile ON users(prodamus_profile_id)"
        )
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_checkout_token ON orders(checkout_token)"
        )
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_dedup_key ON payments(dedup_key)"
        )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_payments_profile_num ON payments(profile_id, payment_num)"
        )

        # Правка реальной ошибки из версии 14.12: отключение автосписания (в том числе
        # у тех, кто платит в валюте) ставило reminder_stage=99 и навсегда глушило
        # напоминания. Возвращаем их в строй всем, кто сам подписку НЕ отменял.
        await self.conn.execute(
            """
            UPDATE users
            SET reminder_stage = 0, reminder_sent_for = NULL
            WHERE reminder_stage = 99 AND cancelled_at IS NULL
            """
        )
        await self.conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() не вызван")
        return self._conn

    async def _write(self, sql: str, params: Iterable[Any] = ()) -> None:
        async with self._lock:
            await self.conn.execute(sql, tuple(params))
            await self.conn.commit()

    async def _fetchone(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        async with self.conn.execute(sql, tuple(params)) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def _fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        async with self.conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(row) for row in rows]

    async def claim_notification(self, key: str) -> bool:
        """Идемпотентное «отправить один раз»: возвращает True только первому вызову."""
        async with self._lock:
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO notification_dedup (key, created_at) VALUES (?, ?)",
                (key, now_iso()),
            )
            await self.conn.commit()
            return cur.rowcount == 1

    # ------------------------------------------------------------ администраторы

    async def list_admins(self) -> list[dict]:
        return await self._fetchall("SELECT * FROM admins ORDER BY added_at")

    async def add_admin(self, tg_id: int, title: str | None, added_by: int | None) -> None:
        if tg_id <= 0:
            raise ValueError("tg_id администратора должен быть положительным")
        await self._write(
            """
            INSERT INTO admins (tg_id, title, added_by, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET
                title = COALESCE(excluded.title, admins.title)
            """,
            (tg_id, title, added_by, now_iso()),
        )

    async def remove_admin(self, tg_id: int) -> None:
        await self._write("DELETE FROM admins WHERE tg_id = ?", (tg_id,))

    async def extra_admin_ids(self) -> set[int]:
        rows = await self._fetchall("SELECT tg_id FROM admins")
        return {int(row["tg_id"]) for row in rows if int(row["tg_id"]) > 0}

    # --------------------------------------------------------------------- users

    async def upsert_user(
        self,
        tg_id: int,
        username: str | None = None,
        first_name: str | None = None,
    ) -> dict:
        now = now_iso()
        await self._write(
            """
            INSERT INTO users (tg_id, username, first_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name),
                updated_at = excluded.updated_at
            """,
            (tg_id, username, first_name, now, now),
        )
        user = await self.get_user(tg_id)
        assert user is not None
        return user

    async def get_user(self, tg_id: int) -> dict | None:
        return await self._fetchone("SELECT * FROM users WHERE tg_id = ?", (tg_id,))

    async def get_user_by_username(self, username: str) -> dict | None:
        return await self._fetchone(
            "SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (username.lstrip("@"),)
        )

    async def find_user(self, query: str) -> dict | None:
        query = (query or "").strip()
        if query.lstrip("-").isdigit():
            return await self.get_user(int(query))
        return await self.get_user_by_username(query)

    async def get_user_by_profile_id(self, profile_id: str | None) -> dict | None:
        """Участник, к которому привязан profile_id подписчика Prodamus (однозначно)."""
        if not profile_id:
            return None
        rows = await self._fetchall(
            "SELECT * FROM users WHERE prodamus_profile_id = ? LIMIT 3", (str(profile_id),)
        )
        return rows[0] if len(rows) == 1 else None

    async def get_users_by_contact_loose(
        self, phone: str | None, email: str | None
    ) -> list[dict]:
        """Все участники с точно таким же телефоном (цифры) или email (без регистра).

        Используется ТОЛЬКО для явной проверки при действии самого пользователя
        (claim_unmatched), когда в `payments` уже лежит непривязанный платёж.
        """
        digits = _digits(phone or "")
        mail = (email or "").strip().lower()
        if not digits and not mail:
            return []
        candidates = await self._fetchall(
            "SELECT * FROM users WHERE tg_id > 0 AND (phone IS NOT NULL OR email IS NOT NULL)"
        )
        result = []
        for user in candidates:
            up = _digits(user.get("phone") or "")
            ue = (user.get("email") or "").strip().lower()
            ok = False
            if digits and up and up == digits:
                ok = True
            if mail and ue and ue == mail:
                ok = True
            if ok:
                result.append(user)
        return result

    async def get_user_by_contact(self, phone: str | None, email: str | None) -> dict | None:
        """Автосопоставление платежа по контакту: только проверенные и единственный аккаунт.

        Если одному телефону совпадают несколько разных участников или телефон не
        подтверждён (`phone_verified=0`), возвращает None — угадывать нельзя.
        """
        phone_digits = _digits(phone) if phone else ""
        email_norm = (email or "").strip().lower()
        if not phone_digits and not email_norm:
            return None
        users = await self._fetchall(
            "SELECT * FROM users WHERE tg_id > 0 AND (phone IS NOT NULL OR email IS NOT NULL)"
        )
        phone_matches = []
        email_matches = []
        for user in users:
            stored_phone = _digits(user.get("phone") or "")
            stored_email = (user.get("email") or "").strip().lower()
            if phone_digits and stored_phone and stored_phone == phone_digits:
                phone_matches.append(user)
            if email_norm and stored_email and stored_email == email_norm:
                email_matches.append(user)
        # Телефон в приоритете, но он должен совпасть у ровно одного пользователя;
        # если у того же человека и email совпадает — отлично.
        if len(phone_matches) == 1:
            user = phone_matches[0]
            if user.get("phone_verified"):
                if email_matches and all(int(u["tg_id"]) == int(user["tg_id"]) for u in email_matches):
                    return user
                return user
            return None
        if phone_matches:
            return None
        if len(email_matches) == 1 and email_matches[0].get("email_verified"):
            return email_matches[0]
        return None

    async def save_contacts(
        self,
        tg_id: int,
        phone: str | None,
        email: str | None,
        *,
        verified: bool = False,
        verified_phone: bool | None = None,
    ) -> None:
        vp = verified if verified_phone is None else verified_phone
        ve = verified
        await self._write(
            """
            UPDATE users SET
                phone_verified = CASE
                    WHEN ? = 1 AND ? IS NOT NULL THEN 1
                    WHEN ? IS NOT NULL AND ? != COALESCE(phone, '') THEN 0
                    ELSE phone_verified END,
                email_verified = CASE
                    WHEN ? = 1 AND ? IS NOT NULL THEN 1
                    WHEN ? IS NOT NULL AND ? != COALESCE(email, '') THEN 0
                    ELSE email_verified END,
                phone = COALESCE(?, phone),
                email = COALESCE(?, email),
                updated_at = ?
            WHERE tg_id = ?
            """,
            (
                int(vp), phone,
                phone, phone,
                int(ve), email,
                email, email,
                phone, email, now_iso(), tg_id,
            ),
        )

    async def activate(
        self,
        tg_id: int,
        paid_until,
        source: str = "prodamus",
        paid_at=None,
        prodamus_active: bool = False,
    ) -> dict:
        """Устанавливает оплаченный период (служебное/ручное; prodamus_active по умолчанию 0)."""
        paid_at = paid_at or utcnow()
        await self._write(
            """
            UPDATE users SET
                status = 'active',
                paid_until = ?,
                exact_access_end = 0,
                last_payment_at = ?,
                reminder_sent_for = NULL,
                reminder_stage = 0,
                access_source = ?,
                auto_renew = 1,
                cancelled_at = NULL,
                prodamus_active = ?,
                grace_until = NULL,
                updated_at = ?
            WHERE tg_id = ?
            """,
            (to_iso(paid_until), to_iso(paid_at), source, int(prodamus_active), now_iso(), tg_id),
        )
        user = await self.get_user(tg_id)
        assert user is not None
        return user

    async def grant_manual_access(self, tg_id: int, paid_until) -> dict:
        """Ручная выдача/подарок: НЕ меняет auto_renew и cancelled_at существующего."""
        now = now_iso()
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    """
                    INSERT INTO users (tg_id, status, paid_until, access_source, auto_renew,
                                       prodamus_active, reminder_stage, created_at, updated_at)
                    VALUES (?, 'active', ?, 'manual', 0, 0, 0, ?, ?)
                    ON CONFLICT(tg_id) DO UPDATE SET
                        status = 'active',
                        paid_until = excluded.paid_until,
                        access_source = 'manual',
                        exact_access_end = 0,
                        reminder_stage = CASE WHEN users.cancelled_at IS NOT NULL THEN 99 ELSE 0 END,
                        reminder_sent_for = NULL,
                        grace_until = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (tg_id, to_iso(paid_until), now, now),
                )
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        user = await self.get_user(tg_id)
        assert user is not None
        return user

    async def set_access_until_exact(
        self, tg_id: int, paid_until, expected: dict | None, admin_tg_id: int
    ) -> bool:
        """Устанавливает точную дату без записи платежа и без смены автосписания."""
        fields = (
            "status", "paid_until", "exact_access_end", "last_payment_at",
            "auto_renew", "cancelled_at", "updated_at",
        )
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,)) as cur:
                    row = await cur.fetchone()
                current = dict(row) if row else None
                if (current is None) != (expected is None) or (
                    current is not None and expected is not None
                    and any(current[key] != expected.get(key) for key in fields)
                ):
                    await self.conn.rollback()
                    return False
                now = now_iso()
                if current is None:
                    await self.conn.execute(
                        """INSERT INTO users (tg_id, status, paid_until, exact_access_end, access_source,
                           auto_renew, prodamus_active, reminder_stage, created_at, updated_at)
                           VALUES (?, 'active', ?, 1, 'manual', 0, 0, 99, ?, ?)""",
                        (tg_id, to_iso(paid_until), now, now),
                    )
                else:
                    await self.conn.execute(
                        """UPDATE users SET status='active', paid_until=?, exact_access_end=1,
                           reminder_sent_for=NULL,
                           reminder_stage=CASE WHEN COALESCE(auto_renew, 1)=0 THEN 99 ELSE 0 END,
                           updated_at=? WHERE tg_id=?""",
                        (to_iso(paid_until), now, tg_id),
                    )
                await self.conn.execute(
                    """INSERT INTO admin_access_changes
                       (admin_tg_id, tg_id, old_paid_until, new_paid_until, old_status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        admin_tg_id, tg_id,
                        current["paid_until"] if current else None,
                        to_iso(paid_until),
                        current["status"] if current else None,
                        now,
                    ),
                )
                await self.conn.commit()
                return True
            except BaseException:
                await self.conn.rollback()
                raise

    async def set_status(self, tg_id: int, status: str) -> None:
        await self._write(
            "UPDATE users SET status = ?, updated_at = ? WHERE tg_id = ?",
            (status, now_iso(), tg_id),
        )

    async def set_last_currency(self, tg_id: int, currency: str) -> None:
        await self._write(
            "UPDATE users SET last_currency = ?, updated_at = ? WHERE tg_id = ?",
            (currency.lower(), now_iso(), tg_id),
        )

    async def set_auto_renew(self, tg_id: int, value: bool, cancelled: bool = False) -> None:
        """Отключает/включает автосписание локально.

        cancelled=True — человек сам отказался от продления: напоминаний нет,
        исключение ровно в дату `paid_until` без отсрочки.
        cancelled=False — разовая/валютная оплата: `cancelled_at` не ставится,
        напоминания по периоду продолжают работать.
        """
        now = now_iso()
        if cancelled:
            await self._write(
                """
                UPDATE users SET
                    auto_renew = 0,
                    cancelled_at = ?,
                    reminder_sent_for = paid_until,
                    reminder_stage = 99,
                    prodamus_active = 0,
                    updated_at = ?
                WHERE tg_id = ?
                """,
                (now, now, tg_id),
            )
            return
        await self._write(
            "UPDATE users SET auto_renew = ?, updated_at = ? WHERE tg_id = ?",
            (int(value), now, tg_id),
        )

    async def apply_subscription_deactivation(
        self,
        tg_id: int,
        *,
        self_cancelled: bool,
        failed_retries: bool = False,
    ) -> None:
        """Обновляет флаги автосписания при событии Prodamus, НЕ меняя `paid_until`.

        Дата уже оплаченного периода сохраняется полностью — ни день отписки, ни
        завершение подписки не отрезают оплаченное время.
        """
        now_dt = utcnow()
        now = now_iso()
        if self_cancelled:
            await self._write(
                """
                UPDATE users SET auto_renew = 0, prodamus_active = 0, cancelled_at = COALESCE(cancelled_at, ?),
                    reminder_sent_for = paid_until, reminder_stage = 99, updated_at = ?
                WHERE tg_id = ?
                """,
                (now, now, tg_id),
            )
            return
        grace_until = to_iso(now_dt) if failed_retries else None
        await self._write(
            """
            UPDATE users SET auto_renew = 0, prodamus_active = 0,
                grace_until = COALESCE(?, grace_until),
                reminder_stage = CASE WHEN ? IS NOT NULL AND COALESCE(reminder_stage, 0) < 99 THEN 0 ELSE reminder_stage END,
                reminder_sent_for = CASE WHEN ? IS NOT NULL THEN NULL ELSE reminder_sent_for END,
                updated_at = ?
            WHERE tg_id = ?
            """,
            (grace_until, grace_until, grace_until, now, tg_id),
        )

    async def mark_subscription_retrying(
        self, tg_id: int, *, profile_id: str | None = None, next_payment_at_iso: str | None = None
    ) -> None:
        """Prodamus сообщил о неудачной НЕ последней попытке: подписка жива, будут ретраи."""
        now = now_iso()
        await self._write(
            """
            UPDATE users SET
                prodamus_active = 1,
                prodamus_profile_id = COALESCE(NULLIF(prodamus_profile_id, ''), ?),
                next_payment_at = COALESCE(?, next_payment_at),
                grace_until = COALESCE(grace_until, ?),
                updated_at = ?
            WHERE tg_id = ?
            """,
            (
                profile_id, next_payment_at_iso, to_iso(utcnow() + timedelta(days=5)), now, tg_id,
            ),
        )

    async def mark_subscription_active_info(
        self,
        tg_id: int,
        *,
        profile_id: str | None = None,
        plan_id: str | None = None,
        next_payment_at_iso: str | None = None,
        reactivated: bool = False,
        paid_until=None,
    ) -> None:
        """Сохраняет данные активной подписки Prodamus из reminder/reactivation события."""
        now = now_iso()
        await self._write(
            """
            UPDATE users SET
                prodamus_active = 1,
                prodamus_profile_id = COALESCE(?, prodamus_profile_id),
                prodamus_subscription_id = COALESCE(?, prodamus_subscription_id),
                next_payment_at = COALESCE(?, next_payment_at),
                paid_until = CASE WHEN ? IS NOT NULL THEN ? ELSE paid_until END,
                auto_renew = CASE WHEN ? = 1 THEN 1 ELSE auto_renew END,
                cancelled_at = CASE WHEN ? = 1 THEN NULL ELSE cancelled_at END,
                grace_until = CASE WHEN ? = 1 THEN NULL ELSE grace_until END,
                status = CASE WHEN status = 'expired' AND ? IS NOT NULL AND ? > ? THEN 'active' ELSE status END,
                updated_at = ?
            WHERE tg_id = ?
            """,
            (
                profile_id, plan_id, next_payment_at_iso,
                to_iso(paid_until) if paid_until else None,
                to_iso(paid_until) if paid_until else None,
                int(reactivated), int(reactivated), int(reactivated),
                to_iso(paid_until) if paid_until else None,
                to_iso(paid_until) if paid_until else None,
                to_iso(utcnow()),
                now, tg_id,
            ),
        )

    async def bind_profile_id(self, tg_id: int, profile_id: str | None, plan_id: str | None = None) -> None:
        if not profile_id:
            return
        await self._write(
            """
            UPDATE users SET
                prodamus_profile_id = COALESCE(NULLIF(prodamus_profile_id, ''), ?),
                prodamus_subscription_id = COALESCE(?, prodamus_subscription_id),
                updated_at = ?
            WHERE tg_id = ? AND (prodamus_profile_id IS NULL OR prodamus_profile_id = '')
            """,
            (str(profile_id), plan_id, now_iso(), tg_id),
        )

    async def mark_reminder_sent(self, tg_id: int, paid_until: str) -> None:
        await self._write(
            "UPDATE users SET reminder_sent_for = ?, updated_at = ? WHERE tg_id = ?",
            (paid_until, now_iso(), tg_id),
        )

    async def active_users(self) -> list[dict]:
        return await self._fetchall("SELECT * FROM users WHERE status = 'active' AND tg_id > 0")

    async def users_for_reminder(self, horizon_iso: str) -> list[dict]:
        """У кого доступ кончается не позже horizon И нет активной автоподписки Prodamus.

        Людям с действующей подпиской Prodamus (`prodamus_active = 1`) напоминания
        «купите новую подписку» НЕ шлём никогда: Prodamus сам пишет письма клиентам
        перед списанием (7, 3, 1 день и т.п.), а свои ссылки subscription=… ведут
        к ошибке «подписка уже активирована».
        """
        return await self._fetchall(
            """
            SELECT * FROM users
            WHERE status = 'active'
              AND tg_id > 0
              AND paid_until IS NOT NULL
              AND cancelled_at IS NULL
              AND COALESCE(prodamus_active, 0) = 0
              AND paid_until <= ?
            """,
            (horizon_iso,),
        )

    async def set_reminder_stage(self, tg_id: int, stage: int, paid_until: str) -> None:
        await self._write(
            "UPDATE users SET reminder_stage = ?, reminder_sent_for = ?, updated_at = ? "
            "WHERE tg_id = ?",
            (stage, paid_until, now_iso(), tg_id),
        )

    async def users_to_expire(self, cutoff_iso: str) -> list[dict]:
        return await self._fetchall(
            """
            SELECT * FROM users
            WHERE status = 'active' AND tg_id > 0 AND paid_until IS NOT NULL AND paid_until <= ?
            """,
            (cutoff_iso,),
        )

    async def list_chat_records(self) -> list[dict]:
        return await self._fetchall("SELECT * FROM users WHERE tg_id <= 0 ORDER BY created_at DESC")

    async def delete_user(self, tg_id: int) -> None:
        await self._write("DELETE FROM users WHERE tg_id = ?", (tg_id,))

    async def all_users(self, limit: int = 1000) -> list[dict]:
        return await self._fetchall(
            "SELECT * FROM users ORDER BY created_at DESC LIMIT ?", (limit,)
        )

    # -------------------------------------------------------------------- orders

    async def create_order(
        self,
        order_id: str,
        tg_id: int,
        amount: int,
        promo_code: str | None = None,
        is_recurring: bool = False,
        currency: str = "rub",
        checkout_url: str | None = None,
        checkout_token: str | None = None,
    ) -> None:
        await self._write(
            """
            INSERT INTO orders
                (order_id, tg_id, amount, promo_code, is_recurring, currency, checkout_url, checkout_token, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                tg_id,
                amount,
                promo_code,
                int(is_recurring),
                currency.lower(),
                checkout_url,
                checkout_token,
                now_iso(),
            ),
        )

    async def bump_counter(self, name: str, limit: int) -> tuple[bool, int]:
        row = await self._fetchone("SELECT value FROM counters WHERE name = ?", (name,))
        used = int(row["value"]) if row else 0
        if used >= limit:
            return False, used
        await self._write(
            """
            INSERT INTO counters (name, value) VALUES (?, 1)
            ON CONFLICT(name) DO UPDATE SET value = value + 1
            """,
            (name,),
        )
        return True, used + 1

    async def find_pending_order(self, tg_id: int) -> dict | None:
        return await self._fetchone(
            "SELECT * FROM orders WHERE tg_id = ? AND status = 'pending' ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (tg_id,),
        )

    async def list_pending_orders(self, tg_id: int) -> list[dict]:
        return await self._fetchall(
            "SELECT * FROM orders WHERE tg_id = ? AND status = 'pending' ORDER BY created_at DESC, rowid DESC",
            (tg_id,),
        )

    async def get_order(self, order_id: str) -> dict | None:
        return await self._fetchone("SELECT * FROM orders WHERE order_id = ?", (order_id,))

    async def get_order_by_checkout_token(self, token: str) -> dict | None:
        return await self._fetchone("SELECT * FROM orders WHERE checkout_token = ?", (token,))

    async def claim_checkout_notice(self, token: str) -> bool:
        async with self._lock:
            cursor = await self.conn.execute(
                "UPDATE orders SET checkout_notified=1 WHERE checkout_token=? "
                "AND checkout_notified=0 AND status IN ('pending', 'failed')",
                (token,),
            )
            await self.conn.commit()
            return cursor.rowcount == 1

    async def set_order_status(self, order_id: str, status: str) -> None:
        paid_at = now_iso() if status == "paid" else None
        await self._write(
            "UPDATE orders SET status = ?, paid_at = COALESCE(?, paid_at) WHERE order_id = ?",
            (status, paid_at, order_id),
        )

    # ------------------------------------------------------------------ payments

    async def add_payment(
        self,
        order_id: str | None,
        tg_id: int | None,
        amount: int | float | None,
        kind: str,
        is_renewal: bool = False,
        status_text: str | None = None,
        raw: dict | None = None,
        *,
        local_order_id: str | None = None,
        applied: bool = False,
        profile_id: str | None = None,
        payment_num: int | None = None,
        dedup_key: str | None = None,
    ) -> None:
        await self._write(
            """INSERT INTO payments
               (order_id, tg_id, amount, kind, is_renewal, status_text, raw, created_at,
                local_order_id, dedup_key, applied, profile_id, payment_num)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                order_id, tg_id, amount, kind, int(is_renewal), status_text,
                json.dumps(raw, ensure_ascii=False, default=str) if raw is not None else None,
                now_iso(), local_order_id, dedup_key, int(applied), profile_id, payment_num,
            ),
        )

    async def record_unmatched_payment(
        self,
        *,
        dedup_key: str,
        prodamus_order_id: str | None,
        local_order_id: str | None,
        amount: int | float | None,
        status_text: str | None,
        raw: dict,
        profile_id: str | None = None,
        payment_num: int | None = None,
    ) -> bool:
        """Сохраняет оплату без известного получателя один раз (applied=0, tg_id=NULL).

        Возвращает True, только если это НОВЫЙ платёж в базе (чтобы админам уходило
        ровно одно уведомление на платёж, а не на каждый повтор доставки).
        """
        now = now_iso()
        raw_json = json.dumps(raw, ensure_ascii=False, default=str)
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    "SELECT id, applied FROM payments WHERE dedup_key = ?",
                    (dedup_key,),
                )
                row = await cur.fetchone()
                is_new = row is None
                if row is None:
                    await self.conn.execute(
                        """INSERT INTO payments
                           (order_id, tg_id, amount, kind, is_renewal, status_text, raw, created_at,
                            local_order_id, dedup_key, applied, profile_id, payment_num)
                           VALUES (?, NULL, ?, 'paid', 0, ?, ?, ?, ?, ?, 0, ?, ?)""",
                        (
                            prodamus_order_id or local_order_id, amount, status_text, raw_json, now,
                            local_order_id, dedup_key, profile_id, payment_num,
                        ),
                    )
                elif not row["applied"]:
                    # Обновляем сырой контекст/признак продления, но сумму сохраняем первую
                    await self.conn.execute(
                        """UPDATE payments SET raw = ?, status_text = ?, order_id = COALESCE(?, order_id),
                           local_order_id = COALESCE(local_order_id, ?)
                           WHERE id = ?""",
                        (raw_json, status_text, prodamus_order_id, local_order_id, row["id"]),
                    )
                await self.conn.commit()
                return is_new
            except BaseException:
                await self.conn.rollback()
                raise

    async def list_unapplied_payments(self, limit: int = 200) -> list[dict]:
        return await self._fetchall(
            "SELECT * FROM payments WHERE kind = 'paid' AND COALESCE(applied, 0) = 0 "
            "ORDER BY id LIMIT ?",
            (limit,),
        )

    async def find_unmatched_payment(
        self, phone: str | None = None, email: str | None = None
    ) -> dict | None:
        """Одна незачисленная оплата, у которой в JSON телефон/email совпадают точно."""
        rows = await self.list_unapplied_payments(limit=1000)
        digits = _digits(phone or "")
        mail = (email or "").strip().lower()
        if not digits and not mail:
            return None
        for row in rows:
            p, e = _payment_contacts(row)
            if (digits and p and _digits(p) == digits) or (mail and e and e == mail):
                return row
        return None

    async def find_payment_by_order(self, order_id: str) -> dict | None:
        return await self._fetchone(
            "SELECT * FROM payments WHERE order_id = ? OR local_order_id = ? ORDER BY id DESC LIMIT 1",
            (order_id, order_id),
        )

    async def list_unmatched_payments(self, limit: int = 10) -> list[dict]:
        return await self._fetchall(
            "SELECT * FROM payments WHERE kind = 'paid' AND COALESCE(applied, 0) = 0 "
            "AND (tg_id IS NULL OR tg_id = 0) ORDER BY id DESC LIMIT ?",
            (limit,),
        )

    async def attach_payment_to_user(self, payment_id: int, tg_id: int) -> None:
        await self._write("UPDATE payments SET tg_id = ? WHERE id = ?", (tg_id, payment_id))

    async def apply_paid_payment(
        self,
        *,
        tg_id: int,
        amount: int | float | None,
        status_text: str,
        raw: dict,
        days: int,
        is_foreign: bool,
        currency: str | None,
        dedup_key: str,
        prodamus_id: str | None = None,
        local_order_id: str | None = None,
        is_renewal_flag: bool = False,
        is_subscription: bool = False,
        is_auto_debit: bool = False,
        profile_id: str | None = None,
        plan_id: str | None = None,
        payment_num: int | None = None,
        date_next_payment=None,
        phone: str | None = None,
        email: str | None = None,
        mark_contacts_verified: bool = False,
        reuse_payment_id: int | None = None,
    ) -> tuple[bool, Any, bool]:
        """Атомарно: проверка дубля -> продление доступа -> заказ paid -> запись в payments.

        Возвращает `(applied, paid_until, is_renewal)`. При повторе/дубликате
        `applied=False` и ничего не меняется. При повреждённом `paid_until` бросает
        ValueError и откатывает всю транзакцию.
        """
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Дубликат по ключу платежа (привязанные/зачисленные)
                async with self.conn.execute(
                    "SELECT id, applied FROM payments WHERE dedup_key = ? LIMIT 1", (dedup_key,)
                ) as cur:
                    existing_row = await cur.fetchone()
                if existing_row is not None and int(existing_row["applied"]) == 1:
                    await self.conn.rollback()
                    return False, None, False

                # 2. Дубликат по внутреннему ID платежа Prodamus (реальная выдача уже была)
                if prodamus_id:
                    async with self.conn.execute(
                        """SELECT id FROM payments
                           WHERE order_id = ? AND kind = 'paid' AND tg_id IS NOT NULL
                             AND (COALESCE(applied, 1) = 1) LIMIT 1""",
                        (prodamus_id,),
                    ) as cur:
                        if await cur.fetchone() is not None:
                            await self.conn.rollback()
                            return False, None, False

                # 3. Ключ идемпотентности рекуррентных платежей profile_id + payment_num
                if profile_id and payment_num is not None:
                    async with self.conn.execute(
                        """SELECT id FROM payments
                           WHERE kind = 'paid' AND COALESCE(applied, 0) = 1
                             AND profile_id = ? AND payment_num = ? LIMIT 1""",
                        (str(profile_id), int(payment_num)),
                    ) as cur:
                        if await cur.fetchone() is not None:
                            await self.conn.rollback()
                            return False, None, False

                # 4. Заказ магазина уже оплачен (для НЕ-автосписания это тот же счёт)
                order_row = None
                if local_order_id:
                    async with self.conn.execute(
                        "SELECT * FROM orders WHERE order_id = ?", (local_order_id,)
                    ) as cur:
                        r = await cur.fetchone()
                        order_row = dict(r) if r else None
                if order_row is not None and order_row["status"] == "paid" and not is_auto_debit:
                    await self.conn.rollback()
                    return False, None, False

                # 5. Пользователь и его текущая дата
                now = utcnow()
                now_iso_str = to_iso(now)
                async with self.conn.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,)) as cur:
                    urow = await cur.fetchone()
                if urow is None:
                    await self.conn.execute(
                        "INSERT INTO users (tg_id, status, created_at, updated_at) VALUES (?, 'new', ?, ?)",
                        (tg_id, now_iso_str, now_iso_str),
                    )
                    async with self.conn.execute("SELECT * FROM users WHERE tg_id = ?", (tg_id,)) as cur:
                        urow = await cur.fetchone()
                user = dict(urow)
                current_until = from_iso(user.get("paid_until"))
                if user.get("paid_until") and current_until is None:
                    raise ValueError("Invalid paid_until; manual investigation required")
                renewal = bool(current_until and current_until > now)

                prev_next = from_iso(user.get("next_payment_at"))
                manual_longer = (
                    user.get("exact_access_end")
                    or (user.get("access_source") == "manual" and not int(user.get("prodamus_active") or 0))
                )
                out_of_order = bool(
                    is_auto_debit and prev_next is not None and date_next_payment is not None
                    and date_next_payment <= prev_next
                )
                if (is_auto_debit or is_subscription) and date_next_payment is not None and date_next_payment > now:
                    if out_of_order:
                        # Устаревшее/внеочередное уведомление об оплате: доступ не срезаем.
                        until = current_until if (current_until and current_until > now) else (date_next_payment if date_next_payment > now else now + timedelta(days=days))
                        if not current_until or current_until < now + timedelta(days=days):
                            until = max(until, date_next_payment)
                    elif manual_longer and current_until is not None:
                        until = max(date_next_payment, current_until)
                    else:
                        # Авторитетная дата следующего списания у Prodamus — конец оплаченного периода.
                        until = date_next_payment
                elif out_of_order and current_until is not None:
                    until = current_until
                else:
                    base = current_until if (current_until and current_until > now) else now
                    until = base + timedelta(days=days)

                # 6. Обновление прав доступа и флагов подписки
                recurring_sub_payment = (
                    is_subscription or is_auto_debit
                    or (order_row is not None and int(order_row.get("is_recurring") or 0) == 1)
                )
                if is_foreign:
                    # Валютный/зарубежный разовый платёж: никакого автопродления в Prodamus,
                    # cancelled_at человека НЕ трогаем (это не кнопка «отменить подписку»).
                    auto_renew_val = 0
                    clear_cancelled = False
                    prodamus_active_val = 0
                    last_cur_val = (currency or user.get("last_currency") or "usd").lower()
                elif recurring_sub_payment:
                    auto_renew_val = 1
                    clear_cancelled = True
                    prodamus_active_val = 1
                    last_cur_val = "rub"
                else:
                    auto_renew_val = int(user.get("auto_renew") if user.get("auto_renew") is not None else 0)
                    clear_cancelled = False
                    prodamus_active_val = int(user.get("prodamus_active") or 0)
                    last_cur_val = currency or "rub"

                cancel_clause = "cancelled_at = NULL," if clear_cancelled else ""
                base_params: list[Any] = [
                    to_iso(until),
                    now_iso_str,
                    auto_renew_val,
                    last_cur_val,
                    prodamus_active_val,
                ]
                extra_params: list[Any] = []
                next_at_set = ""
                if date_next_payment is not None and (is_auto_debit or is_subscription):
                    next_at_set = "next_payment_at = ?,"
                    extra_params.append(next_pay_iso(date_next_payment))
                prof_set = "prodamus_profile_id = COALESCE(NULLIF(prodamus_profile_id, ''), NULLIF(?, '')),"
                extra_params.append(str(profile_id) if profile_id else None)
                plan_set = "prodamus_subscription_id = COALESCE(prodamus_subscription_id, NULLIF(?, '')),"
                extra_params.append(str(plan_id) if plan_id else None)

                # Подтверждаем контакты, если они пришли по собственной ссылке заказа
                # или совпадают с ранее сохранённым проверенным контактом.
                set_contacts_sql = ""
                contact_params: list[Any] = []
                if phone:
                    set_contacts_sql += "phone = ?,\n"
                    contact_params.append(phone)
                    if mark_contacts_verified:
                        set_contacts_sql += "phone_verified = 1,\n"
                if email:
                    set_contacts_sql += "email = ?,\n"
                    contact_params.append(email)
                    if mark_contacts_verified:
                        set_contacts_sql += "email_verified = 1,\n"

                sql = f"""
                    UPDATE users SET
                        status = 'active',
                        paid_until = ?,
                        last_payment_at = ?,
                        exact_access_end = 0,
                        reminder_sent_for = NULL,
                        reminder_stage = 0,
                        access_source = 'prodamus',
                        auto_renew = ?,
                        {cancel_clause}
                        last_currency = ?,
                        prodamus_active = ?,
                        grace_until = NULL,
                        {next_at_set}
                        {prof_set}
                        {plan_set}
                        {set_contacts_sql}
                        updated_at = ?
                    WHERE tg_id = ?
                """
                await self.conn.execute(
                    sql,
                    [*base_params, *extra_params, *contact_params, now_iso_str, tg_id],
                )

                if local_order_id:
                    first_paid = order_row is None or order_row["status"] != "paid"
                    await self.conn.execute(
                        "UPDATE orders SET status='paid', paid_at=? WHERE order_id=?",
                        (now_iso_str, local_order_id),
                    )
                    if first_paid and order_row and order_row.get("promo_code"):
                        await self.conn.execute(
                            "UPDATE promos SET used_count=used_count+1 WHERE code=?",
                            (order_row["promo_code"],),
                        )

                # 7. Журнал платежей: одна строка на dedup_key (обновляем ранее непривязанную)
                payment_row_id = reuse_payment_id
                if payment_row_id is None and existing_row is not None:
                    payment_row_id = int(existing_row["id"])
                pd_order_val = prodamus_id or local_order_id or (order_row["order_id"] if order_row else None)
                raw_json = json.dumps(raw, ensure_ascii=False, default=str)
                is_ren = 1 if (renewal or is_auto_debit or is_renewal_flag) else 0
                if payment_row_id is not None:
                    await self.conn.execute(
                        """UPDATE payments SET order_id = COALESCE(?, order_id), tg_id = ?, amount = ?,
                           kind = 'paid', is_renewal = ?, status_text = ?, raw = ?,
                           local_order_id = COALESCE(?, local_order_id), applied = 1, profile_id = ?, payment_num = ?
                           WHERE id = ?""",
                        (
                            pd_order_val, tg_id, amount, is_ren, status_text, raw_json,
                            local_order_id, profile_id, payment_num, payment_row_id,
                        ),
                    )
                else:
                    await self.conn.execute(
                        """INSERT INTO payments
                           (order_id, tg_id, amount, kind, is_renewal, status_text, raw, created_at,
                            local_order_id, dedup_key, applied, profile_id, payment_num)
                           VALUES (?, ?, ?, 'paid', ?, ?, ?, ?, ?, ?, 1, ?, ?)
                           ON CONFLICT(dedup_key) DO UPDATE SET
                             tg_id = excluded.tg_id, applied = 1""",
                        (
                            pd_order_val, tg_id, amount, is_ren, status_text, raw_json, now_iso_str,
                            local_order_id, dedup_key, profile_id, payment_num,
                        ),
                    )
                await self.conn.commit()
                return True, until, renewal
            except BaseException:
                await self.conn.rollback()
                raise

    async def last_successful_payment(self, tg_id: int) -> dict | None:
        return await self._fetchone(
            """
            SELECT * FROM payments WHERE tg_id = ? AND kind = 'paid' AND COALESCE(applied, 1) = 1
            ORDER BY id DESC LIMIT 1
            """,
            (tg_id,),
        )

    async def has_linked_successful_payment(self, prodamus_order_id: str) -> bool:
        if not prodamus_order_id:
            return False
        row = await self._fetchone(
            """SELECT 1 FROM payments WHERE order_id = ? AND kind = 'paid'
               AND tg_id IS NOT NULL AND COALESCE(applied, 1) = 1 LIMIT 1""",
            (prodamus_order_id,),
        )
        return row is not None

    # -------------------------------------------------------------------- promos

    async def create_promo(
        self,
        code: str,
        discount_percent: int,
        max_uses: int = 0,
        expires_at: str | None = None,
    ) -> None:
        await self._write(
            """
            INSERT INTO promos (code, discount_percent, max_uses, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                discount_percent = excluded.discount_percent,
                max_uses = excluded.max_uses,
                expires_at = excluded.expires_at,
                active = 1
            """,
            (code.upper(), discount_percent, max_uses, expires_at, now_iso()),
        )

    async def get_promo(self, code: str) -> dict | None:
        return await self._fetchone("SELECT * FROM promos WHERE code = ?", (code.strip().upper(),))

    async def promo_is_valid(self, code: str) -> tuple[bool, str]:
        promo = await self.get_promo(code)
        if not promo:
            return False, "Промокод не найден. Проверьте написание."
        if not promo["active"]:
            return False, "Этот промокод больше не действует."
        if promo["expires_at"] and promo["expires_at"] <= now_iso():
            return False, "Срок действия промокода истёк."
        if promo["max_uses"] and promo["used_count"] >= promo["max_uses"]:
            return False, "Лимит использований промокода исчерпан."
        return True, ""

    async def use_promo(self, code: str) -> None:
        await self._write("UPDATE promos SET used_count = used_count + 1 WHERE code = ?", (code.upper(),))

    async def list_promos(self) -> list[dict]:
        return await self._fetchall("SELECT * FROM promos ORDER BY created_at DESC")

    async def deactivate_promo(self, code: str) -> bool:
        promo = await self.get_promo(code)
        if not promo:
            return False
        await self._write("UPDATE promos SET active = 0 WHERE code = ?", (code.upper(),))
        return True

    # --------------------------------------------------------------------- stats

    async def stats(self) -> dict:
        total = await self._fetchone("SELECT COUNT(*) AS c FROM users WHERE tg_id > 0")
        active = await self._fetchone(
            "SELECT COUNT(*) AS c FROM users WHERE status = 'active' AND tg_id > 0 AND paid_until > ?",
            (now_iso(),),
        )
        payment_totals = """
            WITH ranked AS (
                SELECT amount, created_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY CASE WHEN COALESCE(dedup_key, order_id) IS NULL
                            THEN 'row:' || id ELSE COALESCE(dedup_key, order_id) END
                        ORDER BY id DESC
                    ) AS rn,
                    MIN(created_at) OVER (
                        PARTITION BY CASE WHEN COALESCE(dedup_key, order_id) IS NULL
                            THEN 'row:' || id ELSE COALESCE(dedup_key, order_id) END
                    ) AS first_seen
                FROM payments WHERE kind = 'paid'
            )
        """
        revenue = await self._fetchone(
            payment_totals + "SELECT COALESCE(SUM(amount), 0) AS s, COUNT(*) AS c FROM ranked WHERE rn=1"
        )
        month_start = to_iso(utcnow().replace(day=1, hour=0, minute=0, second=0))
        month = await self._fetchone(
            payment_totals
            + "SELECT COALESCE(SUM(amount), 0) AS s, COUNT(*) AS c FROM ranked WHERE rn=1 AND first_seen >= ?",
            (month_start,),
        )
        fresh = await self._fetchone(
            "SELECT COUNT(*) AS c FROM users WHERE tg_id > 0 AND created_at >= ?", (month_start,)
        )
        soon = await self._fetchone(
            """
            SELECT COUNT(*) AS c FROM users
            WHERE status = 'active' AND tg_id > 0 AND paid_until IS NOT NULL
              AND paid_until > ? AND paid_until <= ?
            """,
            (now_iso(), to_iso(utcnow().replace(microsecond=0) + _days(3))),
        )
        cancelled = await self._fetchone(
            """
            SELECT COUNT(*) AS c FROM users
            WHERE status = 'active' AND tg_id > 0 AND paid_until > ? AND COALESCE(auto_renew, 1) = 0
            """,
            (now_iso(),),
        )
        return {
            "users_total": int(total["c"] if total else 0),
            "users_new_month": int(fresh["c"] if fresh else 0),
            "active": int(active["c"] if active else 0),
            "revenue_total": revenue["s"] if revenue else 0,
            "payments_total": int(revenue["c"] if revenue else 0),
            "revenue_month": month["s"] if month else 0,
            "payments_month": int(month["c"] if month else 0),
            "expiring_3d": int(soon["c"] if soon else 0),
            "autorenew_off": int(cancelled["c"] if cancelled else 0),
        }


def next_pay_iso(dt) -> str | None:
    return to_iso(dt) if dt is not None else None


def _payment_contacts(row: dict) -> tuple[str | None, str | None]:
    raw = row.get("raw")
    if raw:
        try:
            data = json.loads(raw) if isinstance(raw, str) else dict(raw)
            if isinstance(data, dict):
                phone = data.get("customer_phone")
                email = data.get("customer_email")
                return (
                    str(phone) if phone not in (None, "") else None,
                    str(email).strip().lower() if email not in (None, "") else None,
                )
        except Exception:  # noqa: BLE001
            pass
    return None, None


__all__ = ["Database", "SCHEMA"]
