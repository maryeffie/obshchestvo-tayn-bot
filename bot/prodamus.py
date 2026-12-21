r"""Интеграция с Prodamus: платёжные ссылки, HMAC-подпись, разбор уведомлений.

Правила Prodamus (официальная документация Hmac.php / документация подписок):
  1. значения рекурсивно приводятся к строкам (True -> '1', False/None -> '');
  2. ключи рекурсивно сортируются (ksort); списки по индексам остаются списками;
  3. JSON с JSON_UNESCAPED_UNICODE (кириллица UTF-8), компактный, слэши '/' -> '\\/';

Входящие уведомления Prodamus отправляет как multipart/form-data (также встречаются
application/x-www-form-urlencoded и JSON) с подписью в заголовке `Sign`. Тело
подписки лежит в блоке `subscription` (при form-отправке — плоские ключи
`subscription[action_code]` и т.д.). Внутри `subscription.id` — ID ТАРИФА (один
на всех подписчиков!), а `subscription.profile_id` — профиль подписчика конкретного
клиента. Мы НИКОГДА не определяем участника по `subscription.id` и не ищем наш
заказ в таблице orders по числовому `order_id` Prodamus.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import aiohttp

from .config import Settings

log = logging.getLogger(__name__)

MOSCOW_TZ = ZoneInfo("Europe/Moscow")
SIGNATURE_KEYS = frozenset({"signature", "sign", "_payform_sign"})

PAID_STATUSES = {"success", "succeeded", "paid", "ok", "completed", "done"}
FAILED_STATUSES = {
    "fail",
    "failed",
    "failure",
    "error",
    "declined",
    "canceled",
    "cancelled",
    "rejected",
    "refused",
}
CANCELLED_STATUSES = {
    "expired",
    "finished",
    "deactivated",
    "inactive",
    "unsubscribed",
    "closed",
    "stopped",
}

TG_IN_ORDER = re.compile(r"^tg([1-9][0-9]*)-", re.IGNORECASE)
ORDER_MARKER_RE = re.compile(r"order:(tg[1-9][0-9]*-[0-9a-f]{12})")


# --------------------------------------------------------------------- подпись

def _json_candidates(payload: Any) -> list[str]:
    """Варианты компактного JSON (кириллица/экранирование и слэши) для проверки."""
    bodies = {
        json.dumps(payload, ensure_ascii=flag, separators=(",", ":"), sort_keys=True)
        for flag in (False, True)
    }
    return list(bodies | {body.replace("/", "\\/") for body in bodies})


def _stringify(value: Any) -> Any:
    """Рекурсивно приводит значения к строкам, как PHP strval() в Prodamus."""
    if isinstance(value, dict):
        return {str(k): _stringify(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stringify(v) for v in value]
    if isinstance(value, bool):
        return "1" if value else ""
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def sign_payload(
    payload: dict,
    secret: str,
    *,
    escape_slashes: bool = True,
    ensure_ascii: bool = False,
) -> str:
    """Подпись для исходящей ссылки или запроса к REST API Prodamus."""
    normalized = _stringify(payload)
    body = json.dumps(
        normalized, ensure_ascii=ensure_ascii, separators=(",", ":"), sort_keys=True
    )
    if escape_slashes:
        body = body.replace("/", "\\/")
    return hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_signature(payload: Any, secret: str, signature: str | None) -> bool:
    """Проверяет подпись HMAC-SHA256 в постоянном по времени сравнении."""
    if not signature or not secret:
        return False
    sig = str(signature).strip().strip('"').lower()
    if len(sig) != 64:
        return False
    normalized = _stringify(payload)
    for body in _json_candidates(normalized):
        digest = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(digest, sig):
            return True
    return False


# ------------------------------------------------------------------ уведомление

@dataclass
class Notification:
    kind: str                      # paid | failed | cancelled | info
    # order_id — наш номер заказа из webhook `order_num` (не внутренний ID Prodamus!)
    order_id: str | None = None
    prodamus_order_id: str | None = None  # внутренний ID платежа в Prodamus (webhook order_id)
    extra_order_id: str | None = None     # точный маркер `order:tg123-abcdef...` целиком
    tg_id: int | None = None              # только из явного поля tg_user_id, без угадывания по тексту
    amount: int | None = None
    order_sum: float | None = None        # sum (базовая сумма заказа, рубли у рублёвого тарифа)
    charged_amount: float | None = None   # currency_sum (фактически списано в валюте)
    charged_currency: str | None = None   # currency
    currency: str | None = None
    phone: str | None = None
    email: str | None = None
    is_subscription: bool = False
    is_renewal: bool = False
    status_text: str = ""
    raw: dict = field(default_factory=dict)
    # Поля рекуррентного цикла Prodamus (блок subscription)
    event: str = "info"              # paid | retry_failed | payment_failed | deactivation | finish | reactivation | auto_payment_reminder | info
    plan_id: str | None = None       # subscription.id (ID тарифа подписки)
    profile_id: str | None = None    # subscription.profile_id (ID профиля подписчика!)
    action_code: str = ""
    notification_code: str = ""
    sub_type: str = ""               # action | notification
    action_reason: str = ""
    error_code: str = ""
    last_attempt: str = ""           # yes | no
    active: str = ""
    active_manager: str = ""
    active_user: str = ""
    payment_num: int | None = None
    autopayment: str = ""
    payment_init: str = ""
    parent_order_id: str | None = None
    date_next_payment: datetime | None = None   # UTC (в исходнике время московское UTC+3)
    event_ts: datetime | None = None            # момент события в UTC (если передан date)

    @property
    def is_money_event(self) -> bool:
        return self.kind in {"paid", "failed"}

    @property
    def is_auto_debit(self) -> bool:
        """Повторное автоматическое списание (2-й и последующие платежи подписки)."""
        return (
            self.autopayment == "1"
            or self.payment_init == "auto"
            or (self.payment_num is not None and self.payment_num >= 2)
            or (self.action_code == "auto_payment" and self.kind == "paid" and not self.order_id)
        )


@dataclass
class SubscriptionResult:
    ok: bool
    message: str
    tried: str | None = None      # каким идентификатором пробовали
    remote: bool = True           # удалось ли реально достучаться до Prodamus


def _first_nonblank(*values: Any) -> Any:
    for value in values:
        if value is not None and str(value).strip() != "":
            return value
    return None


def _to_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(round(float(str(value).replace(" ", "").replace(",", "."))))
    except (ValueError, TypeError):
        return None


def _to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(str(value).replace(" ", "").replace("\u00a0", "").replace(",", "."))
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, TypeError):
        return None


def parse_prodamus_datetime(value: Any) -> datetime | None:
    """Даты в webhook подписки идут без таймзоны по Москве ('2020-08-25 12:30:37').

    Возвращает aware datetime в UTC. Строки с явным смещением ('...+03:00') тоже принимает.
    """
    if value in (None, "") or not isinstance(value, (str, datetime)):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=MOSCOW_TZ)
        return dt.astimezone(timezone.utc)
    text = value.strip()
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MOSCOW_TZ)
    return dt.astimezone(timezone.utc)


class ProdamusClient:
    """Клиент Prodamus: ссылки, подпись, разбор уведомлений, REST API подписок."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ---------------------------------------------------------------- ссылка

    def payment_url(
        self,
        tg_id: int,
        order_id: str,
        base_amount: int,
        discount: int = 0,
        currency: str | None = None,
        *,
        one_time: bool = False,
    ) -> str:
        """Формирует ссылку на платёжную форму (`do=pay`).

        Наш номер заказа передаётся в параметре `order_id` — по официальной схеме
        Prodamus вернёт его в webhook как `order_num`. В `customer_extra` ставим
        точный маркер `order:<локальный order_id>` (не просто Telegram ID).
        Недокументированный `tg_user_id` в ссылку не передаём (он документирован
        только для REST setActivity).
        """
        discount = max(0, min(discount, base_amount))
        currency = (currency or self.settings.currency or "rub").lower()
        foreign = currency != "rub"
        data: dict[str, Any] = {
            "do": "pay",
            "order_id": order_id,
            "customer_extra": f"order:{order_id}",
        }
        if foreign:
            data["currency"] = currency
        if self.settings.prodamus_sys:
            data["sys"] = self.settings.prodamus_sys
        if self.settings.prodamus_url_success:
            data["urlSuccess"] = self.settings.prodamus_url_success
        if self.settings.prodamus_url_return:
            data["urlReturn"] = self.settings.prodamus_url_return

        if self.settings.is_recurrent and not foreign and not one_time:
            # subscription задаёт сумму и интервал; products передаём для корзины/чека,
            # как проверено на живой форме «Общество тайн»
            data["subscription"] = str(self.settings.prodamus_subscription_id)
            if discount:
                data["discount_value"] = str(discount)
            data["products"] = [
                {
                    "name": self.settings.product_name,
                    "price": str(base_amount),
                    "quantity": "1",
                    "type": "service",
                }
            ]
        else:
            data["products"] = [
                {
                    "name": self.settings.product_name,
                    "price": str(base_amount - discount),
                    "quantity": "1",
                    "type": "service",
                }
            ]

        if self.settings.prodamus_sign_links:
            data["signature"] = sign_payload(data, self.settings.prodamus_secret)

        return self.settings.prodamus_form_url + "?" + urlencode(list(_flatten(data)))

    def foreign_payment_url(self, tg_id: int, order_id: str) -> str | None:
        """Постоянная ссылка Prodamus с конвертацией валюты (разовый платёж).

        Без параметра signature: на бессрочной ссылке форма проверяет подпись
        по собственной ссылке и отклоняет внешне пересчитанную.
        """
        base = self.settings.prodamus_foreign_url
        if not base:
            return None
        data: dict[str, Any] = {
            "order_id": order_id,
            "customer_extra": f"order:{order_id}",
        }
        if self.settings.prodamus_url_success:
            data["urlSuccess"] = self.settings.prodamus_url_success
        if self.settings.prodamus_url_return:
            data["urlReturn"] = self.settings.prodamus_url_return
        separator = "&" if "?" in base else "?"
        return base + separator + urlencode(list(_flatten(data)))

    # ---------------------------------------------------------- восстановление dict

    @staticmethod
    def _unflatten(data: dict) -> dict:
        """Восстанавливает вложенную структуру из ключей `products[0][name]`.

        Если одновременно пришли скаляр `subscription` и ключи `subscription[...]`,
        скаляр сохраняется в `id` и не затирает вложенный словарь.
        """
        root: dict[str, Any] = {}
        # Сначала обычные поля, затем вложенные (чтобы скаляр не затирал собранный dict)
        items = list(data.items())
        items.sort(key=lambda kv: 1 if "[" in str(kv[0]) else 0)
        for key, value in items:
            skey = str(key)
            if "[" not in skey:
                if isinstance(root.get(skey), dict):
                    root[skey].setdefault("id", value)
                else:
                    root[skey] = value
                continue
            parts = [p for p in re.split(r"\[|\]", skey) if p != ""]
            if not parts:
                continue
            node: Any = root
            for index, part in enumerate(parts):
                last = index == len(parts) - 1
                slot: Any = int(part) if part.isdigit() else part
                next_is_index = (not last) and parts[index + 1].isdigit()

                if last:
                    if isinstance(node, list) and isinstance(slot, int):
                        while len(node) <= slot:
                            node.append(None)
                        node[slot] = value
                    elif isinstance(node, dict):
                        node[slot] = value
                    break

                if isinstance(node, list):
                    if not isinstance(slot, int):
                        # неожиданный нечисловой индекс внутри списка — пропускаем
                        break
                    while len(node) <= slot:
                        node.append(None)
                    if not isinstance(node[slot], (dict, list)):
                        node[slot] = [] if next_is_index else {}
                    node = node[slot]
                elif isinstance(node, dict):
                    # если ранее попал скаляр (например subscription="4242"), перенесём его в id
                    existing = node.get(slot)
                    if not isinstance(existing, (dict, list)):
                        child: dict[str, Any] | list[Any] = [] if next_is_index else {}
                        if isinstance(existing, str) and existing and not isinstance(child, list):
                            child["id"] = existing  # type: ignore[index]
                        node[slot] = child
                    node = node[slot]
                else:
                    break
        # Убираем None-хвосты в списках, если индексы шли подряд — не трогаем, PHP JSON тоже так кодирует
        return root

    def unflatten(self, data: dict) -> dict:
        return self._unflatten(data)

    # -------------------------------------------------------------- проверка

    def _secrets(self) -> list[str]:
        secrets: list[str] = []
        for s in (self.settings.prodamus_webhook_secret, self.settings.prodamus_secret):
            if s and s not in secrets:
                secrets.append(s)
        return secrets

    def verify(self, payload: dict, signature: str | None) -> bool:
        if not signature:
            return False
        for secret in self._secrets():
            if verify_signature(payload, secret, signature):
                return True
            if verify_signature(payload, secret + "demo", signature):
                log.warning(
                    "Уведомление подписано ДЕМО-ключом Prodamus — доступ НЕ выдаём."
                )
        return False

    def _sign_variants(self, data: Any) -> list[bytes]:
        """Варианты сериализации JSON для сверки подписи (нормализация типов + PHP)."""
        variants: list[bytes] = []
        seen: set[bytes] = set()
        stringified = _stringify(data)
        for candidate in (data, stringified):
            for sort_keys in (True, False):
                for ensure_ascii in (False, True):
                    for escape_slashes in (False, True):
                        try:
                            text = json.dumps(
                                candidate,
                                ensure_ascii=ensure_ascii,
                                separators=(",", ":"),
                                sort_keys=sort_keys,
                            )
                        except (TypeError, ValueError):
                            continue
                        if escape_slashes:
                            text = text.replace("/", "\\/")
                        raw = text.encode("utf-8")
                        if raw not in seen:
                            seen.add(raw)
                            variants.append(raw)
        return variants

    def _hmac_matches(self, candidates: Iterable[bytes], signature: str | None) -> bool:
        if not signature:
            return False
        expected = str(signature).strip().strip('"').lower()
        if len(expected) != 64:
            return False
        for secret in self._secrets():
            key = secret.encode("utf-8")
            for candidate in candidates:
                digest = hmac.new(key, candidate, hashlib.sha256).hexdigest()
                if hmac.compare_digest(digest, expected):
                    return True
        return False

    def _candidate_payloads(self, form: dict) -> list[dict]:
        """Список словарей, за которые РЕАЛЬНО могла ставиться подпись.

        Никакой выборочной проверки части полей с подменой остальных снаружи:
        - либо подписан весь очищенный form (плоский или развёрнутый вложенный),
        - либо подписан объект `submit` ЦЕЛИКОМ, и тогда никаких противоречащих
          внешних полей (`order_num` и т.п.) рядом быть не должно.
        """
        clean_form = {k: v for k, v in form.items() if k not in SIGNATURE_KEYS}
        out: list[dict] = []
        outer_keys = {k for k in clean_form if k != "submit"}

        submit = clean_form.get("submit")
        submit_obj: dict | None = None
        if isinstance(submit, str) and submit.strip():
            try:
                parsed = json.loads(submit)
                if isinstance(parsed, dict):
                    submit_obj = parsed
            except (ValueError, TypeError):
                submit_obj = None
        elif isinstance(submit, dict):
            submit_obj = submit

        if submit_obj is not None:
            # Внешние поля должны дублировать (а не дополнять/подменять) submit
            if all(
                k in submit_obj and _stringify(submit_obj[k]) == _stringify(clean_form[k])
                for k in outer_keys
            ):
                out.append(submit_obj)

        nested = self._unflatten(clean_form)
        out.append(nested)
        if clean_form != nested:
            out.append(clean_form)
        # уникализируем, сохраняя порядок
        unique: list[dict] = []
        for c in out:
            if c not in unique:
                unique.append(c)
        return unique

    def verify_raw(self, raw_body: bytes, signature: str | None, data: dict) -> bool:
        """Проверка по сырому телу (если подпись стоит на строку тела) и по словарю."""
        if not signature:
            return False
        raw_candidates: list[bytes] = []
        if raw_body:
            raw_candidates.append(raw_body)
        for cand in self._candidate_payloads(data or {}):
            raw_candidates.extend(self._sign_variants(cand))
        return self._hmac_matches(raw_candidates, signature)

    def verify_request(self, form: dict, headers: dict, raw_body: bytes | None = None) -> bool:
        """Проверяет подпись webhook. `WEBHOOK_TOKEN` подпись НИКОГДА не заменяет."""
        return self.verified_payload(form, headers, raw_body) is not None

    def verified_payload(self, form: dict, headers: dict, raw_body: bytes | None = None) -> dict | None:
        """Возвращает именно тот словарь, который прошёл проверку подписи (или None)."""
        signature = _header(headers, "Sign") or form.get("signature") or form.get("sign")
        if not signature:
            return None
        for cand in self._candidate_payloads(form or {}):
            if cand and self._hmac_matches(self._sign_variants(cand), str(signature)):
                return cand
        # Запасной вариант: подписанное тело как сырой байт-поток
        if raw_body and self.verify_raw(raw_body, str(signature), {}):
            try:
                loaded = json.loads(raw_body.decode("utf-8"))
                if isinstance(loaded, dict):
                    clean_loaded = {k: v for k, v in loaded.items() if k not in SIGNATURE_KEYS}
                    for cand in self._candidate_payloads(clean_loaded):
                        if self._hmac_matches(self._sign_variants(cand), str(signature)):
                            return cand
                    return clean_loaded
            except Exception:  # noqa: BLE001
                # Не-JSON сырой HMAC нельзя превращать в непроверенные поля заказа:
                # доступ по нему мы выдавать не будем, только вернём пустой словарь
                # (webhook ответит 200 без действия лишь для явно неплатёжного raw-канала —
                # не используем это в вебхуке: возвращаем None ниже).
                return None
        return None

    # --------------------------------------------------------------- разбор

    def parse(self, data: dict) -> Notification:
        """Разбирает вебхук Prodamus (плоский form-urlencoded, multipart или JSON).

        Намеренно НЕ извлекает tg_id из произвольного текста `customer_extra` или
        префикса `tg...` в `order_num`: доверяем только:
          1) точному совпадению `order_num` (наш номер заказа) с записью в orders;
          2) точному маркеру всей строки `customer_extra` вида `order:tg...-12hex`;
          3) полю `tg_user_id` (сверяется с заказами/не создаёт двусмысленности);
          4) `subscription.profile_id` профиля подписки, привязанному к участнику;
          5) подтверждённому телефону/e-mail (или явному claim пользователем).
        """
        flat = self._unflatten(data or {})
        sub_raw = flat.get("subscription")
        sub: dict[str, Any] = sub_raw if isinstance(sub_raw, dict) else {}

        payment_status = str(_first_nonblank(flat.get("payment_status"), flat.get("status")) or "").strip().lower()
        sub_status = str(_first_nonblank(flat.get("subscription_status"), flat.get("subscription_state")) or "").strip().lower()
        description = str(
            _first_nonblank(
                flat.get("payment_status_description"),
                flat.get("status_description"),
                flat.get("description"),
                sub.get("error") if sub else None,
                flat.get("error") if not isinstance(flat.get("error"), dict) else None,
            )
            or ""
        )

        action_code = str(_first_nonblank(sub.get("action_code"), flat.get("action_code")) or "").strip().lower()
        notification_code = str(_first_nonblank(sub.get("notification_code"), flat.get("notification_code")) or "").strip().lower()
        sub_type = str(_first_nonblank(sub.get("type"), flat.get("type") if action_code or notification_code else None) or "").strip().lower()
        action_reason = str(_first_nonblank(sub.get("action_reason"), flat.get("action_reason")) or "").strip().lower()
        error_code = str(_first_nonblank(sub.get("error_code"), flat.get("error_code")) or "").strip()
        last_attempt = str(_first_nonblank(sub.get("last_attempt"), flat.get("last_attempt")) or "").strip().lower()
        active_flag = str(_first_nonblank(sub.get("active"), flat.get("active")) or "").strip().lower()
        active_user = str(_first_nonblank(sub.get("active_user"), flat.get("active_user")) or "").strip()
        active_manager = str(_first_nonblank(sub.get("active_manager"), flat.get("active_manager")) or "").strip()
        payment_init = str(flat.get("payment_init") or "").strip().lower()

        profile_raw = _first_nonblank(sub.get("profile_id"), flat.get("profile_id"))
        profile_id = str(profile_raw).strip() if profile_raw is not None else None

        plan_raw = sub.get("id") if sub else None
        if plan_raw in (None, "") and not isinstance(sub_raw, dict):
            plan_raw = _first_nonblank(sub_raw, flat.get("subscription_id"))
        plan_id = str(plan_raw).strip() if plan_raw not in (None, "") else None
        is_subscription = bool(sub) or bool(plan_id)

        payment_num = _to_int(_first_nonblank(sub.get("payment_num"), flat.get("payment_num")))
        autopayment = str(_first_nonblank(sub.get("autopayment"), flat.get("autopayment")) or "").strip()

        prodamus_raw = flat.get("order_id")
        prodamus_order_id = str(prodamus_raw) if prodamus_raw not in (None, "") else None
        merchant_raw = flat.get("order_num")
        merchant_order_num = str(merchant_raw) if merchant_raw not in (None, "") else None
        order_id = merchant_order_num

        extra = str(_first_nonblank(flat.get("customer_extra"), flat.get("customer_note")) or "").strip()
        marker = ORDER_MARKER_RE.fullmatch(extra)
        extra_order_id = marker.group(1) if marker else None

        parent_raw = flat.get("parent_order_id")
        parent_order_id = str(parent_raw) if parent_raw not in (None, "") else None

        tg_id: int | None = None
        raw_tg_id = flat.get("tg_user_id")
        if raw_tg_id is not None and str(raw_tg_id).strip().isdigit():
            candidate = int(str(raw_tg_id).strip())
            if candidate > 0:
                tg_id = candidate

        order_sum = _to_float(
            _first_nonblank(flat.get("sum"), flat.get("order_sum"), flat.get("payment_sum"), sub.get("cost"), sub.get("price") if sub else None)
        )
        if order_sum is None and isinstance(flat.get("products"), list) and flat["products"]:
            first_prod = flat["products"][0]
            if isinstance(first_prod, dict):
                order_sum = _to_float(first_prod.get("price"))
        if order_sum is None:
            order_sum = _to_float(flat.get("products[0][price]"))
        amount = int(round(order_sum)) if order_sum is not None else None

        charged_amount = _to_float(flat.get("currency_sum"))
        currency_raw = _first_nonblank(flat.get("currency"), flat.get("currency_code"))
        charged_currency = str(currency_raw).strip().lower() if currency_raw not in (None, "") else None

        next_payment_dt = parse_prodamus_datetime(_first_nonblank(sub.get("date_next_payment"), flat.get("date_next_payment")))
        event_ts = parse_prodamus_datetime(_first_nonblank(flat.get("date"), sub.get("payment_date"), flat.get("payment_date")))

        # Классификация события: отдельно различаем «деньги пришли», «списание
        # временно не прошло, Prodamus будет повторять», «окончательная неудача/
        # отключение», «добровольная отмена», «завершение», «предупреждение о списании».
        kind = "info"
        event = "info"
        is_auto_reminder = notification_code == "auto_payment_reminder"

        if is_auto_reminder:
            kind, event = "info", "auto_payment_reminder"
        elif payment_status in PAID_STATUSES:
            kind, event = "paid", "paid"
        elif action_code == "reactivation":
            kind, event = "info", "reactivation"
        elif action_code == "finish":
            kind, event = "cancelled", "finish"
        elif action_code == "deactivation" or sub_status == "deactivated":
            # отписка пользователя/менеджера либо исчерпаны попытки списания
            kind, event = "cancelled", "deactivation"
        elif action_code == "auto_payment" and sub_type != "notification":
            if error_code or payment_status in FAILED_STATUSES:
                # нештатный вариант с полем ошибки внутри action_code
                kind = "info"
                event = "retry_failed"
            else:
                # ШТАТНЫЙ официальный вебхук успешного автосписания:
                # subscription.action_code='auto_payment', payment_status отсутствует!
                kind, event = "paid", "paid"
        elif notification_code == "auto_payment" or sub_type == "notification":
            if notification_code and notification_code != "auto_payment":
                kind, event = "info", "info"
            elif error_code or payment_status in FAILED_STATUSES:
                # Уведомление о неудачной попытке автосписания (ошибка внутри subscription!)
                kind, event = "info", "retry_failed"
            elif notification_code == "auto_payment":
                # Успешное автосписание на подписной URL уведомлений
                kind, event = "paid", "paid"
            else:
                kind, event = "info", "info"
        elif payment_status in FAILED_STATUSES or sub_status in FAILED_STATUSES or "недостаточно средств" in description.lower():
            kind, event = "failed", "payment_failed"
        elif sub_status in CANCELLED_STATUSES:
            kind, event = "cancelled", "finish" if sub_status in {"finished", "expired"} else "deactivation"
        elif active_flag in {"0", "false"} and sub:
            kind, event = "cancelled", "deactivation"

        is_auto_recur = (
            autopayment == "1"
            or payment_init == "auto"
            or (payment_num is not None and payment_num >= 2)
            or (action_code == "auto_payment" and kind == "paid")
        )
        is_renewal = is_auto_recur or bool(parent_order_id)

        note = Notification(
            kind=kind,
            order_id=order_id,
            prodamus_order_id=prodamus_order_id,
            extra_order_id=extra_order_id,
            tg_id=tg_id,
            amount=amount,
            order_sum=order_sum,
            charged_amount=charged_amount,
            charged_currency=charged_currency,
            currency=charged_currency,
            phone=_first_nonblank(flat.get("customer_phone")),
            email=_first_nonblank(flat.get("customer_email")),
            is_subscription=is_subscription,
            is_renewal=is_renewal,
            status_text=description or payment_status or sub_status,
            raw=flat,
            event=event,
            plan_id=plan_id,
            profile_id=profile_id,
            action_code=action_code,
            notification_code=notification_code,
            sub_type=sub_type,
            action_reason=action_reason,
            error_code=error_code,
            last_attempt=last_attempt,
            active=active_flag,
            active_manager=active_manager,
            active_user=active_user,
            payment_num=payment_num,
            autopayment=autopayment,
            payment_init=payment_init,
            parent_order_id=parent_order_id,
            date_next_payment=next_payment_dt,
            event_ts=event_ts,
        )
        # переносим признак «это точно автосписание подписки» внутрь is_auto_debit через поля
        return note

    # ------------------------------------------------------------- REST API

    def rest_url(self, method: str) -> str:
        return f"{self.settings.prodamus_form_url.rstrip('/')}/rest/{method}/"

    async def set_subscription_activity(
        self,
        *,
        active: bool,
        as_manager: bool = False,
        tg_user_id: int | None = None,
        phone: str | None = None,
        email: str | None = None,
        profile: str | None = None,
        subscription_id: int | str | None = None,
        timeout: int = 15,
    ) -> SubscriptionResult:
        """Включает/выключает подписку через официальный REST `POST /rest/setActivity/`.

        Документированные параметры (один из идентификаторов клиента):
        profile (ID профиля подписчика `subscription.profile_id`) / tg_user_id /
        customer_phone / customer_email; subscription — ID тарифа подписки.
        Важно из документации Prodamus: после деактивации от лица пользователя
        (`active_user=0`) повторная активация через API НЕВОЗМОЖНА — человек может
        только оформить новую подписку. Менеджерская (`active_manager=0`) возвратна.
        """
        plan = subscription_id if subscription_id is not None else self.settings.prodamus_subscription_id
        if plan is None:
            return SubscriptionResult(
                ok=False,
                message="Подписка не настроена (нет PRODAMUS_SUBSCRIPTION_ID)",
                remote=False,
            )

        attempts: list[tuple[str, dict]] = []
        if profile:
            attempts.append((f"profile={profile}", {"profile": str(profile)}))
        if tg_user_id and int(tg_user_id) > 0:
            attempts.append((f"tg_user_id={tg_user_id}", {"tg_user_id": str(tg_user_id)}))
        if phone:
            attempts.append((f"customer_phone={phone}", {"customer_phone": phone}))
        if email:
            attempts.append((f"customer_email={email}", {"customer_email": email}))
        if not attempts:
            return SubscriptionResult(ok=False, message="Нет идентификатора клиента", remote=False)

        last_error = "неизвестная ошибка"
        for label, identifier in attempts:
            data: dict[str, Any] = {
                "subscription": str(plan),
                **identifier,
                "active_manager" if as_manager else "active_user": "1" if active else "0",
            }
            data["signature"] = sign_payload(data, self.settings.prodamus_secret)
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as session:
                    async with session.post(self.rest_url("setActivity"), data=data) as response:
                        body = (await response.text()).strip()
                if response.status == 200 and "success" in body.lower():
                    return SubscriptionResult(ok=True, message=body, tried=label)
                last_error = f"HTTP {response.status}: {body[:200]}"
                log.warning("setActivity (%s) вернул: %s", label, last_error)
            except Exception as exc:  # noqa: BLE001 — сеть может быть недоступна
                last_error = f"{type(exc).__name__}: {exc}"
                log.warning("setActivity (%s) не удался: %s", label, last_error)

        return SubscriptionResult(ok=False, message=last_error, tried=attempts[-1][0])


def _header(headers: dict, name: str) -> str | None:
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            return str(value)
    return None


def _flatten(data: dict, parent: str | None = None) -> Iterable[tuple[str, str]]:
    """PHP-подобное преобразование вложенного dict в пары для query string."""
    for key, value in data.items():
        full = f"{parent}[{key}]" if parent else str(key)
        if isinstance(value, dict):
            yield from _flatten(value, full)
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                indexed = f"{full}[{index}]"
                if isinstance(item, dict):
                    yield from _flatten(item, indexed)
                else:
                    yield indexed, "" if item is None else str(item)
        else:
            yield full, "" if value is None else str(value)


__all__ = [
    "ProdamusClient",
    "Notification",
    "SubscriptionResult",
    "sign_payload",
    "verify_signature",
    "parse_prodamus_datetime",
    "PAID_STATUSES",
    "FAILED_STATUSES",
]
