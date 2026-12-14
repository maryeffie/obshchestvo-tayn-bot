"""Напоминания о продлении должны приходить всем, у кого кончается период.

Раньше напоминания уходили только тем, у кого включено автопродление:
- оплатившие в валюте (разовый платёж, автосписания нет) — молчание;
- отменившие подписку — молчание.
Итог: человек просто вылетал из клуба без предупреждения.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from bot.utils import utcnow

from .helpers import make_app


async def _user_with_period(app, tg_id: int, days_left: float, **flags) -> dict:
    await app.db.upsert_user(tg_id, f"user{tg_id}", "Тест")
    await app.db.activate(tg_id, utcnow() + timedelta(days=days_left), source="prodamus")
    if flags.get("no_auto_renew"):
        await app.db.set_auto_renew(tg_id, False)
    if flags.get("cancelled"):
        await app.db.set_auto_renew(tg_id, False, cancelled=True)
    user = await app.db.get_user(tg_id)
    assert user is not None
    return user


def test_foreign_one_time_payment_gets_reminder() -> None:
    """Оплата в валюте = разовый платёж, автопродления нет — напоминание обязательно."""

    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 801, 2, no_auto_renew=True)

        result = await app.tasks.tick()

        assert result["reminded"] == 1
        assert app.bot.last_to(801) is not None
        assert "продлить" in app.bot.last_to(801)["text"].lower()
        await app.db.close()

    asyncio.run(scenario())


def test_cancelled_subscription_is_not_reminded() -> None:
    """Кто сам отказался от подписки — того не уговариваем."""

    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 802, 2, cancelled=True)

        result = await app.tasks.tick()

        assert result["reminded"] == 0
        assert app.bot.last_to(802) is None
        await app.db.close()

    asyncio.run(scenario())


def test_reminder_is_sent_once_per_stage() -> None:
    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 803, 2, no_auto_renew=True)

        assert (await app.tasks.tick())["reminded"] == 1
        assert (await app.tasks.tick())["reminded"] == 0  # второй раз не спамим
        await app.db.close()

    asyncio.run(scenario())


def test_manual_payer_gets_grace_days_cancelled_user_does_not() -> None:
    """Разовый плательщик получает отсрочку, отменивший подписку — нет."""

    async def scenario() -> None:
        app = await make_app(grace_days=3)
        # период кончился 12 часов назад
        await _user_with_period(app, 804, -0.5, no_auto_renew=True)
        await _user_with_period(app, 805, -0.5, cancelled=True)

        await app.tasks.tick()

        assert (await app.db.get_user(804))["status"] == "active"   # ещё в отсрочке
        assert (await app.db.get_user(805))["status"] == "expired"  # отменил сам
        await app.db.close()

    asyncio.run(scenario())


def test_reminders_and_remindtest_commands() -> None:
    async def scenario() -> None:
        from bot.handlers import admin as admin_handlers
        from tests.test_handlers import FakeMessage, _handler

        app = await make_app()
        await _user_with_period(app, 806, 2, no_auto_renew=True)
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        listing = FakeMessage("/reminders", user_id=111)
        await _handler(router, "message", "cmd_reminders")(listing)
        assert "806" in listing.answers[-1]["text"]

        test = FakeMessage("/remindtest 806", user_id=111)
        await _handler(router, "message", "cmd_remindtest")(test)
        assert "Напоминание отправлено" in test.answers[-1]["text"]
        assert app.bot.last_to(806) is not None

        empty = FakeMessage("/remindtest", user_id=111)
        await _handler(router, "message", "cmd_remindtest")(empty)
        assert "/remindtest 5593262851" in empty.answers[-1]["text"]
        await app.db.close()

    asyncio.run(scenario())


def test_existing_broken_records_are_repaired_on_start() -> None:
    """У оплативших в валюте стоял reminder_stage=99 — миграция возвращает напоминания."""

    async def scenario() -> None:
        import tempfile
        from pathlib import Path

        from bot.db import Database

        tmp = Path(tempfile.mkdtemp()) / "club.db"
        app = await make_app(db_path=str(tmp))
        await _user_with_period(app, 807, 2)  # оплатил, всё активно
        await app.db._write("UPDATE users SET reminder_stage = 99 WHERE tg_id = 807")
        assert (await app.db.get_user(807))["reminder_stage"] == 99

        # «перезапуск бота»: та же база, инициализируется заново
        path = app.db.path
        await app.db.close()
        again = Database(path)
        await again.connect()
        await again.init()

        assert (await again.get_user(807))["reminder_stage"] == 0
        await again.close()

    asyncio.run(scenario())


def test_reminders_screen_shows_who_is_already_notified() -> None:
    async def scenario() -> None:
        from bot.handlers import admin as admin_handlers
        from tests.test_handlers import FakeMessage, _handler

        app = await make_app()
        await _user_with_period(app, 810, 2, no_auto_renew=True)
        await _user_with_period(app, 811, 2, no_auto_renew=True)
        await app.tasks.tick()  # напоминание ушло обоим

        router = admin_handlers.build_router(app)  # type: ignore[arg-type]
        listing = FakeMessage("/reminders", user_id=111)
        await _handler(router, "message", "cmd_reminders")(listing)
        text = listing.answers[-1]["text"]
        assert "отправлено" in text
        assert "уйдёт в ближайшие 10 минут" not in text
        await app.db.close()

    asyncio.run(scenario())


def test_admin_is_warned_when_reminder_cannot_be_delivered() -> None:
    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 812, 2, no_auto_renew=True)
        app.bot.blocked_users.add(812)

        await app.tasks.tick()

        warning = app.bot.texts_to(111)[-1]
        assert "не доставлено" in warning
        assert "812" in warning
        await app.db.close()

    asyncio.run(scenario())
