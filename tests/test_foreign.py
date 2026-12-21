"""Оплата из-за рубежа: бессрочная ссылка с конвертацией валюты."""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlparse

from bot.handlers import user as user_handlers
from bot.utils import from_iso, is_active, utcnow

from .helpers import buttons_of, make_app
from .test_handlers import FakeCallback, FakeMessage, FakeState, _handler


def _params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def test_currency_screen_asks_to_write_for_personal_link() -> None:
    """По валюте не даём общую ссылку — присылаем персональную в Telegram."""

    async def scenario() -> None:
        app = await make_app()
        await app.db.upsert_user(801, "anna", "Анна")
        router = user_handlers.build_router(app)  # type: ignore[arg-type]

        # 1. на странице оплаты — кнопка «в другой валюте»
        message = FakeMessage("/start", user_id=801)
        await _handler(router, "message", "cmd_start")(message, FakeState())
        await _handler(router, "callback_query", "cb_join")(
            FakeCallback("join", message, user_id=801), FakeState()
        )
        paywall = message.answers[-1]
        assert "Оплатить в рублях 790 ₽" in buttons_of(paywall["keyboard"])
        assert "Оплатить в другой валюте" in buttons_of(paywall["keyboard"])

        # 2. экран валюты: договорной текст и кнопка «Получить ссылку на оплату»
        call = FakeCallback("cur:menu", FakeMessage(user_id=801), user_id=801)
        await _handler(router, "callback_query", "cb_currency_menu")(call)
        sent = call.message.answers[-1]
        assert sent["text"].startswith("<b>Тайны не знают границ!</b>")
        assert "совсем не проблема" in sent["text"]
        assert "напишите нам в Telegram" in sent["text"]
        assert "До встречи по ту сторону тайн!" in sent["text"]

        keyboard = sent["keyboard"]
        assert "Получить ссылку на оплату" in buttons_of(keyboard)
        link_button = keyboard.inline_keyboard[0][0]
        assert link_button.url == "https://t.me/m/gavHrzZfNjFk"
        # общей бессрочной ссылки Prodamus здесь больше нет
        assert not any(
            "payform.ru" in (getattr(b, "url", "") or "")
            for row in keyboard.inline_keyboard
            for b in row
        )
        # после персональной ссылки человек может нажать «Я оплатил»
        assert "Я оплатил — проверить" in buttons_of(keyboard)
        assert "Назад" in buttons_of(keyboard)

        await app.db.close()

    asyncio.run(scenario())


def test_foreign_payment_grants_month_without_autorenew() -> None:
    async def scenario() -> None:
        app = await make_app()
        await app.db.upsert_user(802, "john", "John")
        url, amount, order_id, currency = await app.payments.create_foreign_link(802)
        assert currency == "rub" and amount == 790
        assert "payform.ru/g7d0lTx" in url

        # Prodamus присылает платёж в валюте плательщика — 9 евро
        result = await app.payments.handle(
            {
                "order_id": "pd-foreign-900",
                "order_num": order_id,
                "payment_status": "success",
                "sum": "9",
                "currency": "eur",
            }
        )
        assert result == "paid"

        user = await app.db.get_user(802)
        assert is_active(user)
        assert int(user["auto_renew"]) == 0          # автопродления нет
        assert user["last_currency"] == "eur"
        until = from_iso(user["paid_until"])
        assert 29 <= (until - utcnow()).days <= 30
        assert len(app.bot.invites) == 2

        # админу показали валюту, в статистике остались рубли
        assert "9 €" in app.bot.last_to(111)["text"]
        stats = await app.db.stats()
        assert stats["revenue_total"] == 790

        # продление — снова та же бессрочная ссылка в валюте
        renew_url, renew_amount, _order, renew_currency = await app.payments.create_link_auto(802)
        assert "payform.ru/g7d0lTx" in renew_url
        assert renew_amount == 790 and renew_currency == "rub"

        await app.db.close()

    asyncio.run(scenario())
