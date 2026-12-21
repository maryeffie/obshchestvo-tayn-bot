"""Автоматическое засчитывание оплаты, пришедшей без Telegram ID.

Реальный случай: заказ 51250997, 790 ₽, телефон +353871493051 — человек заплатил
по постоянной ссылке Prodamus, Telegram ID в уведомлении нет. Админ не должен
нажимать «Выдать доступ»: бот находит оплату по телефону/почте сам.
"""

from __future__ import annotations

import asyncio

from bot.handlers import user as user_handlers
from bot.utils import is_active

from .helpers import make_app
from .test_handlers import FakeCallback, FakeMessage, FakeState, _handler

PHONE = "+353871493051"
UNKNOWN_PAYMENT = {
    "order_id": "51250997",
    "payment_status": "success",
    "sum": "790",
    "currency": "rub",
    "customer_phone": PHONE,
    "customer_email": "kunde@example.com",
}


def test_payment_found_by_phone_when_user_presses_paid_button() -> None:
    async def scenario() -> None:
        app = await make_app()
        router = user_handlers.build_router(app)  # type: ignore[arg-type]

        # 1. вебхук: платёж без Telegram ID — админ получает уведомление
        await app.payments.handle(dict(UNKNOWN_PAYMENT))
        assert any("непонятно, кому открыть доступ" in t for t in app.bot.texts_to(111))

        # 2. человек пишет боту /start: телефон попадает в базу (как от Prodamus)
        message = FakeMessage("/start", user_id=700)
        await _handler(router, "message", "cmd_start")(message, FakeState())
        await app.db.save_contacts(700, PHONE, "kunde@example.com")

        # 3. нажимает «Я оплатил — проверить» — бот сам находит платёж
        call = FakeCallback("paid:notify", FakeMessage(user_id=700), user_id=700)
        await _handler(router, "callback_query", "cb_paid_notify")(call)

        user = await app.db.get_user(700)
        assert is_active(user), "доступ должен открыться автоматически"
        answers = " ".join(a["text"] for a in call.message.answers).lower()
        assert "оплата нашлась" in answers
        assert "Оплата нашлась" in call.answered[-1]
        # админу не пришлось ничего нажимать: заявка не ушла
        assert not any("сообщает об оплате" in t for t in app.bot.texts_to(111))
        # платёж привязан к участнику — второй раз не засчитается
        payment = await app.db.find_unmatched_payment(PHONE)
        assert payment is None

        await app.db.close()

    asyncio.run(scenario())


def test_start_claims_payment_without_admin() -> None:
    async def scenario() -> None:
        app = await make_app()
        await app.payments.handle(dict(UNKNOWN_PAYMENT))

        await app.db.upsert_user(701, "olenk1981", "Ольга")
        await app.db.save_contacts(701, PHONE, None)
        bot_router = user_handlers.build_router(app)  # type: ignore[arg-type]

        message = FakeMessage("/start", user_id=701)
        await _handler(bot_router, "message", "cmd_start")(message, FakeState())

        user = await app.db.get_user(701)
        assert is_active(user)
        answers = " ".join(a["text"] for a in message.answers).lower()
        assert "оплата нашлась" in answers
        assert len(app.bot.invites) == 2  # ссылки в канал и чат
        await app.db.close()

    asyncio.run(scenario())


def test_renewal_with_parent_order_id_is_credited_automatically() -> None:
    """Автопродление приходит с новым order_id, но помнит родительский заказ."""

    async def scenario() -> None:
        app = await make_app()
        _url, _amount, order_id, _d = await app.payments.create_payment_link(702)

        await app.payments.handle(
            {
                "order_id": "51250998",
                "parent_order_id": order_id,
                "payment_status": "success",
                "sum": "790",
                "currency": "rub",
            }
        )

        user = await app.db.get_user(702)
        assert is_active(user)
        assert user["paid_until"] is not None
        assert not any("непонятно" in t for t in app.bot.texts_to(111))
        await app.db.close()

    asyncio.run(scenario())


def test_pending_command_lists_unmatched_payments() -> None:
    async def scenario() -> None:
        from bot.handlers import admin as admin_handlers
        from tests.test_handlers import FakeMessage, _handler

        app = await make_app()
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        empty = FakeMessage("/pending", user_id=111)
        await _handler(router, "message", "cmd_pending")(empty)
        assert "Неразобранных оплат нет" in empty.answers[-1]["text"]

        await app.payments.handle(dict(UNKNOWN_PAYMENT))
        listed = FakeMessage("/pending", user_id=111)
        await _handler(router, "message", "cmd_pending")(listed)
        text = listed.answers[-1]["text"]
        assert "51250997" in text and PHONE in text
        assert "/grant ID" in text

        await app.db.close()

    asyncio.run(scenario())


def test_bare_extra_digits_are_not_a_login_and_profile_binds_renewals() -> None:
    """Цифры в «примечании» сами по себе доступ не открывают; привязка по заказу/profile_id — да."""
    async def scenario() -> None:
        app = await make_app()
        await app.db.upsert_user(7288954028, "maya1203000", "Майя")

        # Произвольное примечание с цифрами без нашего заказа — НЕ выдача чужому/по догадке
        unknown = await app.payments.handle(
            {
                "order_id": "9000001",
                "payment_status": "success",
                "sum": "790",
                "customer_extra": "7288954028",
            }
        )
        assert unknown == "unknown-user"
        assert not is_active(await app.db.get_user(7288954028))

        # А первая оплата с нашим заказом привязывает profile_id, и дальше работают автосписания
        _url, _amount, local_order, _d = await app.payments.create_payment_link(7288954028)
        first = await app.payments.handle(
            {
                "order_id": "9000002",
                "order_num": local_order,
                "payment_status": "success",
                "sum": "790",
                "subscription": {"id": "4242", "profile_id": "prof-777", "payment_num": "1", "active": "1"},
            }
        )
        assert first == "paid"
        assert is_active(await app.db.get_user(7288954028))
        await app.db.close()

    asyncio.run(scenario())


def test_raw_command_shows_payload_of_unknown_payment() -> None:
    async def scenario() -> None:
        from bot.handlers import admin as admin_handlers
        from tests.test_handlers import FakeMessage, _handler

        app = await make_app()
        await app.payments.handle(dict(UNKNOWN_PAYMENT))
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        message = FakeMessage("/raw 51250997", user_id=111)
        await _handler(router, "message", "cmd_raw")(message)
        text = message.answers[-1]["text"]
        assert "51250997" in text and PHONE in text

        missing = FakeMessage("/raw 111", user_id=111)
        await _handler(router, "message", "cmd_raw")(missing)
        assert "не найдено" in missing.answers[-1]["text"]
        await app.db.close()

    asyncio.run(scenario())


def test_admin_is_warned_when_links_cannot_be_delivered() -> None:
    """Человек заблокировал бота — ссылки не ушли, админ должен знать."""

    async def scenario() -> None:
        app = await make_app()
        app.bot.blocked_users.add(7288954028)

        ok, error = await app.access.send_access(7288954028)

        assert ok is False and error
        warning = app.bot.texts_to(111)[-1]
        assert "ссылки не доставлены" in warning
        assert "7288954028" in warning
        await app.db.close()

    asyncio.run(scenario())
