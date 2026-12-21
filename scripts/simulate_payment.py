#!/usr/bin/env python3
"""Локальная проверка вебхука Prodamus без реальных денег (подписывает уведомление нашим ключом).

Скрипт отправляет POST прямо на адрес вашего бота (`WEBHOOK_PATH`), в формате как настоящий Prodamus:
`multipart/form-data` + заголовок `Sign` (HMAC-SHA256 от JSON с секретным ключом `PRODAMUS_SECRET`).

ВАЖНО — почему нужен номер нашего заказа (`order_num`):
В боевых вебхуках бот НЕ выдаёт доступ просто по вписанному числу `tg_user_id` (без заказа).
Бот ищет владельца по нашему локальному номеру заказа в `order_num` (таблица `orders`), либо по
уже привязанному `subscription[profile_id]` (для автосписаний), либо по подтверждённому контакту.
Поэтому сначала пользователь должен нажать в боте «Вступить» (в базе появится заказ со статусом
`pending` и номером `tg12345-abcdef123456`), а скрипт найдёт этот заказ в локальном файле SQLite
и отправит за него «оплату».

Примеры (запускать на той же машине/в том же контейнере, где лежит база бота, или передайте --order-id):
    # 1. Первый платёж по последнему заказу пользователя tg 123456789 из локальной БД:
    python scripts/simulate_payment.py --tg-id 123456789

    # 2. Явный номер заказа (смотреть в таблице orders или передать вручную):
    python scripts/simulate_payment.py --tg-id 123456789 --order-id tg123456789-abc123def456

    # 3. Симуляция автосписания Prodamus БЕЗ order_num (человек ищется по привязанному profile_id):
    python scripts/simulate_payment.py --tg-id 123456789 --auto

    # 4. Неуспешная попытка оплаты (отказ банка на форме, без рекуррента):
    python scripts/simulate_payment.py --tg-id 123456789 --status fail

Повторный запуск с тем же `--prodamus-id` проверит защиту от дублей (бот ответит `200`, но второй
раз дни НЕ продлит и повторное письмо «Поздравляем!» не отправит).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from bot.prodamus import sign_payload  # noqa: E402

load_dotenv(ROOT / ".env")

MOSCOW = timezone(timedelta(hours=3))


def default_db_path() -> Path:
    env_path = (os.getenv("DB_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    data_dir = (os.getenv("DATA_DIR") or "data").strip()
    candidates = [Path(data_dir) / "club.db", Path("data") / "club.db", Path("/app/data/club.db")]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


def _connect_ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def find_local_order(db_path: Path, tg_id: int, explicit_order_id: str | None) -> dict | None:
    conn = _connect_ro(db_path)
    if conn is None:
        return None
    try:
        if explicit_order_id:
            row = conn.execute(
                "SELECT order_id, tg_id, amount, is_recurring, status FROM orders WHERE order_id = ?",
                (explicit_order_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT order_id, tg_id, amount, is_recurring, status FROM orders WHERE tg_id = ? ORDER BY created_at DESC LIMIT 1",
                (tg_id,),
            ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def find_user_profile_id(db_path: Path, tg_id: int) -> str | None:
    conn = _connect_ro(db_path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT prodamus_profile_id, prodamus_subscription_id FROM users WHERE tg_id = ?",
            (tg_id,),
        ).fetchone()
        if row is None:
            return None
        return (str(row["prodamus_profile_id"]).strip() if row["prodamus_profile_id"] else None) or None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


async def main() -> int:
    parser = argparse.ArgumentParser(description="Локальная симуляция подписанного вебхука Prodamus")
    parser.add_argument("--tg-id", type=int, required=True, help="Telegram ID участника (для поиска заказа/профиля)")
    parser.add_argument("--amount", type=int, default=None, help="Сумма платежа в рублях (по умолчанию сумма заказа или 790)")
    parser.add_argument("--status", choices=["success", "fail"], default="success")
    parser.add_argument(
        "--order-id",
        default=None,
        help="НАШ номер заказа из бота (вернётся Prodamus в поле order_num). По умолчанию берётся последний заказ tg-id из БД.",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Симулировать автосписание Prodamus (payment_init=auto, без order_num — поиск по subscription[profile_id]).",
    )
    parser.add_argument("--profile-id", default=None, help="Явный subscription.profile_id для режима --auto (иначе из users).")
    parser.add_argument("--payment-num", type=int, default=2, help="Номер платежа подписки для --auto (по умолчанию 2).")
    parser.add_argument(
        "--prodamus-id",
        default=None,
        help="Внутренний числовой ID платежа Prodamus для поля order_id (по умолчанию случайный). Задайте вручную для теста дублей!",
    )
    parser.add_argument("--phone", default=None, help="Телефон плательщика для поля customer_phone (необязательно)")
    parser.add_argument("--url", default=None, help="URL вебхука бота (по умолчанию локальный http://127.0.0.1:<PORT>/prodamus/webhook)")
    parser.add_argument("--secret", default=os.getenv("PRODAMUS_SECRET"), help="PRODAMUS_SECRET этой среды")
    args = parser.parse_args()

    secret = (args.secret or "").strip()
    if not secret:
        print("Нужен PRODAMUS_SECRET (в .env или флагом --secret) — без него сервер вернёт 403.")
        return 2

    port = os.getenv("PORT") or os.getenv("WEBHOOK_PORT") or "3000"
    path = os.getenv("WEBHOOK_PATH") or "/prodamus/webhook"
    url = args.url or f"http://127.0.0.1:{port}{path}"
    db_path = default_db_path()
    plan_id = (os.getenv("PRODAMUS_SUBSCRIPTION_ID") or "3135187").strip()

    prodamus_payment_id = (args.prodamus_id or "").strip() or str(500_000_000 + random.randint(10_000, 9_999_999))
    flat_fields: dict[str, str] = {}
    nested: dict[str, object]

    if args.auto:
        profile_id = (args.profile_id or find_user_profile_id(db_path, args.tg_id) or "").strip()
        if not profile_id:
            print(
                f"❌ Для пользователя tg_id={args.tg_id} не найден привязанный prodamus_profile_id в {db_path}.\n"
                "Автосписание без номера заказа бот откажется присваивать неизвестному профилю!\n"
                "Передайте --profile-id <ID из вебхука подписки> или сначала смоделируйте первый платёж по заказу."
            )
            return 3
        next_pay_msk = (datetime.now(MOSCOW) + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        sub_block = {
            "id": plan_id,
            "profile_id": profile_id,
            "payment_num": str(args.payment_num),
            "autopayment": "1",
            "active": "1",
            "active_user": "1",
            "active_manager": "1",
            "date_next_payment": next_pay_msk,
        }
        payment_status = "success" if args.status == "success" else "fail"
        nested = {
            "order_id": prodamus_payment_id,
            "payment_status": payment_status,
            "payment_status_description": "Автосписание: оплачено" if args.status == "success" else "Автосписание: отказ банка",
            "sum": f"{args.amount or 790}.00",
            "currency": "rub",
            "payment_init": "auto",
            "subscription": sub_block,
        }
        if args.phone:
            nested["customer_phone"] = args.phone
    else:
        order = find_local_order(db_path, args.tg_id, args.order_id)
        if order is None and args.order_id:
            print(
                f"ℹ️ Заказ «{args.order_id}» локально в {db_path} не найден — отправляю указанный вами order_num как есть.\n"
                "Сервер сам проверит, что такой заказ есть в его базе (иначе пришлёт админу уведомление о непривязанном заказе и доступ наугад НЕ выдаст)."
            )
        if order is None and not args.order_id:
            print(
                f"❌ В базе {db_path} нет ни одного заказа для tg_id={args.tg_id}.\n"
                "Как подготовить настоящий заказ: напишите боту с этого аккаунта /start → «Вступить»\n"
                "(бот создаст заказ в таблице orders со ссылкой prostranstvosimvolov.payform.ru и номером вида tg123-abcdef123456),\n"
                "но оплачивать ссылку НЕ нужно — вернитесь сюда и запустите скрипт ещё раз.\n"
                "Либо передайте явный номер заказа флагом --order-id tg..."
            )
            return 3
        if order is not None and int(order["tg_id"]) != args.tg_id:
            print(
                f"❌ Заказ {order['order_id']} принадлежит другому пользователю (tg_id={order['tg_id']}, а не {args.tg_id}).\n"
                "Оплата чужого заказа не будет зачислена указанному вами --tg-id."
            )
            return 3
        local_oid = str(order["order_id"]) if order is not None else str(args.order_id)
        amount = args.amount or (int(order["amount"]) if order is not None else int(os.getenv("PRICE") or 790))
        payment_status = "success" if args.status == "success" else "fail"
        desc = "Оплачено" if args.status == "success" else "Отказ банка (недостаточно средств)"
        nested = {
            "order_id": prodamus_payment_id,
            "order_num": local_oid,
            "customer_extra": f"order:{local_oid}",
            "payment_status": payment_status,
            "payment_status_description": desc,
            "sum": f"{amount}.00",
            "currency": "rub",
            "payment_init": "manual",
        }
        is_rec_order = (int(order.get("is_recurring") or 0) == 1) if order is not None else bool(plan_id)
        if is_rec_order and plan_id:
            sub_block = {"id": plan_id}
            nested["subscription"] = sub_block
        if args.phone:
            nested["customer_phone"] = args.phone

    # Плоские поля для тела multipart/form-data (как присылает настоящий Prodamus)
    flat_fields = {"order_id": str(nested["order_id"])}
    for k, v in nested.items():
        if k == "order_id":
            continue
        if isinstance(v, dict):
            for sk, sv in v.items():
                flat_fields[f"{k}[{sk}]"] = str(sv)
        else:
            flat_fields[k] = str(v)

    signature = sign_payload(nested, secret)
    form_data = aiohttp.FormData(default_to_multipart=True)
    for k, v in flat_fields.items():
        form_data.add_field(k, v)

    print(f"POST {url}  (multipart/form-data)")
    print(f"Поля: {flat_fields}")
    print("Режим: автосписание (без order_num)" if args.auto else f"Режим: заказ {flat_fields.get('order_num')}")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=form_data, headers={"Sign": signature}) as response:
                body = await response.text()
                print(f"\nHTTP {response.status}: {body}")
                if response.status != 200:
                    hint = {
                        403: "403 — сервер отклонил подпись (проверьте, что PRODAMUS_SECRET в скрипте совпадает с ключом на сервере и ключ боевой, не demo) или неверный WEBHOOK_TOKEN в --url.",
                        400: "400 — серверу не удалось разобрать тело вебхука.",
                        500: "500 — ошибка записи в базу на стороне бота (Prodamus в бою повторил бы доставку). Смотрите логи бота.",
                    }.get(response.status, "Сервер вернул ошибку — смотрите логи бота.")
                    print("\nПодсказка: " + hint)
                    return 1
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        print(f"\n❌ Не удалось подключиться к {url}: {type(exc).__name__}: {exc}")
        print("Убедитесь, что бот запущен (`python main.py` или контейнер запущен) и `--url` верный.")
        return 1

    if args.status == "fail":
        print("\nСервер принял вебхук (200). Это НЕУСПЕШНАЯ оплата — доступ не должен был открыться (проверьте лог бота).")
    elif args.auto:
        print(
            "\nСервер принял вебхук (200). Дальше два варианта:\n"
            "  • profile_id привязан в users к этому человеку -> бот засчитал автосписание, обновил срок по date_next_payment и поставил prodamus_active=1.\n"
            "  • profile_id НИКОМУ в базе не присвоен -> доступ НЕ выдан наугад; платёж лежит в «непривязанных» (/pending), админу ушла карточка.\n"
            "    Платёж зачислится сам, когда этот profile_id привяжется к участнику и бот перезапустится (replay при старте)."
        )
    else:
        print("\nСервер принял вебхук (200). Если этот номер заказа/платежа ещё не учитывался, бот выдал доступ и прислал ссылки.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
