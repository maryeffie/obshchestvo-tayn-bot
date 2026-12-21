"""Конфигурация бота «Общество тайн».

Все настройки читаются из переменных окружения (файл .env).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class ConfigError(RuntimeError):
    """Не хватает переменной окружения или значение некорректно."""


def _raw(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.getenv(name, default)
    if value is not None:
        value = value.strip()
    if not value:
        if required:
            raise ConfigError(
                f"Не задана обязательная переменная окружения {name}. "
                f"Проверьте переменные окружения (шаблон — .env.example)."
            )
        return None
    return value


# куда возвращать человека после оплаты — в чат с ботом
BOT_LINK = "https://t.me/society_secrets_bot"


def _switchable(name: str, default: str | None) -> str | None:
    """Ссылка из переменной окружения; значение off/none/0 полностью выключает."""
    value = _raw(name, default)
    if value is None:
        return None
    if value.strip().lower() in {"off", "none", "0", "no", "нет"}:
        return None
    return value


def _int(name: str, default: int | None = None, required: bool = False) -> int | None:
    raw = _raw(name, None, required)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}: ожидалось целое число, получено {raw!r}") from exc


def _bool(name: str, default: bool = False) -> bool:
    raw = _raw(name, None)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "y", "on", "да"}


def _admin_ids() -> tuple[int, ...]:
    raw = _raw("ADMIN_IDS", required=True)
    ids: list[int] = []
    for chunk in raw.replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            value = int(chunk)
        except ValueError as exc:
            raise ConfigError(f"ADMIN_IDS: {chunk!r} не является числовым Telegram ID") from exc
        if value > 0:
            ids.append(value)
    if not ids:
        raise ConfigError("ADMIN_IDS: укажите хотя бы один положительный Telegram ID администратора")
    return tuple(ids)


def _chat_ref(name: str, required: bool = True) -> int | str | None:
    """Возвращает числовой ID (int) либо @username (str)."""
    raw = _raw(name, required=required)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        if not raw.startswith("@"):
            raise ConfigError(f"{name}: укажите числовой ID вида -1001234567890 или @username")
        return raw


@dataclass(frozen=True)
class Settings:
    # Telegram
    bot_token: str
    admin_ids: tuple[int, ...]
    channel_id: int | str
    chat_id: int | str

    # Подписка
    price: int
    currency: str
    product_name: str
    subscription_days: int
    grace_days: int
    reminder_days_before: int
    invite_link_ttl_hours: int
    invite_link_uses: int

    # Prodamus
    prodamus_form_url: str
    prodamus_secret: str
    prodamus_subscription_id: int | None
    prodamus_sys: str | None
    prodamus_sign_links: bool
    prodamus_send_tg_user_id: bool
    prodamus_url_success: str | None
    prodamus_url_return: str | None
    # бессрочная ссылка с авто-конвертацией валюты (для покупателей из-за рубежа)
    prodamus_foreign_url: str | None

    # Вебхук
    webhook_host: str
    webhook_port: int
    webhook_path: str
    public_base_url: str | None
    webhook_token: str | None

    # тестовая оплата за 1 ₽ (команда /pay1) — по умолчанию выключена
    pay1_enabled: bool
    pay1_limit: int

    # Прочее
    db_path: str
    timezone: ZoneInfo
    support_contact: str | None
    log_level: str
    support_url: str = "https://t.me/m/gavHrzZfNjFk"
    # администраторы, добавленные прямо в боте (кнопка «👥 Администраторы»)
    extra_admin_ids: set[int] = field(default_factory=set)
    # опциональная динамическая валютная ссылка (выключена по умолчанию)
    prodamus_foreign_dynamic: bool = False
    # отдельный ключ для вебхуков, если выдан sys сервисному ключу (иначе prodamus_secret)
    prodamus_webhook_secret: str | None = None

    @property
    def webhook_url(self) -> str:
        base = self.public_base_url or f"http://{self.webhook_host}:{self.webhook_port}"
        return base.rstrip("/") + self.webhook_path

    @property
    def is_recurrent(self) -> bool:
        return self.prodamus_subscription_id is not None

    @property
    def all_admin_ids(self) -> tuple[int, ...]:
        """Главные админы из ADMIN_IDS + добавленные в боте (только положительные ID)."""
        return tuple(
            uid
            for uid in dict.fromkeys((*self.admin_ids, *sorted(self.extra_admin_ids)))
            if int(uid) > 0
        )

    def is_admin(self, user_id: int | None) -> bool:
        if user_id is None or user_id <= 0:
            return False
        return user_id in self.admin_ids or user_id in self.extra_admin_ids


def load_settings() -> Settings:
    form_url = _raw("PRODAMUS_FORM_URL", "https://demo.payform.ru/", required=True)
    if not form_url.startswith("http"):
        raise ConfigError("PRODAMUS_FORM_URL должен начинаться с http:// или https://")
    if not form_url.endswith("/"):
        form_url += "/"

    # Порт: Bothost выставляет PORT из настройки «Порт» в панели (по умолчанию 3000).
    # WEBHOOK_PORT — локальный запасной вариант; самый низкий приоритет у устаревшего порта.
    port_raw = _raw("PORT")
    webhook_port = int(port_raw) if port_raw and port_raw.lstrip("-").isdigit() else _int("WEBHOOK_PORT", 3000)

    # На Bothost постоянный том смонтирован в /app/data (переменная DATA_DIR).
    default_db = str(Path(os.environ.get("DATA_DIR", "data")) / "club.db")
    db_path = _raw("DB_PATH", default_db) or default_db

    tz_name = _raw("TZ", "Europe/Moscow") or "Europe/Moscow"
    try:
        tz = ZoneInfo(tz_name)
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(f"TZ: неизвестный часовой пояс {tz_name!r}") from exc

    return Settings(
        bot_token=_raw("BOT_TOKEN", required=True),
        admin_ids=_admin_ids(),
        channel_id=_chat_ref("CHANNEL_ID"),
        chat_id=_chat_ref("CHAT_ID"),
        price=_int("PRICE", 790) or 790,
        currency=(_raw("CURRENCY", "rub") or "rub").lower(),
        product_name=_raw("PRODUCT_NAME", "Подписка «Общество тайн» (1 месяц)") or "Подписка «Общество тайн» (1 месяц)",
        subscription_days=_int("SUBSCRIPTION_DAYS", 30) or 30,
        grace_days=_int("GRACE_DAYS", 3) if _int("GRACE_DAYS", 3) is not None else 3,
        reminder_days_before=_int("REMINDER_DAYS_BEFORE", 3) if _int("REMINDER_DAYS_BEFORE", 3) is not None else 3,
        invite_link_ttl_hours=_int("INVITE_LINK_TTL_HOURS", 24) or 24,
        invite_link_uses=_int("INVITE_LINK_USES", 3) if _int("INVITE_LINK_USES", 3) is not None else 3,
        prodamus_form_url=form_url,
        prodamus_secret=_raw("PRODAMUS_SECRET", required=True),
        prodamus_subscription_id=_int("PRODAMUS_SUBSCRIPTION_ID"),
        prodamus_sys=_raw("PRODAMUS_SYS"),
        prodamus_sign_links=_bool("PRODAMUS_SIGN_LINKS", True),
        prodamus_send_tg_user_id=_bool("PRODAMUS_SEND_TG_USER_ID", True),
        prodamus_url_success=_raw("PRODAMUS_URL_SUCCESS", BOT_LINK),
        prodamus_url_return=_raw("PRODAMUS_URL_RETURN", BOT_LINK),
        prodamus_foreign_url=_switchable(
            "PRODAMUS_FOREIGN_URL", "https://payform.ru/g7d0lTx/"
        ),
        webhook_host=_raw("WEBHOOK_HOST", "0.0.0.0") or "0.0.0.0",
        webhook_port=webhook_port,
        webhook_path=_normalize_path(_raw("WEBHOOK_PATH", "/prodamus/webhook")),
        public_base_url=_raw("PUBLIC_BASE_URL"),
        webhook_token=_raw("WEBHOOK_TOKEN"),
        pay1_enabled=_bool("PAY1_ENABLED", False),
        pay1_limit=_int("PAY1_LIMIT", 3) or 3,
        db_path=db_path,
        timezone=tz,
        support_contact=_raw("SUPPORT_CONTACT"),
        support_url=_raw("SUPPORT_URL", "https://t.me/m/gavHrzZfNjFk") or "https://t.me/m/gavHrzZfNjFk",
        log_level=(_raw("LOG_LEVEL", "INFO") or "INFO").upper(),
        prodamus_foreign_dynamic=_bool("PRODAMUS_FOREIGN_DYNAMIC", False),
        prodamus_webhook_secret=_raw("PRODAMUS_WEBHOOK_SECRET"),
    )


def _normalize_path(path: str | None) -> str:
    path = (path or "/prodamus/webhook").strip()
    if not path.startswith("/"):
        path = "/" + path
    return path
