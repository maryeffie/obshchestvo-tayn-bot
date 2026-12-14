"""Фильтры aiogram."""

from __future__ import annotations

from aiogram.filters import BaseFilter
from aiogram.types import TelegramObject

from .config import Settings


class IsAdmin(BaseFilter):
    """Пропускает только ID из ADMIN_IDS."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def __call__(self, event: TelegramObject, **kwargs) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user and self.settings.is_admin(user.id))


class PrivateChat(BaseFilter):
    """Пропускает только личные сообщения с ботом.

    Иначе бот отвечает в том чате, откуда пришла команда, и его приветствия
    с кнопками оплаты появляются в общем чате клуба.
    """

    async def __call__(self, event: TelegramObject, **kwargs) -> bool:
        chat = getattr(event, "chat", None)
        if chat is None:
            message = getattr(event, "message", None)
            chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", None)
        return chat_type in (None, "private")


__all__ = ["IsAdmin", "PrivateChat"]
