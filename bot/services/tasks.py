"""Фоновые задачи: напоминания только ручным/разовым плательщикам и защита автосписаний.

Правило «Общества тайн»:
  * Людям, у которых подписка Prodamus ЖИВА (`prodamus_active = 1` — первый платёж
    по подписке, авто-списание, повторная активация или `auto_payment_reminder`),
    бот НЕ присылает ссылки «купить новую подписку» и НЕ исключает их из канала
    по локальной дате `paid_until`. Автосписание делает Prodamus, у него свой
    цикл повторных попыток (и свои письма клиентам за 3 и 1 день до списания).
  * Людям с ручным/разовым продлением (`prodamus_active = 0`, в том числе валютным
    разовым плательщикам) напоминания приходят в стадиях за N дней, в день окончания
    и на следующий день. Тот, кто САМ отменил подписку (`cancelled_at`), не получает
    напоминаний и исключается ровно в `paid_until` без отсрочки.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ..config import Settings
from ..db import Database
from ..utils import fmt_date, fmt_price, from_iso, human_username, to_iso, utcnow
from .access import AccessService
from .payments import PaymentProcessor

log = logging.getLogger(__name__)

REMINDER_STAGES = ("soon", "today", "late")


class ScheduledTasks:
    """Один «тик» планировщика (каждые 10 минут в run.py)."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        access: AccessService,
        payments: PaymentProcessor | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.access = access
        self.payments = payments

    def _grace_days(self, user: dict) -> int:
        """Дней отсрочки: 0 для самоотказавшегося или установленной точной даты."""
        if user.get("cancelled_at") or user.get("exact_access_end"):
            return 0
        return max(0, self.settings.grace_days)

    def _expire_deadline(self, user: dict, paid_until: datetime) -> datetime:
        base = paid_until
        grace_base = from_iso(user.get("grace_until"))
        if grace_base is not None and grace_base > base and not user.get("cancelled_at") and not user.get("exact_access_end"):
            base = grace_base
        return base + timedelta(days=self._grace_days(user))

    async def tick(self) -> dict[str, int]:
        reminded = await self.send_renewal_reminders()
        expired = await self.expire_subscriptions()
        if reminded or expired:
            log.info("Плановая проверка: напоминаний %s, исключений %s", reminded, expired)
        return {"reminded": reminded, "expired": expired}

    # --------------------------------------- напоминания (только ручные продления)

    def stage_for(self, paid_until, now) -> int:
        triggers = (
            paid_until - timedelta(days=self.settings.reminder_days_before),
            paid_until,
            paid_until + timedelta(days=1),
        )
        stage = 0
        for index, moment in enumerate(triggers, start=1):
            if now >= moment:
                stage = index
        return stage

    async def send_renewal_reminders(self, force: bool = False) -> int:
        horizon = to_iso(utcnow() + timedelta(days=self.settings.reminder_days_before))
        users = await self.db.users_for_reminder(horizon)
        sent = 0
        now = utcnow()
        for user in users:
            # двойная защита на случай прямого SQL-запроса
            if int(user.get("prodamus_active") or 0) == 1 or user.get("cancelled_at"):
                continue
            paid_until = from_iso(user.get("paid_until"))
            if paid_until is None:
                continue
            stage = self.stage_for(paid_until, now)
            if stage <= int(user.get("reminder_stage") or 0) and not force:
                continue
            if stage <= 0:
                continue
            deadline = self._expire_deadline(user, paid_until)
            if now >= deadline:
                await self.db.set_reminder_stage(user["tg_id"], stage, user["paid_until"])
                continue

            pay_url, price_label = await self._renewal_url(int(user["tg_id"]))
            ok = await self.access.send_reminder(
                user["tg_id"],
                paid_until,
                REMINDER_STAGES[stage - 1],
                pay_url=pay_url,
                price_label=price_label,
            )
            await self.db.set_reminder_stage(user["tg_id"], stage, user["paid_until"])
            if ok:
                sent += 1
            else:
                await self.access.notify_admins(
                    "⚠️ <b>Напоминание о продлении не доставлено</b>\n\n"
                    f"Участник: {human_username(user)}\n"
                    f"ID: <code>{user['tg_id']}</code>\n"
                    f"Доступ до: {fmt_date(paid_until, self.settings.timezone)}\n\n"
                    "Скорее всего человек заблокировал бота — напишите ему сами."
                )
        return sent

    async def _renewal_url(self, tg_id: int) -> tuple[str | None, str | None]:
        """Рублёвая ссылка на подписку для РУЧНЫХ продлений (не активных Prodamus)."""
        if self.payments is None:
            return None, None
        try:
            url, amount, _order_id, _discount = await self.payments.create_payment_link(tg_id)
            return url, fmt_price(amount, "rub")
        except Exception:  # noqa: BLE001
            log.exception("Не удалось создать ссылку на оплату для напоминания")
            return None, None

    # --------------------------------------- закрытие просроченных доступов

    async def expire_subscriptions(self) -> int:
        now = utcnow()
        users = await self.db.users_to_expire(to_iso(now))
        kicked = 0
        for user in users:
            paid_until = from_iso(user.get("paid_until"))
            if paid_until is None:
                continue
            tg_id = int(user["tg_id"])

            # Главный страж от повтора инцидента 18–21 декабря: у подписчика с
            # активной подпиской Prodamus доступ по paid_until НЕ закрываем.
            # Если webhook об оплате задержался или не настроен — сначала проверяем кабинет.
            if int(user.get("prodamus_active") or 0) == 1 and not user.get("cancelled_at"):
                await self._warn_admin_unconfirmed(user, paid_until)
                continue

            deadline = self._expire_deadline(user, paid_until)
            if deadline > now:
                continue

            # Сверяем статус и дату ещё раз на момент записи — оплата могла прийти прямо сейчас
            fresh = await self.db.get_user(tg_id)
            if fresh is None or fresh.get("status") != "active":
                continue
            fresh_until = from_iso(fresh.get("paid_until"))
            if fresh_until is None:
                continue
            if int(fresh.get("prodamus_active") or 0) == 1 and not fresh.get("cancelled_at"):
                continue
            if fresh_until > now or self._expire_deadline(fresh, fresh_until) > now:
                continue

            await self.db.set_status(tg_id, "expired")
            result = await self.access.kick(tg_id)
            await self.access.send_farewell(tg_id)
            log.info("Доступ закрыт: tg_id=%s, канал=%s, чат=%s", tg_id, *result.values())
            kicked += 1
        return kicked

    async def _warn_admin_unconfirmed(self, user: dict, paid_until: datetime) -> None:
        period = user.get("paid_until") or paid_until.isoformat()
        key = f"unconfirmed-prodamus:{user['tg_id']}:{period}"
        try:
            if await self.db.claim_notification(key):
                from .. import texts
                import html

                await self.access.notify_admins(
                    texts.ADMIN_PRODAMUS_UNCONFIRMED.format(
                        user=html.escape(human_username(user)),
                        tg_id=int(user["tg_id"]),
                        date=fmt_date(paid_until, self.settings.timezone),
                    )
                )
        except Exception:  # noqa: BLE001
            log.warning("Не удалось предупредить админа о неподтверждённом списании %s", user.get("tg_id"))


__all__ = ["ScheduledTasks"]
