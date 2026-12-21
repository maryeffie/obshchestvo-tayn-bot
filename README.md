# Бот клуба «Общество тайн» (Telegram + Prodamus)

Закрытый клуб с подпиской на месяц через платёжную форму **Prodamus** и управлением доступом в закрытый канал и чат.

- Бот в Telegram: **@society_secrets_bot**
- Платёжная форма: **`https://prostranstvosimvolov.payform.ru/`** (боевой URL — без демо, без `demo.payform.ru`!)
- Подписной тариф на 30 дней по умолчанию: **`PRODAMUS_SUBSCRIPTION_ID=3135187`** (`790 ₽ / 30 дней`)
- Хостинг по умолчанию: **Bothost** (`main.py`, постоянные данные в `/app/data`, порт `PORT` из панели, по умолчанию `3000`)

## Главная документация (на русском)

| Файл | Что внутри |
| --- | --- |
| **[ПУБЛИКАЦИЯ-НА-BOTHOST.md](ПУБЛИКАЦИЯ-НА-BOTHOST.md)** | Пошаговая инструкция по Bothost: точка входа (`main.py` / `bothost.json` / галочка Dockerfile), порт `PORT` и `0.0.0.0`, домен и переменные окружения, **ОБА** адреса URL-оповещений в Prodamus, проверка `/version`. |
| **[ПАМЯТКА-ПО-ОПЛАТАМ-И-ПОДПИСКАМ.md](ПАМЯТКА-ПО-ОПЛАТАМ-И-ПОДПИСКАМ.md)** | Понятным языком для владельца: почему выходила ошибка «Для вашего профиля данная подписка уже активирована», кто получает напоминания и кого бот никогда не выкинет, ручная переотправка вебхука (🗘) в Prodamus, админ-команды и честные ограничения Telegram. |
| **[`.env.example`](.env.example)** | Готовый шаблон всех переменных окружения с реальными боевыми значениями и комментариями. |

---

## Быстрый старт (тесты и локальный запуск)

Требуется **Python 3.11+**.

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest -q -p no:cacheprovider
```

Все автотесты лежат в папке **`tests/`**, конфигурация — в `pytest.ini` (`testpaths = tests`), путь к пакету `bot/` настраивается в корневом `conftest.py`.
В **корне репозитория намеренно нет** файлов `app.py`, `bot.py`, `db.py`, `payments.py`, `webhook.py` и `test_*.py` — чтобы хостинг (Bothost или другой) при автопоиске точки входа никогда не запустил случайный файл-модуль вместо настоящего бота.

### Точки входа

- **`main.py`** — главный файл для Bothost и `Dockerfile`. Импортирует и запускает `main()` из `run.py`.
- **`run.py`** — собирает `App` (`bot/app.py`), роутеры, планировщик задач, HTTP-сервер вебхуков Prodamus на `WEBHOOK_HOST`:`PORT` (по умолчанию `0.0.0.0:3000`) и Telegram long polling. До старта планировщика выполняет повторную обработку неприменённых платежей (`replay_unapplied_payments`).
- **`bot/app.py`** — сборка зависимостей (`Database`, `Bot`, `ProdamusClient`, `AccessService`, `PaymentProcessor`, `SubscriptionService`, `ScheduledTasks`). Это **не** точка входа.

### Запуск вручную с `.env`

```bash
cp .env.example .env
# В .env раскомментировать и заполнить BOT_TOKEN (токен от @BotFather), заполнить
# ADMIN_IDS, CHANNEL_ID, CHAT_ID, PRODAMUS_SECRET, PUBLIC_BASE_URL (для приёма вебхуков из интернета).
python main.py
```

Проверка настроек и формы Prodamus без списания денег:

```bash
python scripts/check_setup.py
python scripts/check_prodamus.py --price 1   # только проверяет, что Prodamus принимает подпись формы (HTTP 200, не 400)
# Перед simulate_payment.py пользователь должен создать заказ в боте (кнопка «Вступить») — скрипт возьмёт его из БД.
# Скрипт шлёт настоящий подписанный multipart-вебхук на путь WEBHOOK_PATH (или укажите свой --url и --secret):
python scripts/simulate_payment.py --tg-id 123456789
python scripts/simulate_payment.py --tg-id 123456789 --auto  # имитация автосписания по привязанному profile_id
```

---

## Структура проекта

```text
main.py                  # точка входа (вызывает run.main)
run.py                   # запуск бота, вебхука, планировщика, startup-восстановление
bothost.json             # конфигурация сборки Bothost (main = main.py, Python 3.11)
Dockerfile               # python:3.11-slim, CMD ["python", "main.py"] (для Docker/VPS или галочки Bothost)
docker-compose.yml       # вариант развёртывания на своём VPS вместе с Caddy
conftest.py, pytest.ini  # конфигурация pytest (тесты только в tests/)

bot/
  __init__.py            # версия сборки __version__
  config.py              # Settings.from_env(): порт PORT/WEBHOOK_PORT, БД DATA_DIR/club.db
  app.py                 # класс App и сборка сервисов
  db.py                  # SQLite (aiosqlite), миграции, контакты, аудит ручных дат, непривязанные платежи
  prodamus.py            # клиент формы payform (ссылки, подпись HMAC, setActivity, pay)
  webhook.py             # aiohttp-приёмник /prodamus/webhook: проверка подписи HMAC, 403/500/200 синхронно, /health
  texts.py               # тексты сообщений (русский)
  keyboards.py           # inline- и reply-клавиатуры
  utils.py               # даты, телефоны, статусы и общие хелперы
  filters.py             # фильтры IsAdmin и PrivateChat (сценарии бота работают только в личке)
  services/
    payments.py          # PaymentProcessor: разбор вебхуков, идемпотентность, привязка profile_id, replay
    access.py            # выдача сроков, ссылки-приглашения, снятие банов
    subscriptions.py     # управление активностью подписки через API Prodamus
    tasks.py             # ScheduledTasks: напоминания и исключения с защитой активных подписчиков
  handlers/
    user.py              # команды участника (/start, «Вступить» (join), «Я оплатил» (paid:notify), меню валюты (cur:menu),
                         # «Получить новые ссылки» (links:resend), «Моя подписка» (status), отмена подписки) и chat_join_request
    admin.py             # админ-роутер (только личка, только ID из ADMIN_IDS): /admin, карточка, дата доступа, /grant, /pending,
                         # /raw, /check, /links, /testpay, /fakepay, /version, /remindtest, /remindall, /promos, /stats, /audit

scripts/                 # диагностика формы/настроек и локальная симуляция платежа
deploy/                  # Caddyfile, systemd unit, install.sh — для своего VPS (не для Bothost)
tests/                   # автотесты (pytest + pytest-asyncio), фейки в tests/helpers.py
```

---

## Какие правила доступа зашиты в код (кратко)

1. **Подпись вебхука всегда проверяется по HMAC-SHA256 (`PRODAMUS_SECRET`)** — как полный `Sign` с PHP-приведением ключей/типов и экранированием слэшей, так и совместимые варианты сериализации (поля `subscription[...]` из multipart при проверке разворачиваются во вложенный объект). Неверная подпись или демо-ключ -> HTTP `403` без выдачи доступа; `is_test=1` при верной боевой подписи -> HTTP `200` без выдачи и продления доступа.

> Полезные админ-команды в личке (для ID из `ADMIN_IDS`): `/admin` (панель), `/version` (проверить сборку на сервере), `/chatid` (подсказка, как узнать ID канала/группы; достаточно переслать пост канала или сообщение группы в личку боту — он ответит их числовым ID), `/promos` (промокоды).
2. **Оба URL-оповещения Prodamus (обычный и «по подписке») должны вести на `PUBLIC_BASE_URL + WEBHOOK_PATH`.** Вебхук автосписания Prodamus приходит с `payment_init=auto` / `action_code=auto_payment` и часто **без `payment_status` и без `order_num`**, а `order_id` в нём — внутренний номер платежа Prodamus. Бот понимает такой формат и находит подписчика по `subscription[profile_id]` (ID профиля подписчика, **не** ID тарифа `3135187`).
3. **Идемпотентность:** повторный вебхук на тот же платёж (`order_id` Prodamus или связка `profile_id` + `payment_num`) отвечает `200 OK` без повторного продления дней. Синхронная обработка: `200` отдаётся только после сохранения результата в базу.
4. **`prodamus_active=1` защищает от лишнего:** активному подписчику не уходят напоминания «купить/продлить подписку» и не открываются ссылки повторной покупки уже активного тарифа, и он **никогда не выкидывается** по локальной дате `paid_until`, даже если `paid_until` в прошлом (вместо этого админу — одно спокойное предупреждение).
5. **Ошибка списания ≠ конец доступа:** при повторяемых ошибках (`last_attempt != yes`) доступ и `prodamus_active` сохраняются, ссылку новой подписки не шлём; при финальной ошибке (`last_attempt=yes`) подписка помечается остановленной, но оплаченный `paid_until` не урезается и обычный `GRACE_DAYS` сохраняется. Самоотмена (`deactivation` без ошибки или `finish`) выключает автопродление, сохраняет `paid_until` и не добавляет отсрочки после его истечения.
6. **Ссылки на оплату кодируют заказ:** `order_id=tg<tg_id>-<12 hex>` (Prodamus возвращает его в поле `order_num`), `customer_extra=order:<order_id>`, вложенный/подписанный `subscription=3135187` и скидка через `discount_type`/`discount_value` для `/pay1` (1 ₽). Для валютных оплат (`cur:menu`) — переход по `SUPPORT_URL` (личная ссылка от админа в Telegram), такой разовый платёж открывает доступ **без автопродления** и **не перекрещивает** настройки ручного периода.
7. **Приглашения в Telegram:** бот сначала снимает бан (`unban_chat_member` с `only_if_banned=True`), потом создаёт свежую ссылку (по умолчанию TTL 24 ч, `member_limit=3`), чтобы она открывалась у приглашённого и не давала «ссылка недействительна». Кто уже состоит в канале/чате, при продлении лишних приглашений не получает. Автопринудительно добавить вышедшего человека бот не может — он присылает ссылку в личку (человек должен сам перейти) и одобряет заявки на вступление.

---

## Развёртывание

### Bothost (рекомендуемый вариант для этого клуба)
См. полную инструкцию в **[ПУБЛИКАЦИЯ-НА-BOTHOST.md](ПУБЛИКАЦИЯ-НА-BOTHOST.md)**. Коротко:
- Точка входа: `main.py` (поле «Главный файл» в панели = `main.py` или пусто; в `bothost.json` тоже указан `main.py`).
- Галочка «Использовать собственный Dockerfile» можно держать выключенной (Bothost сам ставит `requirements.txt` и запускает `main.py`) — наш `Dockerfile` в репозитории тоже корректно запускает `python main.py` и слушает `PORT`.
- Поле «Порт» = `3000` (или любой выбранный вами внутренний порт — Bothost передаст его в переменной `PORT`, а бот сам подхватит `PORT`; главное, чтобы `WEBHOOK_PORT` не перекрывал его другим числом).
- База данных автоматически хранится в `/app/data/club.db` (`DATA_DIR` от Bothost).
- После загрузки нового кода — **пересборка (деплой)**, а не просто рестарт.

### Свой VPS (Docker Compose + Caddy или systemd)
Для своего сервера есть папка `deploy/` и `docker-compose.yml`:
- `docker compose up -d --build` запускает контейнер с ботом на внутреннем `PORT=8080` и `Caddy` на портах `80`/`443`, который проксирует домен из `deploy/Caddyfile` на контейнер.
- Скрипт `deploy/install.sh` помогает подготовить `.env` и запустить стек на VPS.
