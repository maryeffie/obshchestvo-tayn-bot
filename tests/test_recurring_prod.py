"""Регрессионные проверки боевого сбоя 18–21 декабря и матрицы автосписаний.

Воспроизводим реальную конфигурацию клуба «Общество тайн»:
формы `prostranstvosimvolov.payform.ru`, ID тарифа подписки `3135187`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession, FormData, web

from bot.db import Database
from bot.handlers import admin as admin_handlers
from bot.handlers import user as user_handlers
from bot.prodamus import sign_payload
from bot.utils import from_iso, is_active, to_iso, utcnow
from bot.webhook import create_webhook_app

from .helpers import buttons_of, make_app
from .test_handlers import FakeCallback, FakeMessage, FakeState, _handler

PROD_FORM = "https://prostranstvosimvolov.payform.ru"
TARIFF = 3135187


def _prod_overrides(**extra):
    base = dict(
        prodamus_form_url=PROD_FORM,
        prodamus_subscription_id=TARIFF,
        price=790,
        grace_days=3,
        reminder_days_before=3,
    )
    base.update(extra)
    return base


def _flat_with_sub(outer: dict, sub: dict) -> dict:
    flat = dict(outer)
    for k, v in sub.items():
        flat[f"subscription[{k}]"] = v
    return flat


def _urls_of(message: dict | None) -> list[str]:
    if not message or not message.get("keyboard"):
        return []
    return [
        b.url
        for row in message["keyboard"].inline_keyboard
        for b in row
        if getattr(b, "url", None)
    ]


# ================================================================ 1. Покупки и ссылки


def test_payment_link_uses_local_order_num_and_never_tg_user_id():
    async def scenario():
        app = await make_app(**_prod_overrides())
        url, amount, order_id, discount = await app.payments.create_payment_link(70001)
        q = parse_qs(urlsplit(url).query)
        assert url.startswith(PROD_FORM + "?")
        assert q["order_id"] == [order_id] and order_id.startswith("tg70001-")
        assert q["customer_extra"] == [f"order:{order_id}"]
        assert q["subscription"] == [str(TARIFF)]
        assert q["do"] == ["pay"]
        assert "tg_user_id" not in q and discount == 0 and amount == 790
        await app.db.close()

    asyncio.run(scenario())


def test_active_recurring_user_never_gets_subscription_paywall():
    async def scenario():
        app = await make_app(**_prod_overrides())
        router = user_handlers.build_router(app)
        await app.db.upsert_user(70002)
        _, _, local_order, _ = await app.payments.create_payment_link(70002)
        assert await app.payments.handle(
            {
                "order_id": "310002",
                "order_num": local_order,
                "payment_status": "success",
                "sum": "790",
                "subscription": {
                    "id": str(TARIFF), "profile_id": "prof-a2",
                    "payment_num": "1", "active": "1",
                },
            }
        ) in {"paid", "renewed"}
        u = await app.db.get_user(70002)
        assert u is not None and int(u["prodamus_active"]) == 1 and is_active(u)

        call = FakeCallback("join", FakeMessage(user_id=70002), user_id=70002)
        await _handler(router, "callback_query", "cb_join")(call, FakeState())
        answer = call.message.answers[-1]
        assert "уже действует" in answer["text"].lower()
        urls = [b.url for row in answer["keyboard"].inline_keyboard for b in row if getattr(b, "url", None)]
        assert not any("subscription=" in url for url in urls), urls
        assert buttons_of(answer["keyboard"])
        await app.db.close()

    asyncio.run(scenario())


# ================================================================ 2. Webhook: два URL, идемпотентность, multipart


def test_both_urls_and_webhook_url_fields_match_real_renewal_flow():
    """Первый платёж по общему URL, автосписания и события подписки — по URL подписки.

    Повторная доставка того же списания на второй URL НЕ продлевает второй раз.
    """
    async def scenario():
        app = await make_app(**_prod_overrides())
        secret = app.settings.prodamus_secret
        runner = web.AppRunner(create_webhook_app(app), access_log=None)
        try:
            await app.db.upsert_user(70101)
            _, _, local_order, _ = await app.payments.create_payment_link(70101)

            first_outer = {
                "date": "2026-12-18T12:00:00+03:00",
                "order_id": "500001",           # внутренний номер Prodamus (только цифры!)
                "order_num": local_order,        # наш номер заказа
                "sum": "790",
                "currency": "rub",
                "payment_status": "success",
                "customer_phone": "+79161234567",
                "customer_email": "marina@example.com",
            }
            first_sub = {
                "type": "action",
                "action_code": "auto_payment",
                "id": str(TARIFF),
                "profile_id": "prof-70101",
                "payment_num": "1",
                "autopayment": "0",
                "active": "1",
            }
            first_nested = {**first_outer, "subscription": first_sub}
            flat_first = _flat_with_sub(first_outer, first_sub)

            auto_outer = {
                "date": "2027-01-17T10:05:00+03:00",
                "order_id": "500099",
                "order_num": "",                 # автосписание НЕ содержит order_num!
                "sum": "790",
                "currency": "rub",
                "customer_phone": "+79161234567",
                "customer_email": "marina@example.com",
            }
            auto_sub = {
                "type": "action",
                "action_code": "auto_payment",
                "id": str(TARIFF),
                "profile_id": "prof-70101",
                "payment_num": "2",
                "autopayment": "1",
                "active": "1",
                "active_user": "1",
                "date_next_payment": "2027-02-16 12:00:00",
            }
            auto_nested = {**auto_outer, "subscription": auto_sub}
            flat_auto = _flat_with_sub(auto_outer, auto_sub)

            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}{app.settings.webhook_path}"

            def mp(d):
                fd = FormData(default_to_multipart=True)
                for k, v in d.items():
                    fd.add_field(k, v)
                return fd

            async with ClientSession() as s:
                async with s.post(url, data=mp(flat_first), headers={"Sign": sign_payload(first_nested, secret)}) as r:
                    assert r.status == 200
                u = await app.db.get_user(70101)
                assert u["status"] == "active" and u["prodamus_profile_id"] == "prof-70101"
                assert u["prodamus_active"] == 1 and u["auto_renew"] == 1
                assert from_iso(u["paid_until"]) > utcnow()

                # Автосписание без order_num и без customer_extra — находим по profile_id
                async with s.post(url, data=mp(flat_auto), headers={"Sign": sign_payload(auto_nested, secret)}) as r:
                    assert r.status == 200
                after_auto = (await app.db.get_user(70101))["paid_until"]
                assert after_auto == "2027-02-16T09:00:00+00:00"

                # Доставка на ВТОРОЙ URL (тот же списание, тот же internal order_id, другое время в date — с тем же date)
                # или точная повторная доставка на второй адрес (тот же JSON) -> 200 и duplicate!
                async with s.post(
                    url + "?source=general", data=flat_auto,
                    headers={"Sign": sign_payload(flat_auto, secret)},
                ) as r:
                    assert r.status == 200
                assert (await app.db.get_user(70101))["paid_until"] == after_auto
                st = await app.db.stats()
                # Только ДВА платежа в базе (первый и одно автосписание), а не три
                assert st["payments_total"] == 2, st
        finally:
            await runner.cleanup()
            await app.db.close()

    asyncio.run(scenario())


# ================================================================ 3. Напоминания и кик активных подписчиков


def test_active_recurring_never_reminded_and_never_kicked_even_past_local_date():
    async def scenario():
        app = await make_app(**_prod_overrides(grace_days=1))
        await app.db.upsert_user(70201, "sub", "Подписчик")
        # Prodamus подтвердил активную подписку (первый платёж или автосписание)
        _, _, local_order, _ = await app.payments.create_payment_link(70201)
        assert await app.payments.handle(
            {
                "order_id": "600001", "order_num": local_order, "payment_status": "success", "sum": "790",
                "subscription": {"id": str(TARIFF), "profile_id": "prof-70201", "payment_num": "1", "active": "1"},
            }
        ) in {"paid", "renewed"}

        # Локальная дата устарела на 10 дней (например, вебхук автосписания потерялся), но prodamus_active=1!
        past = to_iso(utcnow() - timedelta(days=10))
        await app.db._write("UPDATE users SET paid_until = ? WHERE tg_id = 70201", (past,))
        app.bot.clear()

        r1 = await app.tasks.tick()
        r2 = await app.tasks.tick()
        assert r1 == {"reminded": 0, "expired": 0} and r2 == {"reminded": 0, "expired": 0}
        u = await app.db.get_user(70201)
        assert u["status"] == "active" and int(u["prodamus_active"]) == 1
        assert app.bot.banned == []
        assert app.bot.texts_to(70201) == []
        # Админ предупреждён ОДИН раз, а не спамится каждые 10 минут
        admin_warns = [t for t in app.bot.texts_to(111) if "неподтвержд" in t.lower() or "числится" in t.lower() or "Prodamus" in t]
        assert len(admin_warns) == 1, app.bot.texts_to(111)
        await app.db.close()

    asyncio.run(scenario())


def test_auto_payment_reminder_marks_subscription_active_without_grant_or_links():
    async def scenario():
        app = await make_app(**_prod_overrides())
        await app.db.upsert_user(70202)
        until = utcnow() + timedelta(days=20)
        await app.db.activate(70202, until, prodamus_active=False)
        await app.db.bind_profile_id(70202, "prof-remind", str(TARIFF))
        app.bot.clear()

        res = await app.payments.handle(
            {
                "date": utcnow().isoformat(),
                "subscription[type]": "notification",
                "subscription[notification_code]": "auto_payment_reminder",
                "subscription[id]": str(TARIFF),
                "subscription[profile_id]": "prof-remind",
                "subscription[cost]": "790",
            }
        )
        assert res == "info"
        u = await app.db.get_user(70202)
        assert int(u["prodamus_active"]) == 1  # активна!
        assert u["last_payment_at"] is not None
        assert abs((from_iso(u["paid_until"]) - until).total_seconds()) < 2
        assert (await app.db.stats())["payments_total"] == 0
        assert await app.tasks.send_renewal_reminders(force=True) == 0
        assert app.bot.texts_to(70202) == []
        await app.db.close()

    asyncio.run(scenario())


# ================================================================ 4. Неудачные списания и ретраи Prodamus


def test_failed_retry_keeps_access_no_buy_link_and_still_not_kicked():
    async def scenario():
        app = await make_app(**_prod_overrides())
        await app.db.upsert_user(70301)
        until = utcnow() + timedelta(days=5)
        await app.db.activate(70301, until, prodamus_active=True)
        await app.db.bind_profile_id(70301, "prof-retry", str(TARIFF))
        app.bot.clear()

        for attempt in range(3):
            res = await app.payments.handle(
                {
                    "date": utcnow().isoformat(),
                    "order_num": "",
                    "subscription[type]": "notification",
                    "subscription[notification_code]": "auto_payment",
                    "subscription[action_code]": "auto_payment",
                    "subscription[id]": str(TARIFF),
                    "subscription[profile_id]": "prof-retry",
                    "subscription[payment_num]": "2",
                    "subscription[error_code]": "not_enough_funds",
                    "subscription[last_attempt]": "no",
                    "subscription[active]": "1",
                }
            )
            assert res == "retry-failed"

        u = await app.db.get_user(70301)
        assert u["status"] == "active" and int(u["prodamus_active"]) == 1
        assert from_iso(u["paid_until"]) > utcnow() + timedelta(days=4)
        assert not u["cancelled_at"]

        # Пользователю сообщили максимум один раз в сутки и БЕЗ ссылок «купить новую подписку»
        to_user = [m for m in app.bot.sent if m["chat_id"] == 70301]
        assert len(to_user) <= 1
        for m in to_user:
            assert not any("payform" in (u or "") or "subscription=" in (u or "") for u in _urls_of(m))

        # Даже если локальная дата уже прошла — во время повторных попыток не исключаем!
        await app.db._write(
            "UPDATE users SET paid_until = ? WHERE tg_id = 70301",
            (to_iso(utcnow() - timedelta(days=1)),),
        )
        app.bot.clear()
        assert (await app.tasks.tick())["expired"] == 0
        assert (await app.tasks.send_renewal_reminders(force=True)) == 0
        assert app.bot.banned == []
        await app.db.close()

    asyncio.run(scenario())


def test_deactivation_and_finish_preserve_paid_period_and_cancelled_gets_zero_grace():
    async def scenario():
        app = await make_app(**_prod_overrides(grace_days=2))
        await app.db.upsert_user(70401)
        until = utcnow() + timedelta(days=10)
        await app.db.activate(70401, until, prodamus_active=True)
        await app.db.bind_profile_id(70401, "prof-d1", str(TARIFF))

        # Сам отменил в кабинете Prodamus: списаний больше не будет, доступ до paid_until сохраняется!
        res = await app.payments.handle(
            {
                "type": "action", "action_code": "deactivation",
                "subscription": {"id": str(TARIFF), "profile_id": "prof-d1", "active": "0", "active_user": "0", "active_manager": "0"},
            }
        )
        assert res == "subscription-cancelled"
        u = await app.db.get_user(70401)
        assert int(u["prodamus_active"]) == 0 and int(u["auto_renew"]) == 0
        assert u["status"] == "active"
        assert from_iso(u["paid_until"]) > utcnow() + timedelta(days=9)

        # Дошли до конца оплаченного периода — ручной режим/истёкший автосписатель закрывается по расписанию
        past = to_iso(utcnow() - timedelta(hours=1))
        await app.db._write("UPDATE users SET paid_until = ? WHERE tg_id = 70401", (past,))
        assert (await app.tasks.expire_subscriptions()) == 1
        assert (await app.db.get_user(70401))["status"] == "expired"
        assert {c for c, _ in app.bot.banned} == {app.settings.channel_id, app.settings.chat_id}
        await app.db.close()

    asyncio.run(scenario())


def test_failed_payment_final_keeps_until_and_applies_grace_not_self_cancel():
    async def scenario():
        app = await make_app(**_prod_overrides(grace_days=3))
        await app.db.upsert_user(70402)
        await app.db.activate(70402, utcnow() - timedelta(hours=2), prodamus_active=True)
        await app.db.bind_profile_id(70402, "prof-f2", str(TARIFF))

        await app.payments.handle(
            {
                "date": utcnow().isoformat(),
                "type": "action", "action_code": "deactivation",
                "subscription": {
                    "id": str(TARIFF), "profile_id": "prof-f2", "active": "0",
                    "error_code": "card_declined", "last_attempt": "yes",
                },
            }
        )
        u = await app.db.get_user(70402)
        assert int(u["prodamus_active"]) == 0 and int(u["auto_renew"]) == 0
        assert u["cancelled_at"] is None  # это НЕ отказ человека — у него есть отсрочка!
        # Сразу не исключаем — идёт grace_days после периода
        assert (await app.tasks.expire_subscriptions()) == 0
        assert u["status"] == "active"
        await app.db.close()

    asyncio.run(scenario())


# ================================================================ 5. Поздние вебхуки, порядок событий, возврат ссылок


def test_late_renewal_after_wrong_kick_reactivates_and_sends_working_links():
    async def scenario():
        app = await make_app(**_prod_overrides())
        await app.db.upsert_user(70501)
        await app.db.activate(70501, utcnow() - timedelta(days=2), prodamus_active=False)
        await app.db.bind_profile_id(70501, "prof-late", str(TARIFF))
        await app.db.set_status(70501, "expired")
        # Человека выкинули (статус kicked в Telegram)
        app.bot.member_status_by_chat[(app.settings.channel_id, 70501)] = "kicked"
        app.bot.member_status_by_chat[(app.settings.chat_id, 70501)] = "left"
        app.bot.clear()

        res = await app.payments.handle(
            {
                "date": utcnow().isoformat(),
                "order_id": "700001", "order_num": "",
                "sum": "790", "currency": "rub",
                "payment_init": "auto",
                "subscription": {
                    "type": "action", "action_code": "auto_payment", "id": str(TARIFF),
                    "profile_id": "prof-late", "payment_num": "5", "autopayment": "1",
                    "date_next_payment": (utcnow() + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),
                },
            }
        )
        assert res in {"paid", "renewed"}
        u = await app.db.get_user(70501)
        assert u["status"] == "active" and is_active(u) and int(u["prodamus_active"]) == 1
        # Снят бан и в ОДНОМ сообщении отправлены рабочие ссылки (не «ссылки ниже» без кнопок!)
        msgs = [m for m in app.bot.sent if m["chat_id"] == 70501]
        assert len(msgs) == 1
        urls = _urls_of(msgs[0])
        assert len(urls) == 2 and all("invite" in u for u in urls)
        await app.db.close()

    asyncio.run(scenario())


def test_out_of_order_old_renewal_never_shortens_longer_manual_period():
    async def scenario():
        app = await make_app(**_prod_overrides())
        await app.db.upsert_user(70502)
        long_manual_until = utcnow() + timedelta(days=50)
        await app.db.grant_manual_access(70502, long_manual_until)
        # Человек также подписался ранее (подписка в Prodamus активна)
        await app.db._write(
            "UPDATE users SET prodamus_profile_id = ?, prodamus_active = 1, next_payment_at = ? WHERE tg_id = ?",
            ("prof-ooo", to_iso(utcnow() + timedelta(days=35)), 70502),
        )
        before = (await app.db.get_user(70502))["paid_until"]

        # Прилетело запоздалое старое автосписание с датой следующего платежа через 20 дней (меньше текущей)
        old_next = utcnow() + timedelta(days=20)
        await app.payments.handle(
            {
                "date": utcnow().isoformat(),
                "order_id": "799999",
                "sum": "790", "currency": "rub", "payment_init": "auto",
                "subscription": {
                    "action_code": "auto_payment", "type": "action", "id": str(TARIFF),
                    "profile_id": "prof-ooo", "payment_num": "3", "autopayment": "1",
                    "date_next_payment": old_next.strftime("%Y-%m-%d %H:%M:%S"),
                },
            }
        )
        u = await app.db.get_user(70502)
        assert u["paid_until"] == before
        await app.db.close()

    asyncio.run(scenario())


def test_grant_gift_never_wipes_auto_renew_or_cancelled_at():
    async def scenario():
        app = await make_app(**_prod_overrides())
        router = admin_handlers.build_router(app)

        # 1. Активный подписчик Prodamus получает подарок +5 дней: auto_renew и prodamus_active НЕ ломаются
        await app.db.upsert_user(70601)
        old_until = utcnow() + timedelta(days=10)
        await app.db.activate(70601, old_until, prodamus_active=True)
        await _handler(router, "message", "cmd_grant")(
            FakeMessage("/grant 70601 5", user_id=111)
        )
        u = await app.db.get_user(70601)
        assert u["auto_renew"] == 1 and int(u["prodamus_active"]) == 1
        assert from_iso(u["paid_until"]) >= old_until + timedelta(days=4, hours=23)
        assert await app.tasks.send_renewal_reminders(force=True) == 0

        # 2. Отменивший человек получает подарок: auto_renew=0 и cancelled_at НЕ обнуляются
        await app.db.upsert_user(70602)
        await app.db.activate(70602, utcnow() + timedelta(days=5))
        await app.db.set_auto_renew(70602, False, cancelled=True)
        before = await app.db.get_user(70602)
        await _handler(router, "message", "cmd_grant")(
            FakeMessage("/grant 70602 10", user_id=111)
        )
        u2 = await app.db.get_user(70602)
        assert u2["auto_renew"] == 0 and u2["cancelled_at"] == before["cancelled_at"]
        assert (await app.tasks.send_renewal_reminders()) == 0
        await app.db.close()

    asyncio.run(scenario())


# ================================================================ 6. Кнопка «Я оплатил» — ОДНО сообщение со ссылками


def test_claim_found_sends_exactly_one_message_with_link_buttons():
    async def scenario():
        app = await make_app(**_prod_overrides())
        phone = "+353871493051"
        # Платёж на постоянную ссылку без order_num — попал в «непривязанные»
        assert await app.payments.handle(
            {
                "order_id": "51250997", "payment_status": "success", "sum": "790",
                "currency": "rub", "customer_phone": phone,
            }
        ) == "unknown-user"

        user_router = user_handlers.build_router(app)
        await app.db.upsert_user(70701, "anna", "Анна")
        await app.db.save_contacts(70701, phone, None)
        app.bot.clear()

        call = FakeCallback("paid:notify", FakeMessage(user_id=70701), user_id=70701)
        await _handler(user_router, "callback_query", "cb_paid_notify")(call)

        assert is_active(await app.db.get_user(70701))
        # Именно ОДНО сообщение со ссылками — никакой пары «Поздравляем!» + «ссылки ниже» без кнопок
        assert len(call.message.answers) == 1, call.message.answers
        one_msg = call.message.answers[0]
        assert "оплата нашлась" in one_msg["text"].lower()
        assert len(_urls_of(one_msg)) == 2

        # Повторное нажатие «Я оплатил» уже не присылает «ссылки ниже» без кнопок и не продлевает ещё раз
        before_until = (await app.db.get_user(70701))["paid_until"]
        app.bot.clear()
        call2 = FakeCallback("paid:notify", FakeMessage(user_id=70701), user_id=70701)
        await _handler(user_router, "callback_query", "cb_paid_notify")(call2)
        assert (await app.db.get_user(70701))["paid_until"] == before_until
        await app.db.close()

    asyncio.run(scenario())


# ================================================================ 7. Заявки на вступление, тестовые платежи Prodamus, промокоды, хранилище


def test_join_request_approved_only_for_active_paid_users():
    async def scenario():
        app = await make_app(**_prod_overrides())
        router = user_handlers.build_router(app)
        handler = next(h.callback for h in router.chat_join_request.handlers)
        cid = app.settings.channel_id

        # Не оплативший человек: игнорируем (никаких случайных approve в чужую подписку)
        await handler(SimpleNamespace(chat=SimpleNamespace(id=cid), from_user=SimpleNamespace(id=70801)))
        assert app.bot.join_approvals == [] and app.bot.join_declines == []

        # Активный разовый участник — одобряем
        await app.db.upsert_user(70802)
        await app.db.activate(70802, utcnow() + timedelta(days=5))
        await handler(SimpleNamespace(chat=SimpleNamespace(id=cid), from_user=SimpleNamespace(id=70802)))
        assert (cid, 70802) in app.bot.join_approvals

        # Подписчик с активным Prodamus, чей локальный paid_until просрочен — тоже одобряем
        await app.db.upsert_user(70803)
        await app.db.activate(70803, utcnow() - timedelta(days=1), prodamus_active=True)
        await handler(SimpleNamespace(chat=SimpleNamespace(id=cid), from_user=SimpleNamespace(id=70803)))
        assert (cid, 70803) in app.bot.join_approvals

        # Чужой чат — игнорируем
        await handler(SimpleNamespace(chat=SimpleNamespace(id=-100999999), from_user=SimpleNamespace(id=70802)))
        assert all(chat_id != -100999999 for chat_id, _ in app.bot.join_approvals)
        await app.db.close()

    asyncio.run(scenario())


def test_prodamus_is_test_and_demo_payments_never_grant_access():
    async def scenario():
        app = await make_app(**_prod_overrides())
        await app.db.upsert_user(70901)
        _, _, order_id, _ = await app.payments.create_payment_link(70901)
        res = await app.payments.handle(
            {
                "order_id": "800001", "order_num": order_id,
                "payment_status": "success", "sum": "790", "is_test": "1",
            }
        )
        assert res == "info"
        assert not is_active(await app.db.get_user(70901))
        assert (await app.db.get_order(order_id))["status"] == "pending"
        assert (await app.db.stats())["payments_total"] == 0
        await app.db.close()

    asyncio.run(scenario())


def test_promos_command_works_without_admin_button():
    async def scenario():
        app = await make_app(**_prod_overrides())
        router = admin_handlers.build_router(app)
        msg = FakeMessage("/promos", user_id=111)
        await _handler(router, "message", "cmd_promos")(msg, FakeState())
        assert "Промокодов" in msg.last_text or "Промокоды" in msg.last_text

        await app.db.create_promo("TAJNA", 20, 10, None)
        msg2 = FakeMessage("/promos", user_id=111)
        await _handler(router, "message", "cmd_promos")(msg2, FakeState())
        assert "TAJNA" in msg2.last_text
        await app.db.close()

    asyncio.run(scenario())


def test_unapplied_replay_and_recovery_after_db_restart(tmp_path):
    async def scenario():
        path = str(tmp_path / "prod-club.db")
        app = await make_app(db_path=path, **_prod_overrides())
        db_path = app.db.path

        # Платёж по подписке пришёл с profile_id, который ещё не привязан ни к кому -> в непривязанные
        assert await app.payments.handle(
            {
                "order_id": "900001", "order_num": "", "sum": "790",
                "subscription": {
                    "type": "action", "action_code": "auto_payment", "id": str(TARIFF),
                    "profile_id": "prof-reborn", "payment_num": "1", "active": "1",
                },
            }
        ) == "unknown-user"
        assert await app.db.list_unapplied_payments() != []

        # Закрыли БД и открыли заново — непривязанный платёж сохранился!
        await app.db.close()
        db2 = Database(db_path)
        await db2.connect()
        await db2.init()

        # Человек пришёл и записался в базу с этим Telegram (привязка profile_id через поддержку/заказ)
        await db2.upsert_user(71001, "reborn", "Возврат")
        await db2.bind_profile_id(71001, "prof-reborn", str(TARIFF))
        # И его ошибочно пометили expired по старой логике
        await db2.set_status(71001, "expired")

        from bot.services.access import AccessService
        from bot.services.payments import PaymentProcessor
        from bot.prodamus import ProdamusClient

        access2 = AccessService(app.bot, app.settings, db2)  # type: ignore[arg-type]
        payments2 = PaymentProcessor(app.settings, db2, access2, ProdamusClient(app.settings))
        res = await payments2.replay_unapplied_payments()
        assert res["applied"] == 1
        u = await db2.get_user(71001)
        assert u["status"] == "active" and is_active(u) and int(u["prodamus_active"]) == 1
        assert await db2.list_unapplied_payments() == []

        # Повторный запуск сверки ничего не дублирует!
        app.bot.clear()
        res2 = await payments2.replay_unapplied_payments()
        assert res2["applied"] == 0 and app.bot.texts_to(71001) == []
        await db2.close()

    asyncio.run(scenario())
