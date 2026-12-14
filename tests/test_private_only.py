"""Бот разговаривает только в личных сообщениях.

Реальный случай: в общем чате клуба появились приветствие с кнопками оплаты
и «Спасибо! Передали администратору» — потому что человек написал боту в группе.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bot.filters import PrivateChat

from .helpers import make_app
from .test_handlers import FakeCallback, FakeMessage


def _chat(chat_type: str) -> SimpleNamespace:
    return SimpleNamespace(id=-1001234567890 if chat_type != "private" else 555, type=chat_type)


def test_private_chat_filter_blocks_groups_and_channels() -> None:
    async def scenario() -> None:
        message = FakeMessage("/start", user_id=555)
        message.chat = _chat("private")
        assert await PrivateChat()(message) is True

        for chat_type in ("group", "supergroup", "channel"):
            message.chat = _chat(chat_type)
            assert await PrivateChat()(message) is False

        # нажатие кнопки в группе тоже блокируем
        group_message = FakeMessage("/start", user_id=555)
        group_message.chat = _chat("supergroup")
        call = FakeCallback("paid:notify", group_message, user_id=555)
        assert await PrivateChat()(call) is False

    asyncio.run(scenario())


def test_router_filter_really_stops_group_messages() -> None:
    """Проверяем не внутренности aiogram, а поведение: из группы сценарий не стартует."""

    async def scenario() -> None:
        from datetime import datetime

        from aiogram import Bot, Dispatcher, Router
        from aiogram.filters import CommandStart
        from aiogram.types import Chat, Message, Update, User

        bot = Bot(token="42:TEST")
        dispatcher = Dispatcher()
        router = Router()
        router.message.filter(PrivateChat())
        seen: list[str] = []

        @router.message(CommandStart())
        async def start(message: Message) -> None:
            seen.append(message.chat.type)

        dispatcher.include_router(router)

        def make_update(chat_type: str) -> Update:
            return Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(),
                    chat=Chat(id=-100 if chat_type != "private" else 5, type=chat_type),
                    from_user=User(id=5, is_bot=False, first_name="Тест"),
                    text="/start",
                ),
            )

        await dispatcher.feed_update(bot, make_update("supergroup"))
        assert seen == [], "в группе бот не должен запускать сценарий"

        await dispatcher.feed_update(bot, make_update("private"))
        assert seen == ["private"]

        await bot.session.close()

    asyncio.run(scenario())


def test_group_start_gets_short_hint_instead_of_paywall() -> None:
    async def scenario() -> None:
        import run

        app = await make_app()
        router = run._group_hint_router(app.settings)
        handler = next(
            item.callback
            for item in router.message.handlers
            if item.callback.__name__ == "group_start"
        )

        message = FakeMessage("/start", user_id=999)
        message.chat = _chat("supergroup")
        await handler(message)

        text = message.answers[-1]["text"]
        assert "личных сообщениях" in text
        # никаких кнопок оплаты в группе
        assert message.answers[-1]["keyboard"] is None
        assert "Остался всего один шаг" not in text
        await app.db.close()

    asyncio.run(scenario())


def test_cleanup_deletes_bot_message_in_group() -> None:
    """Старые сообщения бота в группе можно убрать командой /cleanup."""

    async def scenario() -> None:
        import run
        from types import SimpleNamespace

        app = await make_app()
        bot = app.bot
        router = run._group_hint_router(app.settings)
        handler = next(
            item.callback
            for item in router.message.handlers
            if item.callback.__name__ == "group_cleanup"
        )

        bot_message = SimpleNamespace(
            message_id=777,
            from_user=SimpleNamespace(id=bot.id, is_bot=True),
        )
        message = FakeMessage("/cleanup", user_id=555)
        message.chat = _chat("supergroup")
        message.chat.id = -1001234567890
        message.reply_to_message = bot_message
        message.bot = bot

        async def fake_delete(*args, **kwargs):
            return True

        message.delete = fake_delete
        message.reply = fake_delete
        message.replies = []

        # бот удаляет своё сообщение в группе
        deleted: list[tuple[int, int]] = []
        bot.delete_message = lambda chat_id, message_id: _record(deleted, chat_id, message_id)

        await handler(message)
        assert deleted == [(-1001234567890, 777)]
        await app.db.close()

    asyncio.run(scenario())


async def _record(target: list, chat_id: int, message_id: int) -> bool:
    target.append((chat_id, message_id))
    return True
