# USDT MONITORING — запуск без VPS (Vercel + Supabase Free)

## Проверки

Автоматические проверки и незакрытые live-тесты перечислены в [TEST_REPORT.md](TEST_REPORT.md). CI зелёный, но подключение к реальному Supabase/Vercel/Telegram/TRON ещё не выполнялось.

## Архитектура

- **Vercel Hobby** — FastAPI API, Telegram webhook и Mini App из папки `web/`. Бесплатный Hobby разрешён только для личного некоммерческого использования.
- **Supabase Free** — PostgreSQL вместо локальной SQLite и планировщик `pg_cron`.
- **Telegram Bot API webhook** — вместо постоянного polling.
- **Supabase Cron** — вызывает TRON monitor каждые 5 минут.
- **Telegram file_id** — постоянное хранение подтверждений/скриншотов. Серверless-функции не пишут файлы на локальный диск.

Ни VPS, ни отдельный постоянно работающий Python-процесс не нужны. Vercel-функции запускаются по запросу. Старая SQLite сохраняется как исходник миграции и резервная копия.

## Ограничения бесплатных тарифов

- Supabase Free: PostgreSQL до 500 MB, 5 GB исходящего трафика; проекты могут приостанавливаться после недели низкой активности. На Free нет автоматических резервных копий базы.
- Vercel Hobby: Python Function может выполняться максимум 300 секунд. Поэтому монитор обрабатывает один ограниченный цикл и завершается.
- Vercel Hobby Cron не используется: пятиминутный запуск обеспечивает Supabase Cron.
- Telegram-фото в Mini App проходят через серверless-лимит тела запроса Vercel; интерфейс автоматически сжимает крупные изображения до 3.8 MB перед отправкой. Исходная SQLite не изменяется.

Бесплатные тарифы не дают SLA и гарантии бесперебойной работы. Supabase может приостановить Free-проект после недели низкой активности; периодический Cron сам по себе не гарантирует защиту от паузы. Если проект приостановлен или исчерпаны лимиты, сервис временно перестанет отвечать до восстановления/сброса лимита. Vercel Hobby нельзя использовать для коммерческого сервиса — для этого условия Vercel требуют другой план.

## 1. Создай Supabase проект

1. Открой https://supabase.com/dashboard и создай проект на Free.
2. Выбери регион поближе к пользователям (например, Europe).
3. Сохрани пароль базы данных.
4. Открой **Connect** и выбери **Transaction pooler**.
5. Скопируй connection string. Он понадобится как `DATABASE_URL`. Для подключения требуется SSL (`sslmode=require`).

Не вставляй connection string в GitHub, чат или frontend. Он будет использоваться локально только для импорта и в Vercel как секрет.

## 2. Подготовь копию старой SQLite

Нужен настоящий `majestic_usdt.sqlite3` с прежнего хостинга. Он не хранится в GitHub. Если база осталась только на старом хостинге, сначала скачай её через его файловый менеджер/SFTP.

Сделай отдельную копию и не работай с оригиналом. Например:

```powershell
Copy-Item "D:\backup\majestic_usdt.sqlite3" ".\data\majestic_usdt.serverless-copy.sqlite3"
```

Создай локальное виртуальное окружение и установи зависимости:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
```

Сначала выполни аддитивную миграцию SQLite на копии (она создаёт собственный backup рядом с файлом):

```powershell
python deploy\migrate_database.py --db ".\data\majestic_usdt.serverless-copy.sqlite3"
python deploy\preflight.py --db ".\data\majestic_usdt.serverless-copy.sqlite3"
```

Preflight должен завершиться со статусом `pass`. Если не прошёл — не импортируй базу, сначала исправь проблему.

Если со старого хостинга сохранились каталоги `private_uploads/expense_receipts` и `private_uploads/payout_proofs`, скачай их тоже. Локальные файлы не входят в SQLite. Перенеси их file_id в Telegram до импорта:

```powershell
# В локальном .env должны быть BOT_TOKEN и ADMIN_IDS.
# Каждый указанный администратор должен заранее открыть бота и нажать /start.
python deploy\serverless\migrate_local_proofs_to_telegram.py --db ".\data\majestic_usdt.serverless-copy.sqlite3" --expense-receipts-dir "D:\backup\private_uploads\expense_receipts" --payout-proofs-dir "D:\backup\private_uploads\payout_proofs"
```

Скрипт делает backup SQLite-копии, отправляет найденные локальные подтверждения администраторам в Telegram и заменяет `local:filename` на постоянные Telegram file_id. Исходные файлы и оригинальная база не удаляются. Если в базе есть ссылка `local:`, но соответствующего файла нет, скрипт остановится — не продолжай импорт, пока не восстановишь файл.

## 3. Импортируй SQLite в Supabase PostgreSQL

В текущем окне PowerShell установи connection string только для процесса:

```powershell
$env:DATABASE_URL = "ТВОЯ_SUPABASE_TRANSACTION_POOLER_CONNECTION_STRING"
python deploy\serverless\migrate_sqlite_to_postgres.py --db ".\data\majestic_usdt.serverless-copy.sqlite3"
```

Скрипт:
- открывает SQLite в режиме read-only;
- проверяет целостность, обязательные таблицы и уникальность `transactions.event_key`;
- отказывается импортировать в непустые таблицы Supabase;
- переносит строки, включая ID, курсоры мониторинга и историю заявок;
- восстанавливает identity sequences;
- сверяет количество строк;
- не изменяет исходную SQLite.

Сохрани JSON-отчёт. После импорта не запускай скрипт повторно в ту же базу: для повторного теста создай новый пустой Supabase проект.

Пока `DATABASE_URL` установлен в PowerShell, проверь уже импортированную PostgreSQL базу:

```powershell
python deploy\serverless\smoke_test_postgres.py
```

Smoke test только читает БД: проверяет обязательные таблицы/колонки, уникальный индекс транзакций, identity sequences и отсутствие ссылок `local:` на файлы.

## 4. Подключи GitHub к Vercel

1. Открой https://vercel.com и войди через GitHub.
2. Нажми **Add New → Project**.
3. Импортируй `v90Maltera/usdt-monitoring-full`.
4. Выбери ветку `feature/serverless-no-vps`.
5. Framework Preset — **Other** (или автоматически определённый Python/FastAPI).
6. Root Directory — `./`.
7. Build Command и Output Directory оставь пустыми.
8. Нажми Deploy.

FastAPI entrypoint — `app/main.py`; добавлены `vercel.json`, `.python-version` и Python dependencies. FastAPI обслуживает Mini App из `web/`.

После первого Deploy скопируй домен вида `https://usdt-monitoring-....vercel.app`.

## 5. Добавь Environment Variables в Vercel

В Vercel: **Project → Settings → Environment Variables**. Добавь для Production:

| Variable | Значение |
|---|---|
| `DATABASE_URL` | Supabase Transaction Pooler URL |
| `BOT_TOKEN` | Токен существующего Telegram-бота |
| `ADMIN_IDS` | Telegram ID администраторов через запятую |
| `WEBAPP_URL` | Адрес Vercel с завершающим слэшем |
| `TRONGRID_API_KEY` | Текущий TRONGrid API key (если есть) |
| `TELEGRAM_WEBHOOK_SECRET` | Случайный секрет от 32 символов, буквы/цифры/`_`/`-` |
| `TRON_MONITOR_SECRET` | Другой случайный секрет от 32 символов |
| `LOCAL_DEV_AUTH` | `false` |

Можно сгенерировать секреты локально:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(36))"
python -c "import secrets; print(secrets.token_urlsafe(36))"
```

Первый используй как `TELEGRAM_WEBHOOK_SECRET`, второй как `TRON_MONITOR_SECRET`. Не используй один секрет для обоих endpoint.

Сохрани переменные и выполни **Redeploy**. Проверь:

- `https://YOUR-PROJECT.vercel.app/health`
- `https://YOUR-PROJECT.vercel.app/docs`

Health должен вернуть `status: ok` и `database: supabase-postgres`.

## 6. Настрой Supabase Cron каждые 5 минут

1. В Supabase открой **Database → Extensions**.
2. Включи `pg_cron`, `pg_net` и `supabase_vault`/Vault, если они ещё не включены.
3. Открой **SQL Editor**.
4. Открой `deploy/serverless/schedule_tron_monitor.sql`.
5. Замени `YOUR-PROJECT.vercel.app` на фактический Vercel URL.
6. Замени секрет в SQL на точное значение `TRON_MONITOR_SECRET` из Vercel.
7. Выполни SQL один раз.

Задание `usdt-monitor-tron-every-five-minutes` будет вызывать `/internal/tron-monitor` по расписанию `*/5 * * * *`. Endpoint защищён отдельным секретом и advisory transaction lock от параллельного запуска.

Проверяй расписание в Supabase Cron → Jobs / Job Runs. Поскольку `pg_net` отправляет HTTP-запрос асинхронно, фактические HTTP-ответы дополнительно смотри так:

```sql
select id, status_code, error_msg, created
from net._http_response
order by created desc
limit 20;
```

## 7. Переключи Telegram на webhook

**Перед переключением останови старый polling-процесс бота** на прежнем хостинге. Иначе Telegram может сообщать о конфликте polling/webhook.

На компьютере создай локальный `.env` (не добавляй его в Git), заполни минимум:

```env
BOT_TOKEN=...
WEBAPP_URL=https://YOUR-PROJECT.vercel.app/
TELEGRAM_WEBHOOK_SECRET=тот_же_секрет_что_в_Vercel
```

Затем из корня проекта выполни:

```powershell
python deploy\serverless\set_telegram_webhook.py
```

Скрипт установит webhook на `/telegram/webhook`, не удаляя ожидающие обновления, и выведет `getWebhookInfo`.

В BotFather укажи тот же Vercel HTTPS URL как Main Mini App URL. Домен покупать не нужно.

## 8. Проверка после развёртывания

1. Открой Mini App от имени администратора.
2. Проверь кошельки, группы, историю транзакций, расходы и отчёты.
3. Открой Mini App от имени обычного участника и убедись, что доступны только его группы.
4. Отправь тестовую заявку на выплату и проверь уведомление администраторам.
5. Отправь заявку на расход со скриншотом; проверь получение и повторное открытие фото.
6. Проверь ручное подтверждение выплаты фото и отдельное подтверждение через TXID.
7. Убедись, что Telegram-команды, callbacks и FSM продолжают работать после повторного webhook-вызова/cold start.
8. Дождись запуска Cron и проверь TRON scan, обновление баланса, запись новой транзакции и уведомление группы.
9. Проверь повторный вызов monitor: уже обработанные события не должны дублироваться.

## Важные правила

- Не коммить `.env`, connection string, bot token или секреты.
- Не удаляй исходную SQLite и её backup после миграции.
- Не запускай одновременно polling и webhook для одного бота.
- Не помечай заявку оплаченной по скриншоту как on-chain подтверждённую: это отдельный ручной статус. TXID по-прежнему проверяется через TRONGrid.
- На Supabase Free нет автоматических ежедневных backup. Перед важными изменениями делай экспорт PostgreSQL и храни отдельную копию SQLite.
- Сначала тестируй на отдельном Supabase проекте/копии базы. Переключай пользователей только после полного прохождения тестов.
