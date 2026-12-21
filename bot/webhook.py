"""HTTP-приёмник вебхуков Prodamus (aiohttp).

Принципы безопасности (по официальной документации Prodamus):
  * Prodamus повторяет отправку уведомления, пока не получит строго HTTP 200.
  * Подпись проверяется HMAC по ключу формы; `?token=` в адресе — только
    дополнительный фильтр адреса и НИКОГДА не заменяет подпись.
  * Неверная подпись (или неверный token, если задан) -> HTTP 403, доступ НЕ выдаём
    и админов предупреждаем.
  * Обработка выполняется СИНХРОННО ДО ответа: сбой БД/обработки -> HTTP 500
    (чтобы Prodamus повторил доставку позже), а не 200 с потерянной оплатой.
  * Формат тела: application/x-www-form-urlencoded, application/json и
    multipart/form-data (именно multipart штатно шлёт Prodamus для подписок!).
"""

from __future__ import annotations

import html
import json
import logging
import secrets
from urllib.parse import parse_qs

from aiohttp import web

from .app import App

log = logging.getLogger(__name__)


def create_webhook_app(app: App) -> web.Application:
    settings = app.settings

    async def health(request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "bot": "obshchestvo-tayn"})

    async def webhook(request: web.Request) -> web.Response:
        headers = dict(request.headers)
        content_type = (request.content_type or "").lower()

        # Необязательный секретный параметр URL: дополняет подпись, никогда её не заменяет
        expected_token = settings.webhook_token
        if expected_token:
            provided = request.query.get("token") or request.headers.get("X-Webhook-Token") or ""
            if not secrets.compare_digest(str(provided), str(expected_token)):
                log.warning("Вебхук отклонён: неверный token URL (IP %s)", request.remote)
                return web.Response(status=403, text="forbidden")

        # Читаем тело по типу контента
        data: dict = {}
        raw = b""
        multipart = "multipart" in content_type
        try:
            if multipart or "form-urlencoded" in content_type or not content_type:
                if multipart:
                    post = await request.post()
                    # Для повторяющихся простых ключей берём первое значение (как PHP)
                    data = {}
                    for k in post.keys():
                        if k not in data:
                            val = post[k]
                            data[k] = val if isinstance(val, str) else str(val)
                else:
                    raw = await request.read()
                    parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
                    data = {k: vals[0] for k, vals in parsed.items() if vals}
                    # Иногда Prodamus кладёт весь JSON в поле submit — оставляем как есть для подписи
            elif "json" in content_type:
                raw = await request.read()
                loaded = json.loads(raw.decode("utf-8", "replace")) if raw else {}
                if isinstance(loaded, dict):
                    data = {str(k): v for k, v in loaded.items()}
            else:
                raw = await request.read()
                text_body = raw.decode("utf-8", "replace")
                if text_body.strip().startswith("{"):
                    loaded = json.loads(text_body)
                    if isinstance(loaded, dict):
                        data = {str(k): v for k, v in loaded.items()}
                else:
                    parsed = parse_qs(text_body, keep_blank_values=True)
                    data = {k: vals[0] for k, vals in parsed.items() if vals}
        except Exception as exc:  # noqa: BLE001
            log.warning("Ошибка чтения тела вебхука (%s): %s", content_type, exc)
            return web.Response(status=400, text="bad request")

        if not data:
            log.warning("Вебхук с пустым/неразобранным телом (content-type=%s)", content_type)
            return web.Response(status=400, text="empty body")

        # --- Проверка HMAC-подписи (обязательна ВСЕГДА) ---
        headers_ci = {k.lower(): v for k, v in headers.items()}
        headers_for_verify = {"Sign": headers_ci.get("sign", "")}
        signature = (
            headers_ci.get("sign")
            or data.get("signature")
            or data.get("sign")
            or ""
        )
        if not headers_for_verify["Sign"] and signature:
            headers_for_verify["Sign"] = str(signature)

        verified = app.prodamus.verified_payload(
            data, headers_for_verify, b"" if multipart else raw
        )

        if verified is None:
            log.error(
                "Вебхук с НЕверной подписью! IP=%s, content-type=%s, тело=%s",
                request.remote,
                content_type,
                raw[:1000].decode("utf-8", "replace") if raw else repr(data)[:1000],
            )
            # Предупреждаем админов БЕЗ кнопки выдачи по непроверенному номеру заказа
            safe_order = html.escape(str(data.get("order_num") or data.get("order_id") or "—")[:80])
            safe_sum = html.escape(str(data.get("sum") or "—")[:40])
            text = (
                "⚠️ <b>Платёж пришёл, но подпись не сошлась</b>\n\n"
                f"Заказ (непроверено): <code>{safe_order}</code>\n"
                f"Сумма (непроверено): {safe_sum}\n\n"
                "Доступ автоматически НЕ открыт и вебхук возвращён с ошибкой 403. "
                "Проверьте ключ формы в Prodamus («Секретный ключ») и в настройках бота."
            )
            for admin_id in settings.all_admin_ids:
                try:
                    await app.bot.send_message(admin_id, text)
                except Exception:  # noqa: BLE001
                    log.warning("Не удалось отправить админу %s предупреждение о подписи", admin_id)
            return web.Response(status=403, text="invalid signature")

        # --- Обрабатываем СИНХРОННО и отвечаем строго по результату ---
        try:
            result = await app.payments.handle(verified)
        except Exception as exc:  # noqa: BLE001
            log.exception("Ошибка обработки подписанного вебхука Prodamus: %s", exc)
            try:
                await app.access.notify_admins(
                    "⚠️ <b>Ошибка обработки вебхука оплаты</b> (ответ 500, Prodamus повторит)\n\n"
                    f"<code>{html.escape(str(exc)[:300])}</code>"
                )
            except Exception:  # noqa: BLE001
                pass
            return web.Response(status=500, text="internal error")

        log.info("Вебхук Prodamus обработан: %s", result)
        # Prodamus ожидает строго HTTP 200, чтобы считать доставку успешной
        return web.Response(status=200, text="success")

    async def webhook_probe(request: web.Request) -> web.Response:
        return web.Response(
            status=200,
            text="Prodamus webhook endpoint is alive. Use POST for notifications.",
        )

    async def checkout_redirect(request: web.Request) -> web.Response:
        """Переход на форму оплаты с одним напоминанием ждать вебхук (не доступ!)."""
        import asyncio

        from . import texts  # noqa: F401

        token = request.match_info.get("token") or ""
        order = await app.db.get_order_by_checkout_token(token)
        if order is None or order.get("status") == "paid":
            return web.Response(status=404, text="Ссылка не найдена или заказ уже оплачен")
        target = order.get("checkout_url")
        if not target or not str(target).startswith("https://"):
            return web.Response(status=404, text="Ссылка оплаты не настроена")
        # Заранее захватываем право на единственное уведомление (защита от 5 параллельных кликов)
        should_notify = await app.db.claim_checkout_notice(token)
        if should_notify and int(order["tg_id"]) > 0:
            tg_id = int(order["tg_id"])

            async def _notify() -> None:
                try:
                    await app.access._safe_send(tg_id, texts.CHECKOUT_NOTICE)
                except Exception:  # noqa: BLE001
                    log.info("Подсказка при переходе к оплате не доставлена (%s)", tg_id)

            asyncio.create_task(_notify())
        return web.Response(
            status=302,
            headers={
                "Location": str(target),
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def checkout_head(request: web.Request) -> web.Response:
        return web.Response(status=405)

    async def on_startup(application: web.Application) -> None:
        log.info("Вебхук Prodamus слушает %s", settings.webhook_path)

    application = web.Application()
    application.router.add_get("/health", health)
    application.router.add_get(settings.webhook_path, webhook_probe)
    application.router.add_post(settings.webhook_path, webhook)
    application.router.add_route("GET", "/checkout/{token}", checkout_redirect)
    application.router.add_route("HEAD", "/checkout/{token}", checkout_head)
    application.on_startup.append(on_startup)
    return application


__all__ = ["create_webhook_app"]
