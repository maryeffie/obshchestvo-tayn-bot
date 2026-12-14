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


def test_reminder_offers_rubles_and_currency() -> None:
    """В напоминании — два пути: рубли ссылкой, валюта через «напишите нам»."""

    async def scenario() -> None:
        from tests.helpers import buttons_of

        app = await make_app()
        await _user_with_period(app, 820, 2)
        await app.db.set_last_currency(820, "eur")  # платил в валюте

        await app.tasks.tick()

        message = app.bot.last_to(820)
        assert message is not None
        keyboard = message["keyboard"]
        assert keyboard is not None
        assert "Продлить в рублях" in buttons_of(keyboard)
        assert "Оплатить в другой валюте" in buttons_of(keyboard)

        # рублёвая кнопка — прямая ссылка на подписку Prodamus
        rub_button = keyboard.inline_keyboard[0][0]
        assert rub_button.url and "order_id=tg820-" in rub_button.url
        # ни одной бессрочной валютной ссылки
        assert not any(
            "g7d0lTx" in (getattr(b, "url", "") or "")
            for row in keyboard.inline_keyboard
            for b in row
        )
        # валюта — кнопка-сценарий, а не ссылка
        currency_button = keyboard.inline_keyboard[1][0]
        assert currency_button.callback_data == "cur:menu"

        await app.db.close()

    asyncio.run(scenario())


def test_reminder_for_ruble_payer_still_has_direct_payment_link() -> None:
    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 821, 2)

        await app.tasks.tick()

        keyboard = app.bot.last_to(821)["keyboard"]
        urls = [
            getattr(button, "url", None)
            for row in keyboard.inline_keyboard
            for button in row
        ]
        assert any(urls), "рублевому плательщику даём прямую ссылку на оплату"
        await app.db.close()

    asyncio.run(scenario())


def test_currency_screen_has_paid_button() -> None:
    async def scenario() -> None:
        from bot.keyboards import foreign_request_kb
        from tests.helpers import buttons_of

        keyboard = foreign_request_kb("https://t.me/m/gavHrzZfNjFk")
        assert "Я оплатил — проверить" in buttons_of(keyboard)

    asyncio.run(scenario())


def test_force_resend_repeats_reminder_with_new_buttons() -> None:
    """После смены текста/кнопок напоминание можно разослать заново всем."""

    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 830, 2)
        await _user_with_period(app, 831, 2, no_auto_renew=True)

        first = await app.tasks.send_renewal_reminders()
        assert first == 2
        # второй обычный проход — тишина, повторов нет
        assert await app.tasks.send_renewal_reminders() == 0
        before = len(app.bot.sent)

        # принудительная рассылка — уходит ещё раз, даже «уже напомненным»
        again = await app.tasks.send_renewal_reminders(force=True)
        assert again == 2
        assert len(app.bot.sent) == before + 2
        await app.db.close()

    asyncio.run(scenario())


def test_force_resend_skips_people_whose_period_already_closed() -> None:
    """Кому доступ уже пора закрывать — не уговариваем продлить."""

    async def scenario() -> None:
        app = await make_app()
        await _user_with_period(app, 832, -10)

        assert await app.tasks.send_renewal_reminders(force=True) == 0
        assert app.bot.last_to(832) is None
        await app.db.close()

    asyncio.run(scenario())


def test_admin_can_resend_all_reminders_from_panel() -> None:
    async def scenario() -> None:
        from bot.handlers import admin as admin_handlers
        from tests.helpers import buttons_of
        from tests.test_handlers import FakeCallback, FakeMessage, _handler

        app = await make_app()
        await _user_with_period(app, 833, 2)
        await _user_with_period(app, 834, 2, no_auto_renew=True)
        await app.tasks.tick()  # обоим уже напомнили

        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        # 1. команда показывает подтверждение с количеством получателей
        ask = FakeMessage("/remindall", user_id=111)
        await _handler(router, "message", "cmd_remind_all")(ask)
        assert "2" in ask.answers[-1]["text"]
        assert "Разослать?" in ask.answers[-1]["text"]

        # 2. кнопка панели тоже спрашивает
        panel = FakeMessage("", user_id=111)
        call = FakeCallback("adm:remindall", panel, user_id=111)
        await _handler(router, "callback_query", "cb_remind_all_ask")(call)
        assert "Разослать?" in panel.answers[-1]["text"]
        assert "разослать заново (2)" in buttons_of(panel.answers[-1]["keyboard"])

        # 3. подтверждение — рассылка уходит повторно
        sent_before = len(app.bot.sent)
        confirm = FakeMessage("", user_id=111)
        yes = FakeCallback("adm:remindall:yes", confirm, user_id=111)
        await _handler(router, "callback_query", "cb_remind_all_yes")(yes)
        assert len(app.bot.sent) == sent_before + 2
        assert "Разослано: 2" in confirm.answers[-1]["text"]
        await app.db.close()

    asyncio.run(scenario())


def test_resend_all_reports_when_nobody_to_remind() -> None:
    async def scenario() -> None:
        from bot.handlers import admin as admin_handlers
        from tests.test_handlers import FakeMessage, _handler

        app = await make_app()
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        empty = FakeMessage("/remindall", user_id=111)
        await _handler(router, "message", "cmd_remind_all")(empty)
        assert "Рассылать нечего" in empty.answers[-1]["text"]
        await app.db.close()

    asyncio.run(scenario())
