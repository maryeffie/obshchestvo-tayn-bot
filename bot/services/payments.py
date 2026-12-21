"""Обработка платежей и событий подписок Prodamus: выдача, продление, защита автосписаний.

Вызывается ТОЛЬКО после проверки HMAC-подписи в `bot/webhook.py` (либо напрямую из
доверенных админ-команд `/testpay`, `/fakepay` и тестов). Никогда не используем
`urlSuccess`/возврат браузера как доказательство оплаты.
"""

from __future__ import annotations

import html
import json
import logging
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from .. import texts
from ..config import Settings
from ..db import Database
from ..prodamus import Notification, ProdamusClient
from ..utils import fmt_price, from_iso, human_username, to_iso, utcnow
from .access import AccessService

log = logging.getLogger(__name__)


def _digits(value: str | None) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def _raw_contacts(raw_text: str | None) -> tuple[str | None, str | None]:
    if not raw_text:
        return None, None
    try:
        obj = json.loads(raw_text)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(obj, dict):
        return None, None
    phone = obj.get("customer_phone")
    email = obj.get("customer_email")
    return (
        str(phone) if phone not in (None, "") else None,
        str(email).strip().lower() if email not in (None, "") else None,
    )


def _event_dedup_key(note: Notification) -> str:
    base = (
        note.profile_id
        or note.order_id
        or note.phone
        or note.email
        or str(note.date_next_payment or "")
        or note.plan_id
        or "anon"
    )
    stamp = to_iso(note.event_ts) if note.event_ts else (note.status_text[:30])
    return f"{note.event}:{base}:{note.last_attempt}:{stamp}"


class PaymentProcessor:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        access: AccessService,
        prodamus: ProdamusClient,
    ) -> None:
        self.settings = settings
        self.db = db
        self.access = access
        self.prodamus = prodamus

    # ------------------------------------------------------------- создание заказа

    @staticmethod
    def new_order_id(tg_id: int) -> str:
        """Наш уникальный номер заказа (в Prodamus передаётся как order_id ссылки -> вернётся в order_num)."""
        return f"tg{tg_id}-{uuid.uuid4().hex[:12]}"

    async def create_payment_link(
        self, tg_id: int, *, promo_code: str | None = None
    ) -> tuple[str, int, str, int]:
        """Возвращает (прямая ссылка на Prodamus, итоговая сумма, наш order_id, скидка)."""
        discount = 0
        if promo_code:
            ok, reason = await self.db.promo_is_valid(promo_code)
            if ok:
                promo = await self.db.get_promo(promo_code)
                assert promo is not None
                discount = round(self.settings.price * promo["discount_percent"] / 100)
                promo_code = promo["code"]
            else:
                log.info("Промокод %s отклонён: %s", promo_code, reason)
                promo_code, discount = None, 0
        return await self._create_dynamic_link(tg_id, discount=discount, promo_code=promo_code)

    async def _create_dynamic_link(
        self,
        tg_id: int,
        *,
        discount: int = 0,
        promo_code: str | None = None,
        one_time: bool = False,
    ) -> tuple[str, int, str, int]:
        """Общий конструктор ссылки для обычной подписки, /pay1 и разового счёта."""
        discount = max(0, min(discount, self.settings.price))
        amount = self.settings.price - discount
        order_id = self.new_order_id(tg_id)
        url = self.prodamus.payment_url(
            tg_id,
            order_id,
            self.settings.price,
            discount,
            currency="rub" if one_time else None,
            one_time=one_time,
        )
        await self.db.create_order(
            order_id=order_id,
            tg_id=tg_id,
            amount=amount,
            promo_code=promo_code,
            is_recurring=self.settings.is_recurrent and not one_time,
            currency="foreign" if one_time else "rub",
            checkout_url=url,
            checkout_token=uuid.uuid4().hex,
        )
        return url, amount, order_id, discount

    async def create_test_payment_link(self, tg_id: int) -> tuple[str, int, str, int]:
        """/pay1 использует ровно тот же механизм подписки, что и основная оплата (скидка до 1 ₽)."""
        return await self._create_dynamic_link(tg_id, discount=max(0, self.settings.price - 1))

    async def create_foreign_link(self, tg_id: int) -> tuple[str, int, str, str]:
        """Метод совместимости для тестов/опционального динамического счёта.

        Важно: штатный UI `cur:menu` ведёт по правилу Марины на `FOREIGN_CHOOSE` и
        ручную персональную ссылку через `support_url` — этот метод в UI не вызывается,
        но остаётся рабочим для админов/интеграций и тестов.
        """
        if not self.settings.prodamus_foreign_url:
            raise ValueError("Ссылка для оплаты из-за рубежа не настроена")
        if self.settings.prodamus_foreign_dynamic:
            url, amount, order_id, _ = await self._create_dynamic_link(tg_id, one_time=True)
            return url, amount, order_id, "rub"
        order_id = self.new_order_id(tg_id)
        url = self.prodamus.foreign_payment_url(tg_id, order_id)
        if url is None:
            raise ValueError("Ссылка для оплаты из-за рубежа не настроена")
        await self.db.create_order(
            order_id=order_id,
            tg_id=tg_id,
            amount=self.settings.price,
            is_recurring=False,
            currency="foreign",
            checkout_url=url,
            checkout_token=uuid.uuid4().hex,
        )
        return url, self.settings.price, order_id, "rub"

    async def create_link_auto(self, tg_id: int) -> tuple[str, int, str, str]:
        """Рублёвая или валютная ссылка по истории `last_currency` пользователя."""
        user = await self.db.get_user(tg_id) or {}
        currency = str(user.get("last_currency") or "rub").lower()
        if currency != "rub":
            try:
                return await self.create_foreign_link(tg_id)
            except ValueError:
                log.warning("Не удалось собрать зарубежную ссылку, отдаю рублёвую")
        url, amount, order_id, _discount = await self.create_payment_link(tg_id)
        return url, amount, order_id, "rub"

    async def checkout_button_url(self, order_id: str, direct_url: str) -> str:
        """Ссылка кнопки оплаты: наш `/checkout/{token}` (при настроенном публичном HTTPS)
        или прямая ссылка Prodamus, если публичного HTTPS нет."""
        base = self.settings.public_base_url or ""
        try:
            parsed = urlsplit(base)
            _port = parsed.port
            valid = (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.hostname.lower() not in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
                and not parsed.username
                and not parsed.password
                and parsed.path in {"", "/"}
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            return direct_url
        order = await self.db.get_order(order_id)
        if not order or not order.get("checkout_token"):
            return direct_url
        return f"{base.rstrip('/')}/checkout/{order['checkout_token']}"

    # ------------------------------------------------------------ обработка вебхука

    async def handle(self, data: dict) -> str:
        """Обрабатывает уже ПРОВЕРЕННОЕ подписью уведомление Prodamus.

        Возвращает метку результата для логов (paid, renewed, duplicate, failed,
        subscription-cancelled, subscription-reactivated, retry-failed,
        payment-failed-final, info, unknown-user).
        """
        test_flag = str((data or {}).get("is_test") or "").strip().lower()
        if test_flag in {"1", "true", "yes"}:
            # Тестовый/демо-платёж на стороне Prodamus: реальных денег не приходило.
            # Для проверки за 1 ₽ у нас используется /pay1 (реальный платёж без is_test=1).
            log.warning("Отклонено тестовое уведомление Prodamus (is_test=%s) — доступ не выдаётся", test_flag)
            return "info"

        note = self.prodamus.parse(data or {})
        raw_for_log = note.raw if isinstance(note.raw, dict) else (data or {})

        # --- 1. Специальные события жизненного цикла подписки Prodamus ------------
        if note.event == "auto_payment_reminder":
            # Prodamus предупреждает о ПРЕДСТОЯЩЕМ автосписании. Денег ещё нет!
            # Используем это только чтобы знать, что подписка в Prodamus активна.
            tg_id, _order = await self._resolve_user_and_order(note, raw_for_log)
            if tg_id is not None and await self.db.get_user(tg_id) is not None:
                await self.db.mark_subscription_active_info(
                    tg_id,
                    profile_id=note.profile_id,
                    plan_id=note.plan_id,
                    next_payment_at_iso=to_iso(note.date_next_payment) if note.date_next_payment else None,
                )
            return "info"

        if note.event == "reactivation":
            tg_id, _order = await self._resolve_user_and_order(note, raw_for_log)
            if tg_id is not None:
                user = await self.db.get_user(tg_id)
                if user is not None:
                    current_until = from_iso(user.get("paid_until"))
                    next_dt = note.date_next_payment
                    new_until = next_dt if (next_dt and (current_until is None or next_dt > current_until)) else None
                    await self.db.mark_subscription_active_info(
                        tg_id,
                        profile_id=note.profile_id,
                        plan_id=note.plan_id,
                        next_payment_at_iso=to_iso(next_dt) if next_dt else None,
                        reactivated=True,
                        paid_until=new_until,
                    )
                    await self.access.notify_admins(
                        "✅ <b>Prodamus: автосписание снова активно (повторная активация)</b>\n\n"
                        f"Участник: {html.escape(human_username(user))} (<code>{tg_id}</code>)"
                    )
            return "subscription-reactivated"

        if note.event in {"deactivation", "finish"} or note.kind == "cancelled":
            return await self._handle_subscription_stop(note, raw_for_log)

        if note.event == "retry_failed":
            return await self._handle_retry_failed(note, raw_for_log)

        # --- 2. Обычная неуспешная оплата (отказ на странице оплаты, без цикла рекуррента) ---
        if note.kind == "failed":
            tg_id, order = await self._resolve_user_and_order(note, raw_for_log)
            await self.db.add_payment(
                order_id=note.prodamus_order_id or note.order_id,
                local_order_id=order["order_id"] if order else note.order_id,
                tg_id=tg_id,
                amount=note.order_sum,
                kind="failed",
                is_renewal=note.is_renewal,
                status_text=note.status_text,
                raw=raw_for_log,
            )
            if tg_id is None:
                await self._notify_unknown_payment(note, raw_for_log, order)
                return "unknown-user"
            if order is not None and order.get("status") != "paid":
                await self.db.set_order_status(order["order_id"], "failed")
            await self.access.send_failure(tg_id)
            log.info("Неуспешная оплата на форме у %s", tg_id)
            return "failed"

        if note.kind != "paid":
            # Любые неизвестные/информационные статусы: отвечаем 200 без выдачи доступа
            log.info("Информационное уведомление Prodamus (без денег): %s", note.event)
            return "info"

        # --- 3. Успешный платёж (первый платёж, оплата по order_num, автосписание) ---
        tg_id, order = await self._resolve_user_and_order(note, raw_for_log)
        if tg_id is None:
            await self._save_unknown_paid(note, raw_for_log)
            return "unknown-user"
        user = await self.db.get_user(tg_id)
        if user is None:
            # Человек оформил заказ, но ещё не писал боту (или писал давно и запись чистили):
            # если заказ/профиль/подтверждённый контакт однозначно его — создаём карточку.
            user = await self.db.upsert_user(tg_id)

        # Денежные параметры и сумма для отображения и рублёвой статистики
        order_currency = str((order or {}).get("currency") or "rub").lower()
        paid_currency = (note.charged_currency or note.currency or "").lower()
        is_foreign = order_currency != "rub" or paid_currency not in ("", "rub")

        if note.charged_amount is not None and paid_currency:
            display_amount: float | int = note.charged_amount
            display_currency = paid_currency
        elif (
            paid_currency not in ("", "rub")
            and note.order_sum is not None
            and not (order is not None and abs(float(note.order_sum) - float(order["amount"])) < 0.01)
        ):
            # В webhook без currency_sum Prodamus указал sum в валюте (например 9 EUR)
            display_amount = note.order_sum
            display_currency = paid_currency
        else:
            # sum в рублях (нельзя показывать «790 $» при сумме счёта 790 ₽!)
            display_amount = (
                note.order_sum
                if note.order_sum is not None
                else (order["amount"] if order else self.settings.price)
            )
            display_currency = "rub"

        if is_foreign:
            stats_amount: float | int = (
                order["amount"] if order is not None and order["amount"] is not None else self.settings.price
            )
        else:
            stats_amount = (
                note.order_sum
                if note.order_sum is not None
                else (order["amount"] if order is not None and order["amount"] is not None else self.settings.price)
            )

        dedup_key = self._payment_dedup_key(note, raw_for_log)
        prodamus_pid = (
            note.prodamus_order_id
            if note.prodamus_order_id and note.prodamus_order_id != "0"
            else None
        )
        local_order_id = order["order_id"] if order is not None else None
        auto_debit = self._is_auto_debit(note, order)

        applied, paid_until, is_renewal = await self.db.apply_paid_payment(
            tg_id=tg_id,
            amount=stats_amount,
            status_text=note.status_text,
            raw=raw_for_log,
            days=self.settings.subscription_days,
            is_foreign=is_foreign,
            currency=(paid_currency if is_foreign else "rub"),
            dedup_key=dedup_key,
            prodamus_id=prodamus_pid,
            local_order_id=local_order_id,
            is_renewal_flag=is_renewal_flag(note, auto_debit),
            is_subscription=note.is_subscription,
            is_auto_debit=auto_debit,
            profile_id=note.profile_id,
            plan_id=note.plan_id,
            payment_num=note.payment_num,
            date_next_payment=note.date_next_payment if (note.is_subscription or auto_debit) else None,
            phone=note.phone,
            email=note.email,
            mark_contacts_verified=self._may_verify_contacts(note, order, user),
        )
        if not applied or paid_until is None:
            log.info("Повторное уведомление об уже учтённом платеже (%s) — пропускаем", dedup_key)
            return "duplicate"

        # Уведомления пользователю и админам (после commit)
        try:
            if is_renewal:
                await self.access.send_renewed(
                    tg_id, paid_until, show_cancel=not is_foreign
                )
            else:
                await self.access.send_access(tg_id, paid_until=paid_until)
        except Exception:  # noqa: BLE001 — доставка не должна валить учёт оплаты
            log.exception("Ошибка отправки сообщения пользователю %s после оплаты", tg_id)

        try:
            await self.access.notify_payment(
                tg_id,
                display_amount,
                currency=display_currency,
                renewal=is_renewal,
                promo_code=(order or {}).get("promo_code"),
                username=user.get("username"),
            )
        except Exception:  # noqa: BLE001
            log.exception("Не удалось уведомить админов об оплате %s", tg_id)

        log.info(
            "Оплата засчитана: tg_id=%s, %s, продление=%s, доступ до %s (auto_debit=%s)",
            tg_id,
            fmt_price(display_amount, display_currency),
            is_renewal,
            paid_until.isoformat(),
            auto_debit,
        )
        return "renewed" if is_renewal else "paid"

    # --------------------------------------------------------- разбор пользователя

    async def _find_order(self, note: Notification, raw: dict) -> dict | None:
        """Находит НАШ заказ в таблице orders только по точному локальному номеру.

        Числовой внутренний `order_id` Prodamus (51250997 и т.п.) с таблицей orders
        НИКОГДА не сопоставляется.
        """
        if note.order_id and note.extra_order_id and note.order_id != note.extra_order_id:
            return None
        if note.order_id:
            return await self.db.get_order(note.order_id)
        if note.extra_order_id:
            return await self.db.get_order(note.extra_order_id)
        if note.parent_order_id:
            po = await self.db.get_order(note.parent_order_id)
            if po is not None:
                return po
        # Если в поле order_id передали непосредственно НАШ нечисловой order_id (старые вызовы/тесты)
        if note.prodamus_order_id and not str(note.prodamus_order_id).isdigit():
            po = await self.db.get_order(note.prodamus_order_id)
            if po is not None:
                return po
        if note.tg_id and note.tg_id > 0:
            rows = await self.db.list_pending_orders(note.tg_id)
            return rows[0] if len(rows) == 1 else None
        return None

    async def _resolve_user_and_order(
        self, note: Notification, raw: dict
    ) -> tuple[int | None, dict | None]:
        order = await self._find_order(note, raw)
        if order is not None:
            tg_id = int(order["tg_id"])
            # Явный tg_user_id из webhook не должен противоречить владельцу заказа
            if note.tg_id and note.tg_id != tg_id:
                return None, order
            return tg_id, order

        # order_num явно присутствовал, но такого заказа у нас нет — не подменяем
        # контактом или телефоном («другой заказ + чужой телефон»).
        if note.order_id:
            return None, None

        # 1) Привязанный профиль подписчика Prodamus (самый точный ключ рекуррента)
        if note.profile_id:
            prof_user = await self.db.get_user_by_profile_id(note.profile_id)
            if prof_user is not None:
                return int(prof_user["tg_id"]), None

        # 2) tg_user_id без уникального заказа — не используем как самостоятельное разрешение
        if note.tg_id:
            return None, None

        # 3) Телефон / почта — только подтверждённые и без двусмысленности
        if note.phone or note.email:
            user = await self.db.get_user_by_contact(note.phone, note.email)
            if user is not None:
                return int(user["tg_id"]), None
        return None, None

    @staticmethod
    def _is_auto_debit(note: Notification, order: dict | None) -> bool:
        if note.autopayment == "1" or note.payment_init == "auto":
            return True
        if note.payment_num is not None and note.payment_num >= 2:
            return True
        if note.action_code == "auto_payment" and note.kind == "paid" and not note.order_id:
            return True
        return False

    @staticmethod
    def _may_verify_contacts(note: Notification, order: dict | None, user: dict) -> bool:
        """Можем ли доверять phone/email из уведомления как подтверждённым для человека.

        Да — когда платёж пришёл по собственной ссылке заказа этого пользователя
        или профиль подписки уже привязан к нему. Если человек уже сохранял ДРУГОЙ
        телефон — новый не верифицируем поверх старого.
        """
        own_source = (order is not None and int(order["tg_id"]) == int(user["tg_id"])) or bool(
            note.profile_id and user.get("prodamus_profile_id") == note.profile_id
        )
        return bool(own_source)

    def _payment_dedup_key(self, note: Notification, raw: dict) -> str:
        if note.prodamus_order_id and note.prodamus_order_id != "0":
            return f"pd:{note.prodamus_order_id}"
        if note.profile_id and note.payment_num is not None:
            return f"sub:{note.profile_id}:{note.payment_num}"
        if note.order_id:
            return f"ord:{note.order_id}:{note.kind}"
        return f"raw:{uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)).hex}"

    async def _save_unknown_paid(self, note: Notification, raw: dict) -> None:
        """Сохраняет непривязанный платёж и один раз предупреждает админов."""
        stats_amount = note.order_sum if note.order_sum is not None else self.settings.price
        is_new = await self.db.record_unmatched_payment(
            dedup_key=self._payment_dedup_key(note, raw),
            prodamus_order_id=note.prodamus_order_id,
            local_order_id=note.order_id,
            amount=stats_amount,
            status_text=note.status_text,
            raw=raw,
            profile_id=note.profile_id,
            payment_num=note.payment_num,
        )
        if is_new or await self.db.claim_notification("unk-adm:" + self._payment_dedup_key(note, raw)):
            await self._notify_unknown_payment(note, raw, None)

    async def _notify_unknown_payment(
        self, note: Notification, raw: dict, order: dict | None
    ) -> None:
        pid = note.prodamus_order_id or "—"
        onum = note.order_id or "—"
        if note.charged_amount is not None and note.charged_currency:
            amount_label = fmt_price(note.charged_amount, note.charged_currency)
        elif note.order_sum is not None:
            cur = (note.currency or "rub") if note.order_sum != (order["amount"] if order else note.order_sum) else "rub"
            amount_label = fmt_price(note.order_sum, cur or "rub")
        else:
            amount_label = "—"
        snippet = json.dumps(raw, ensure_ascii=False, default=str)[:800]
        text = (
            "⚠️ <b>Платёж пришёл, но непонятно, кому открыть доступ</b>\n\n"
            f"Заказ Prodamus: <code>{html.escape(str(pid))}</code>\n"
            f"Наш номер (order_num): <code>{html.escape(str(onum))}</code>\n"
            f"Сумма: {html.escape(amount_label)}\n"
            f"Телефон: {html.escape(str(note.phone or '—'))}\n"
            f"Почта: {html.escape(str(note.email or '—'))}\n"
            f"Что передал Prodamus: <code>{html.escape(str(note.extra if hasattr(note, 'extra') else raw.get('customer_extra') or '—'))}</code>\n\n"
            "<b>Как выдать доступ:</b>\n"
            "1. Попросите участника открыть бота и нажать «Я оплатил — проверить» (или написать /start) — "
            "если телефон или почта в боте совпадают с платежом, доступ откроется сам.\n"
            "2. Проверить неразобранные: /pending, посмотреть сырой ответ: <code>/raw "
            f"{html.escape(str(pid))}</code>.\n"
            "3. Или выдать вручную после проверки: <code>/grant ID</code>.\n\n"
            "<i>Технические детали для разработчика:</i>\n"
            f"<code>{html.escape(snippet)}</code>"
        )
        await self.access.notify_admins(text)

    # ---------------------------------------------------- события автосписаний

    async def _handle_subscription_stop(self, note: Notification, raw: dict) -> str:
        tg_id, _order = await self._resolve_user_and_order(note, raw)
        failed = bool(note.error_code) or (note.last_attempt == "yes" and note.event == "deactivation")
        self_cancelled = False
        if not failed and note.event == "deactivation":
            # Деактивация НЕ из-за ошибки карты: пользователь (active_user=0) или менеджер.
            # Сам пользователь отписался, если active_user='0' либо явных менеджерских признаков нет.
            self_cancelled = note.active_user == "0" or (
                not note.active_manager == "0" and note.active_user != "1"
            )
        if note.event == "finish":
            self_cancelled = False  # завершение само по себе не делает отмену «самоотказом», не срезаем срок

        if tg_id is not None and await self.db.get_user(tg_id) is not None:
            await self.db.apply_subscription_deactivation(
                tg_id,
                self_cancelled=self_cancelled and not failed,
                failed_retries=failed,
            )
            user = await self.db.get_user(tg_id)
            assert user is not None
            if failed:
                until_dt = from_iso(user.get("paid_until"))
                ok = await self.db.claim_notification(
                    f"stop-user:{note.profile_id or tg_id}:{user.get('paid_until') or ''}:{note.event_ts or ''}"
                )
                if ok:
                    date_str = (
                        until_dt.strftime("%d.%m.%Y")
                        if until_dt
                        else "—"
                    )
                    await self.access._safe_send(
                        tg_id, texts.SUBSCRIPTION_RETRY_STOPPED_USER.format(date=date_str)
                    )
                    await self.access.notify_admins(
                        texts.ADMIN_SUBSCRIPTION_STOPPED.format(
                            user=html.escape(human_username(user)),
                            tg_id=tg_id,
                            code=html.escape(note.error_code or "last_attempt"),
                            date=date_str,
                        )
                    )
            else:
                await self.access.notify_admins(
                    "🔁 <b>Подписка изменена на стороне Prodamus</b>\n\n"
                    f"Пользователь: {html.escape(human_username(user))}\n"
                    f"ID: <code>{tg_id}</code>\n"
                    f"Событие: <code>{html.escape(note.event or 'deactivation')}</code> — Prodamus\n\n"
                    "Автосписание в базе бота отмечено, уже оплаченный период до <b>"
                    f"{user.get('paid_until') and user['paid_until'][:10]}</b> НЕ сокращён."
                )
        return "subscription-cancelled"

    async def _handle_retry_failed(self, note: Notification, raw: dict) -> str:
        """Неудачная попытка списания внутри цикла retry Prodamus."""
        tg_id, _order = await self._resolve_user_and_order(note, raw)
        last = note.last_attempt == "yes"
        if tg_id is None:
            log.warning("retry_failed без однозначного получателя (profile_id=%s)", note.profile_id)
            return "retry-failed"
        user = await self.db.get_user(tg_id)
        if user is None:
            return "retry-failed"

        until_dt = from_iso(user.get("paid_until"))
        date_str = until_dt.strftime("%d.%m.%Y") if until_dt else "—"
        today = utcnow().strftime("%Y-%m-%d")

        if last:
            await self.db.apply_subscription_deactivation(
                tg_id, self_cancelled=False, failed_retries=True
            )
            if await self.db.claim_notification(f"retry-last-user:{note.profile_id or tg_id}:{user.get('paid_until')}"):
                await self.access._safe_send(
                    tg_id, texts.SUBSCRIPTION_RETRY_STOPPED_USER.format(date=date_str)
                )
            await self.access.notify_admins(
                texts.ADMIN_SUBSCRIPTION_STOPPED.format(
                    user=html.escape(human_username(user)),
                    tg_id=tg_id,
                    code=html.escape(note.error_code or "last_attempt"),
                    date=date_str,
                )
            )
            return "payment-failed-final"

        # Попытки ещё идут: подписка у Prodamus АКТИВНА — защищаем от напоминаний «купите» и кика
        await self.db.mark_subscription_retrying(
            tg_id,
            profile_id=note.profile_id,
            next_payment_at_iso=to_iso(note.date_next_payment) if note.date_next_payment else None,
        )
        user = await self.db.get_user(tg_id)
        if await self.db.claim_notification(f"retry-user-day:{tg_id}:{today}"):
            from ..keyboards import member_kb

            await self.access._safe_send(
                tg_id,
                texts.SUBSCRIPTION_RETRY_USER,
                member_kb(show_cancel=bool(int(user.get("auto_renew") or 0))),
            )
        if await self.db.claim_notification(f"retry-admin-day:{tg_id}:{today}"):
            attempt = f"{note.profile_id or ''} ({today})".strip()
            await self.access.notify_admins(
                texts.ADMIN_SUBSCRIPTION_RETRY.format(
                    user=html.escape(human_username(user)),
                    tg_id=tg_id,
                    attempt=html.escape(attempt),
                    code=html.escape(note.error_code or "—"),
                    date=date_str,
                )
            )
        return "retry-failed"

    # ------------------------------------------------------------- авто-поиск оплат

    async def claim_unmatched(self, tg_id: int) -> datetime | None:
        """Ищет ранее непривязанные оплаты по ТОЧНОМУ совпадению сохранённых контактов человека.

        Вызывается при действии самого пользователя (/start или «Я оплатил — проверить»).
        НЕ отправляет сообщений сама (никаких двойных «ссылки ниже»!) — возвращает
        итоговую дату доступа; вызывающий хендлер присылает ОДНО сообщение со ссылками.
        """
        if tg_id is None or tg_id <= 0:
            return None
        user = await self.db.get_user(tg_id)
        if user is None:
            return None
        phone_digits = _digits(user.get("phone"))
        email_norm = (user.get("email") or "").strip().lower()
        if not phone_digits and not email_norm:
            return None

        rows = await self.db.list_unapplied_payments(limit=500)
        claimed_until: datetime | None = None
        used_contact_phone: str | None = None
        used_contact_email: str | None = None

        for row in rows[:30]:
            raw_text = row.get("raw")
            p_raw, e_raw = _raw_contacts(raw_text)
            match_phone = bool(phone_digits and p_raw and _digits(p_raw) == phone_digits)
            match_email = bool(email_norm and e_raw and e_raw == email_norm)
            if not (match_phone or match_email):
                continue

            # Не отдаём чужой платёж, если этот же телефон/email записан и у другого участника
            candidates = await self.db.get_users_by_contact_loose(
                p_raw if match_phone else None, e_raw if match_email else None
            )
            if any(int(c["tg_id"]) != int(tg_id) for c in candidates):
                continue

            try:
                parsed_raw = json.loads(raw_text) if isinstance(raw_text, str) else dict(raw_text or {})
            except (ValueError, TypeError):
                parsed_raw = {}
            note = self.prodamus.parse(parsed_raw)
            # Не присваиваем платёж, который принадлежит конкретному локальному заказу ДРУГОГО tg_id
            if row.get("local_order_id"):
                loc_order = await self.db.get_order(row["local_order_id"])
                if loc_order is not None and int(loc_order["tg_id"]) != int(tg_id):
                    continue

            is_foreign = (note.currency not in (None, "", "rub")) and not note.plan_id
            auto_debit = self._is_auto_debit(note, None)
            next_dt = note.date_next_payment if auto_debit else None
            applied, until_dt, _ren = await self.db.apply_paid_payment(
                tg_id=tg_id,
                amount=self.settings.price if is_foreign else (row.get("amount") or note.order_sum or self.settings.price),
                status_text=row.get("status_text") or note.status_text,
                raw=parsed_raw,
                days=self.settings.subscription_days,
                is_foreign=is_foreign,
                currency=(note.currency or "rub"),
                dedup_key=row.get("dedup_key") or f"row:{row['id']}",
                prodamus_id=(
                    note.prodamus_order_id
                    if note.prodamus_order_id not in (None, "0")
                    else (row.get("order_id") if row.get("order_id") != row.get("local_order_id") else None)
                ),
                local_order_id=row.get("local_order_id"),
                is_subscription=note.is_subscription,
                is_auto_debit=auto_debit,
                profile_id=row.get("profile_id") or note.profile_id,
                plan_id=note.plan_id,
                payment_num=row.get("payment_num") or note.payment_num,
                date_next_payment=next_dt,
                phone=p_raw,
                email=e_raw,
                mark_contacts_verified=True,
                reuse_payment_id=int(row["id"]),
            )
            if applied and until_dt is not None:
                claimed_until = until_dt
                if match_phone and p_raw:
                    used_contact_phone = p_raw
                if match_email and e_raw:
                    used_contact_email = e_raw
                log.info(
                    "Оплата %s сопоставлена с участником %s (явное действие пользователя), доступ до %s",
                    row.get("order_id"),
                    tg_id,
                    until_dt.isoformat(),
                )

        if claimed_until is not None:
            # Закрепляем контакты как подтверждённые (мы проверили их уникальность среди всех участников),
            # чтобы следующие автосписания находили человека без нажатия кнопки.
            if used_contact_phone or used_contact_email:
                await self.db.save_contacts(
                    tg_id, used_contact_phone, used_contact_email, verified=True
                )
        return claimed_until

    async def replay_unapplied_payments(self) -> dict[str, int]:
        """Повторно проверяет непривязанные/неприменённые оплаты и восстанавливает статус доступа.

        Запускается при старте бота ДО плановой проверки просрочек (expire).
        Никого не кикает и не шлёт спам — только зачисляет подтверждённые платежи,
        которые теперь можно надёжно привязать (появился profile_id/подтверждённый контакт).
        """
        stats = {"applied": 0, "still_unmatched": 0}
        rows = await self.db.list_unapplied_payments(limit=500)
        for row in rows:
            try:
                raw = json.loads(row["raw"]) if isinstance(row.get("raw"), str) else (row.get("raw") or {})
                if not isinstance(raw, dict):
                    continue
                note = self.prodamus.parse(raw)
                tg_id, order = await self._resolve_user_and_order(note, raw)
                if tg_id is None or await self.db.get_user(tg_id) is None:
                    stats["still_unmatched"] += 1
                    continue
                # Во время реплея НЕ выдаём повторно по уже оплаченному обычному заказу
                local_order_id = row.get("local_order_id") or (order["order_id"] if order else None)
                order_currency = str((order or {}).get("currency") or "rub").lower()
                paid_currency = (note.charged_currency or note.currency or "").lower()
                is_foreign = order_currency != "rub" or paid_currency not in ("", "rub")
                auto_debit = self._is_auto_debit(note, order)
                applied, paid_until, is_renewal = await self.db.apply_paid_payment(
                    tg_id=tg_id,
                    amount=(order["amount"] if order and is_foreign else (row.get("amount") or note.order_sum or self.settings.price)),
                    status_text=note.status_text,
                    raw=raw,
                    days=self.settings.subscription_days,
                    is_foreign=is_foreign,
                    currency=paid_currency or "rub",
                    dedup_key=row.get("dedup_key") or f"row:{row['id']}",
                    prodamus_id=note.prodamus_order_id if note.prodamus_order_id != "0" else None,
                    local_order_id=local_order_id,
                    is_subscription=note.is_subscription,
                    is_auto_debit=auto_debit,
                    profile_id=note.profile_id,
                    plan_id=note.plan_id,
                    payment_num=note.payment_num,
                    date_next_payment=note.date_next_payment if auto_debit else None,
                    phone=note.phone,
                    email=note.email,
                    mark_contacts_verified=bool(order or note.profile_id),
                    reuse_payment_id=int(row["id"]),
                )
                if applied and paid_until is not None:
                    stats["applied"] += 1
                    if is_renewal:
                        await self.access.send_renewed(tg_id, paid_until)
                    else:
                        await self.access.send_access(tg_id, paid_until=paid_until)
            except Exception:  # noqa: BLE001 — одна запись не должна ломать запуск бота
                log.exception("Ошибка повторного разбора непривязанного платежа id=%s", row.get("id"))

        # Консистентность статуса: люди с активной подпиской Prodamus или оплаченным сроком
        # не должны висеть в статусе expired (например, выкинутые старой версией бота).
        active_rows = await self.db._fetchall(
            "SELECT tg_id, paid_until FROM users WHERE tg_id > 0 AND status = 'expired' "
            "AND (prodamus_active = 1 OR (paid_until IS NOT NULL AND paid_until > ?))",
            (to_iso(utcnow()),),
        )
        for u in active_rows:
            await self.db.set_status(int(u["tg_id"]), "active")
        if stats["applied"]:
            log.info("При старте автоматически дозачтено оплат: %s", stats["applied"])
        return stats

    # ------------------------------------------------------------- ручная выдача

    async def grant_manually(
        self, tg_id: int, days: int | None = None
    ) -> tuple[bool, datetime, str | None]:
        """Ручная выдача доступа админом: НЕ сбрасывает auto_renew/cancelled_at."""
        days = days or self.settings.subscription_days
        user = await self.db.get_user(tg_id) or await self.db.upsert_user(tg_id)
        now = utcnow()
        current_until = from_iso(user.get("paid_until"))
        base = current_until if current_until and current_until > now else now
        paid_until = base + timedelta(days=days)
        await self.db.grant_manual_access(tg_id, paid_until)
        ok, error = await self.access.send_access(tg_id, manual=True, paid_until=paid_until)
        return ok, paid_until, error


def is_renewal_flag(note: Notification, auto_debit: bool) -> bool:
    return bool(auto_debit or note.payment_num and note.payment_num >= 2)


__all__ = ["PaymentProcessor"]
