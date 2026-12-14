"""Записи с ID чата вместо человека и проверка версии сборки.

Если в базе появляется «участник» с отрицательным tg_id (это ID чата или канала),
бот отправлял ему личные сообщения — и они появлялись в общем чате клуба.
"""

from __future__ import annotations

import asyncio

from bot.handlers import admin as admin_handlers

from .helpers import make_app
from .test_handlers import FakeCallback, FakeMessage, _handler

CHAT_ID = -1004458135206
OWNER_ID = 111


def test_send_to_chat_id_is_blocked() -> None:
    async def scenario() -> None:
        app = await make_app()

        ok, error = await app.access.send_links_again(CHAT_ID)

        assert ok is False
        assert "чат" in (error or "")
        assert app.bot.sent == []  # в чат ничего не ушло
        await app.db.close()

    asyncio.run(scenario())


def test_audit_finds_and_deletes_chat_records() -> None:
    async def scenario() -> None:
        app = await make_app()
        await app.db.upsert_user(CHAT_ID, None, "Общество тайн Chat")
        await app.db.upsert_user(555, "real_user", "Настоящая")
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        # 1. ревизия находит мусор
        audit = FakeMessage("/audit", user_id=OWNER_ID)
        await _handler(router, "message", "cmd_audit")(audit)
        text = audit.answers[-1]["text"]
        assert str(CHAT_ID) in text
        assert "555" not in text  # нормального участника не показываем

        # 2. удаляем кнопкой
        call = FakeCallback(f"adm:drop:{CHAT_ID}", FakeMessage(user_id=OWNER_ID), user_id=OWNER_ID)
        await _handler(router, "callback_query", "cb_drop_chat_record")(call)
        assert await app.db.get_user(CHAT_ID) is None
        assert await app.db.get_user(555) is not None  # реальный участник цел

        # 3. повторная проверка — чисто
        again = FakeMessage("/audit", user_id=OWNER_ID)
        await _handler(router, "message", "cmd_audit")(again)
        assert "Лишних записей нет" in again.answers[-1]["text"]

        await app.db.close()

    asyncio.run(scenario())


def test_real_user_cannot_be_deleted_by_drop_button() -> None:
    async def scenario() -> None:
        app = await make_app()
        await app.db.upsert_user(555, "real_user", "Настоящая")
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        call = FakeCallback("adm:drop:555", FakeMessage(user_id=OWNER_ID), user_id=OWNER_ID)
        await _handler(router, "callback_query", "cb_drop_chat_record")(call)

        assert "не трогаю" in call.answered[-1]
        assert await app.db.get_user(555) is not None
        await app.db.close()

    asyncio.run(scenario())


def test_version_command_shows_build() -> None:
    async def scenario() -> None:
        from bot import __version__

        app = await make_app()
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]

        message = FakeMessage("/version", user_id=OWNER_ID)
        await _handler(router, "message", "cmd_version")(message)

        assert __version__ in message.answers[-1]["text"]
        assert "Пересобрать" in message.answers[-1]["text"]
        await app.db.close()

    asyncio.run(scenario())
