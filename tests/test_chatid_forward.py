"""Админские подсказки ID канала/группы (/chatid и пересланный пост в личку)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bot.handlers import admin as admin_handlers

from .helpers import make_app
from .test_handlers import FakeMessage, _handler


def test_admin_forwarded_channel_post_shows_channel_id_for_env() -> None:
    async def scenario() -> None:
        app = await make_app(admin_ids=(900001,))
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]
        cb = _handler(router, "message", "on_forwarded_origin")

        msg = FakeMessage("", user_id=900001)
        msg.chat.id = 900001
        msg.chat.type = "private"
        msg.forward_origin = SimpleNamespace(
            type="channel", chat=SimpleNamespace(id=-1002471841234, type="channel")
        )
        await cb(msg)
        assert "-1002471841234" in msg.last_text
        assert "CHANNEL_ID" in msg.last_text
        await app.db.close()

    asyncio.run(scenario())


def test_admin_forwarded_group_message_shows_chat_id_and_chatid_hint() -> None:
    async def scenario() -> None:
        app = await make_app(admin_ids=(900002,))
        router = admin_handlers.build_router(app)  # type: ignore[arg-type]
        cb = _handler(router, "message", "on_forwarded_origin")

        msg = FakeMessage("", user_id=900002)
        msg.chat.id = 900002
        msg.chat.type = "private"
        msg.forward_origin = SimpleNamespace(
            type="chat", sender_chat=SimpleNamespace(id=-1009988776655, type="supergroup")
        )
        await cb(msg)
        assert "-1009988776655" in msg.last_text
        assert "CHAT_ID" in msg.last_text

        cmd_cb = _handler(router, "message", "cmd_chatid")
        cmd_msg = FakeMessage("/chatid", user_id=900002)
        cmd_msg.chat.id = 900002
        cmd_msg.chat.type = "private"
        await cmd_cb(cmd_msg)
        assert "CHANNEL_ID" in cmd_msg.last_text and "Перешлите" in cmd_msg.last_text
        await app.db.close()

    asyncio.run(scenario())
