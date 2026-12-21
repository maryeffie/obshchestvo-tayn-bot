"""Интеграционный тест HTTP-приёмника вебхуков: подпись, 403/500, выдача доступа."""

from __future__ import annotations

import asyncio

from aiohttp import ClientSession, FormData, web

from bot.prodamus import sign_payload
from bot.webhook import create_webhook_app

from .helpers import make_app


def test_webhook_endpoint() -> None:
    async def scenario() -> None:
        app = await make_app()
        await app.db.upsert_user(777, "webhook_user", "Тест")
        _url, _amount, order_id, _d = await app.payments.create_payment_link(777)

        aiohttp_app = create_webhook_app(app)
        runner = web.AppRunner(aiohttp_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        base = f"http://127.0.0.1:{port}"

        payload = {
            "order_id": "51250990",
            "order_num": order_id,
            "payment_status": "success",
            "sum": "790",
            "customer_extra": "tg:777",
            "subscription": "4242",
        }
        signature = sign_payload(payload, app.settings.prodamus_secret)

        async with ClientSession() as session:
            async with session.get(f"{base}/health") as response:
                assert response.status == 200

            # неверная подпись -> 403 (по документации Prodamus — код отличный от 200),
            # доступ НЕ выдаём, предупреждаем админа, WEBHOOK_TOKEN это не обходит
            async with session.post(
                base + app.settings.webhook_path + "?token=whatever",
                data={**payload, "order_num": "tg999-unknown"},
                headers={"Sign": "deadbeef"},
            ) as response:
                assert response.status == 403

            user = await app.db.get_user(777)
            assert user["status"] == "new"
            assert any("подпись не сошлась" in text.lower() for text in app.bot.texts_to(111))
            app.bot.clear()

            # верная подпись -> 200 success, доступ выдан ДО ответа 200
            async with session.post(
                base + app.settings.webhook_path,
                data=payload,
                headers={"Sign": signature},
            ) as response:
                assert response.status == 200
                assert (await response.text()).strip() == "success"

            user = await app.db.get_user(777)
            assert user["status"] == "active"

            # повтор той же доставки — дубликат, доступ не продлевается второй раз
            until = user["paid_until"]
            async with session.post(
                base + app.settings.webhook_path,
                data=payload,
                headers={"Sign": signature},
            ) as response:
                assert response.status == 200
            assert (await app.db.get_user(777))["paid_until"] == until

            async with session.get(base + app.settings.webhook_path) as response:
                assert response.status == 200
                assert "alive" in await response.text()

        await runner.cleanup()
        await app.db.close()

    asyncio.run(scenario())


def test_webhook_returns_500_on_transient_db_failure_and_403_never_grants() -> None:
    async def scenario() -> None:
        app = await make_app(webhook_token="secret-token-in-url")
        runner = web.AppRunner(create_webhook_app(app), access_log=None)
        try:
            _, _, order_id, _ = await app.payments.create_payment_link(778)
            payload = {
                "order_id": "51250991",
                "order_num": order_id,
                "payment_status": "success",
                "sum": "790",
                "customer_extra": f"order:{order_id}",
            }
            sig = sign_payload(payload, app.settings.prodamus_secret)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}{app.settings.webhook_path}"

            async with ClientSession() as session:
                # верная подпись, но НЕ тот URL-токен -> 403
                async with session.post(url, data=payload, headers={"Sign": sig}) as resp:
                    assert resp.status == 403
                # верный URL-токен, но НЕверная подпись -> всё равно 403 и доступ не выдан
                async with session.post(
                    url + "?token=secret-token-in-url",
                    data=payload,
                    headers={"Sign": "bad"},
                ) as resp:
                    assert resp.status == 403
                assert (await app.db.get_user(778)) is None or (await app.db.get_user(778))["paid_until"] is None

                # сбой БД -> 500, чтобы Prodamus повторил доставку
                async def boom(**kwargs):
                    raise RuntimeError("database is locked")

                original = app.db.apply_paid_payment
                app.db.apply_paid_payment = boom  # type: ignore[method-assign]
                try:
                    async with session.post(
                        url + "?token=secret-token-in-url", data=payload, headers={"Sign": sig}
                    ) as resp:
                        assert resp.status == 500
                finally:
                    app.db.apply_paid_payment = original  # type: ignore[method-assign]

                # после восстановления БД повторная доставка проходит
                async with session.post(
                    url + "?token=secret-token-in-url", data=payload, headers={"Sign": sig}
                ) as resp:
                    assert resp.status == 200
            assert (await app.db.get_user(778))["status"] == "active"
        finally:
            await runner.cleanup()
            await app.db.close()

    asyncio.run(scenario())


def test_multipart_recurring_auto_payment_official_format() -> None:
    """Штатный вебхук Prodamus при автосписании: multipart, без payment_status."""
    async def scenario() -> None:
        app = await make_app(prodamus_subscription_id=3135187)
        runner = web.AppRunner(create_webhook_app(app), access_log=None)
        try:
            await app.db.upsert_user(7771)
            _, _, local_order, _ = await app.payments.create_payment_link(7771)
            # Первая оплата подписки: связывает profile_id подписчика с участником
            first = {
                "date": "2026-11-18T12:30:37+03:00",
                "order_id": "310001",
                "order_num": local_order,
                "sum": "790.00",
                "currency": "rub",
                "customer_phone": "+79990001111",
                "customer_email": "sub@example.com",
                "customer_extra": f"order:{local_order}",
                "payment_status": "success",
                "subscription": {
                    "type": "action",
                    "action_code": "auto_payment",
                    "id": "3135187",
                    "profile_id": "880055",
                    "payment_num": "1",
                    "autopayment": "0",
                    "active": "1",
                    "date_next_payment": "2026-12-18 12:30:00",
                },
            }
            # Симулируем официальный плоский multipart (subscription[...] ключи)
            flat_first = {
                k: v for k, v in first.items() if k != "subscription"
            }
            for key, value in first["subscription"].items():
                flat_first[f"subscription[{key}]"] = value

            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}{app.settings.webhook_path}"
            secret = app.settings.prodamus_secret

            async with ClientSession() as session:
                def form_data(d):
                    fd = FormData(default_to_multipart=True)
                    for k, v in d.items():
                        fd.add_field(k, v)
                    return fd

                # 1. первая оплата (вложенный JSON subscription подписан как у Prodamus)
                async with session.post(
                    url, data=form_data(flat_first), headers={"Sign": sign_payload(first, secret)}
                ) as resp:
                    assert resp.status == 200
                u = await app.db.get_user(7771)
                assert u["status"] == "active" and u["prodamus_profile_id"] == "880055"
                assert u["prodamus_active"] == 1

                until_before = u["paid_until"]
                # 2. официальный auto_payment: order_num='', customer_extra='', нет payment_status!
                renew = {
                    "date": "2026-12-18T12:31:02+03:00",
                    "order_id": "310999",
                    "order_num": "",
                    "sum": "790.00",
                    "currency": "rub",
                    "customer_phone": "+79990001111",
                    "customer_email": "sub@example.com",
                    "customer_extra": "",
                    "subscription": {
                        "type": "action",
                        "action_code": "auto_payment",
                        "payment_date": "2026-12-18 12:30",
                        "id": "3135187",
                        "profile_id": "880055",
                        "active": "1",
                        "active_manager": "1",
                        "active_user": "1",
                        "cost": "790.00",
                        "date_last_payment": "2026-12-18 12:30:08",
                        "date_next_payment": "2027-01-17 12:30:00",
                        "payment_num": "2",
                        "autopayment": "1",
                    },
                }
                flat_renew = {k: v for k, v in renew.items() if k != "subscription"}
                for key, value in renew["subscription"].items():
                    flat_renew[f"subscription[{key}]"] = value

                async with session.post(
                    url, data=form_data(flat_renew), headers={"Sign": sign_payload(renew, secret)}
                ) as resp:
                    assert resp.status == 200
                u2 = await app.db.get_user(7771)
                assert u2["status"] == "active"
                assert u2["paid_until"] != until_before
                assert u2["paid_until"] == "2027-01-17T09:30:00+00:00"  # 12:30 МСК -> UTC

                # повторная доставка того же списания на второй URL -> duplicate, не продлевает!
                async with session.post(
                    url, data=form_data(flat_renew), headers={"Sign": sign_payload(renew, secret)}
                ) as resp:
                    assert resp.status == 200
                assert (await app.db.get_user(7771))["paid_until"] == u2["paid_until"]
                # напоминаний с покупкой новой подписки нет, исключения нет
                app.bot.clear()
                await app.tasks.tick()
                assert app.bot.texts_to(7771) == []
        finally:
            await runner.cleanup()
            await app.db.close()

    asyncio.run(scenario())
