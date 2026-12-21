"""Клавиатуры и кнопки."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


def _kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


# ------------------------------------------------------------------ пользователь

def welcome_kb() -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text="✨ Вступить в Общество тайн", callback_data="join")]
    )


# ----------------------------------------------------------- страница оплаты

def paywall_kb(
    pay_url: str, price_label: str, *, with_foreign: bool = False
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"💳 Оплатить в рублях {price_label}", url=pay_url)]
    ]
    if with_foreign:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🌍 Оплатить в другой валюте", callback_data="cur:menu"
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="✅ Я оплатил — проверить", callback_data="paid:notify")]
    )
    return _kb(*rows)




def pay_url_kb(pay_url: str, label: str = "Перейти к оплате") -> InlineKeyboardMarkup:
    """Одна кнопка-ссылка (например, для тестового платежа)."""
    return _kb([InlineKeyboardButton(text=f"💳 {label}", url=pay_url)])


def foreign_request_kb(support_url: str) -> InlineKeyboardMarkup:
    """Оплата в валюте: персональную ссылку присылаем в Telegram вручную."""
    return _kb(
        [InlineKeyboardButton(text="Получить ссылку на оплату", url=support_url)],
        [InlineKeyboardButton(text="✅ Я оплатил — проверить", callback_data="paid:notify")],
        [
            InlineKeyboardButton(text="↩️ Назад", callback_data="join"),
            InlineKeyboardButton(text="📅 Моя подписка", callback_data="status"),
        ],
    )


def quick_grant_kb(tg_id: int | None) -> InlineKeyboardMarkup:
    """Кнопки админу в уведомлении о платеже без участника (tg_id может быть None)."""
    if tg_id is None or int(tg_id) <= 0:
        return _kb([InlineKeyboardButton(text="👤 Найти участника", callback_data="adm:find")])
    tg_id = int(tg_id)
    return _kb(
        [InlineKeyboardButton(text="🎁 Выдать доступ на 30 дней", callback_data=f"adm:quickgrant:{tg_id}")],
        [InlineKeyboardButton(text="👤 Карточка участника", callback_data=f"adm:card:{tg_id}")],
    )


def paywall_kb_with_promo_reset(pay_url: str, price_label: str) -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text=f"💳 Оплатить в рублях {price_label}", url=pay_url)],
        [InlineKeyboardButton(text="🌍 Оплатить в другой валюте", callback_data="cur:menu")],
        [InlineKeyboardButton(text="↩️ Убрать промокод", callback_data="promo:reset")],
    )


def access_kb(
    channel_url: str, chat_url: str, show_cancel: bool = False
) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="📖 Перейти в закрытый канал", url=channel_url)],
        [InlineKeyboardButton(text="💬 Перейти в чат обсуждений", url=chat_url)],
    ]
    if show_cancel:
        rows.append(
            [InlineKeyboardButton(text="Отменить подписку", callback_data="sub:cancel")]
        )
    return _kb(*rows)


def member_kb(show_cancel: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🔗 Получить новые ссылки", callback_data="links:resend")],
        [InlineKeyboardButton(text="📅 Моя подписка", callback_data="status")],
    ]
    if show_cancel:
        rows.append(
            [InlineKeyboardButton(text="Отменить подписку", callback_data="sub:cancel")]
        )
    return _kb(*rows)


def cancel_confirm_kb() -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text="✅ Да, отменить подписку", callback_data="sub:cancel_yes")],
        [InlineKeyboardButton(text="↩️ Оставить как есть", callback_data="sub:cancel_no")],
        [InlineKeyboardButton(text="📅 Моя подписка", callback_data="status")],
    )


def retry_kb() -> InlineKeyboardMarkup:
    return _kb([InlineKeyboardButton(text="🔄 Повторить оплату", callback_data="join")])


def renew_url_kb(pay_url: str, price_label: str) -> InlineKeyboardMarkup:
    """Продление с выбором способа: рубли — сразу оплата, валюта — «напишите нам»."""
    return _kb(
        [InlineKeyboardButton(text=f"💳 Продлить в рублях {price_label}", url=pay_url)],
        [
            InlineKeyboardButton(
                text="🌍 Оплатить в другой валюте", callback_data="cur:menu"
            )
        ],
        [InlineKeyboardButton(text="📅 Моя подписка", callback_data="status")],
    )


def renew_kb(price_label: str) -> InlineKeyboardMarkup:
    """Кнопка продления в напоминаниях (бесплатный режим — продление вручную)."""
    return _kb(
        [InlineKeyboardButton(text="💳 Продлить подписку", callback_data="join")]
    )


def return_kb() -> InlineKeyboardMarkup:
    return _kb([InlineKeyboardButton(text="🔑 Вернуться в клуб", callback_data="join")])


def promo_cancel_kb() -> InlineKeyboardMarkup:
    return _kb([InlineKeyboardButton(text="Отмена", callback_data="promo:cancel")])


# ------------------------------------------------------------------- админ-панель

def admin_kb() -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats")],
        [
            InlineKeyboardButton(text="🎁 Выдать доступ", callback_data="adm:grant"),
            InlineKeyboardButton(text="🚫 Забрать доступ", callback_data="adm:revoke"),
        ],
        [InlineKeyboardButton(text="📅 Установить дату доступа", callback_data="adm:date")],
        [InlineKeyboardButton(text="👤 Найти участника", callback_data="adm:find")],
        [InlineKeyboardButton(text="👥 Администраторы", callback_data="adm:admins")],
        [
            InlineKeyboardButton(
                text="🔁 Отменить автосписание", callback_data="adm:cancel_sub"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔔 Разослать напоминания заново", callback_data="adm:remindall"
            )
        ],
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:panel")],
    )


def promos_kb(promos: list[dict]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Создать промокод", callback_data="adm:promo_new")
    for promo in promos:
        if promo["active"]:
            builder.button(
                text=f"⛔ Отключить {promo['code']}",
                callback_data=f"adm:promo_off:{promo['code']}",
            )
    builder.button(text="⬅️ Назад", callback_data="adm:panel")
    builder.adjust(1)
    return builder.as_markup()


def admins_kb(admins: list[dict], owner_ids: tuple[int, ...]) -> InlineKeyboardMarkup:
    """Список администраторов: главных из ADMIN_IDS убрать нельзя."""
    builder = InlineKeyboardBuilder()
    for admin in admins:
        tg_id = int(admin["tg_id"])
        title = admin.get("title") or str(tg_id)
        if tg_id in owner_ids:
            continue
        builder.button(
            text=f"❌ Убрать {title}", callback_data=f"adm:admin_del:{tg_id}"
        )
    builder.button(text="➕ Добавить администратора", callback_data="adm:admin_add")
    builder.button(text="⬅️ Назад", callback_data="adm:panel")
    builder.adjust(1)
    return builder.as_markup()


def user_card_kb(tg_id: int) -> InlineKeyboardMarkup:
    """Кнопки под карточкой участника: проверить вход и выдать доступ."""
    return _kb(
        [
            InlineKeyboardButton(
                text="🔎 Проверить вход в канал", callback_data=f"adm:check:{tg_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="🎁 Выдать доступ на 30 дней", callback_data=f"adm:quickgrant:{tg_id}"
            )
        ],
        [InlineKeyboardButton(text="📅 Установить дату доступа", callback_data=f"adm:date:{tg_id}")],
        [
            InlineKeyboardButton(
                text="🚫 Забрать доступ", callback_data=f"adm:revoke_ask:{tg_id}"
            )
        ],
        [InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="adm:panel")],
    )


def remind_all_kb(count: int) -> InlineKeyboardMarkup:
    """Подтверждение массовой рассылки напоминаний."""
    return _kb(
        [
            InlineKeyboardButton(
                text=f"✅ Да, разослать заново ({count})", callback_data="adm:remindall:yes"
            )
        ],
        [InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="adm:panel")],
    )


def back_to_panel_kb() -> InlineKeyboardMarkup:
    return _kb([InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="adm:panel")])


def audit_kb(rows: list[dict]) -> InlineKeyboardMarkup:
    """Кнопки удаления «мусорных» записей с ID чата вместо человека."""
    builder = InlineKeyboardBuilder()
    for row in rows:
        builder.button(
            text=f"🗑 Удалить {row['tg_id']}", callback_data=f"adm:drop:{row['tg_id']}"
        )
    builder.button(text="⬅️ В админ-панель", callback_data="adm:panel")
    builder.adjust(1)
    return builder.as_markup()


def revoke_confirm_kb(tg_id: int) -> InlineKeyboardMarkup:
    """Подтверждение до исключения: исключение необратимо одним кликом."""
    return _kb(
        [
            InlineKeyboardButton(
                text="✅ Да, забрать доступ", callback_data=f"adm:revoke_yes:{tg_id}"
            )
        ],
        [InlineKeyboardButton(text="↩️ Оставить как есть", callback_data="adm:panel")],
    )


def cancel_kb() -> InlineKeyboardMarkup:
    return _kb([InlineKeyboardButton(text="Отмена", callback_data="adm:panel")])



def date_confirm_kb() -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text="✅ Подтвердить дату", callback_data="adm:date_confirm")],
        [InlineKeyboardButton(text="Отмена", callback_data="adm:panel")],
    )
