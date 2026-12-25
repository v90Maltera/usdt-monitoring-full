# USDT MONITORING — Full Mini App + API + Telegram bot integration

Единый проект: Telegram Mini App (frontend), FastAPI backend и обновлённая версия существующего Telegram-бота. Приложение использует старую `majestic_usdt.sqlite3`; оно не создаёт новую БД и не запускает второй TRON monitor внутри API.

## Состав

- `web/` — адаптивный интерфейс с админскими и пользовательскими разделами.
- `app/main.py` — API и раздача Mini App с того же origin.
- `bot/botTTT_ux_update.py` — копия исходного бота с регистрацией групп через `my_chat_member` и `/registergroup`.
- `backups/` — автоматические SQLite online backups перед API-записями.
- `private_uploads/expense_receipts/` и `private_uploads/payout_proofs/` — приватные скриншоты расходов и ручных подтверждений выплат; доступ ограничен администратором и соответствующим автором заявки.
- `deploy/` — systemd units, Caddy reverse proxy и безопасное копирование SQLite.
- `docs/` — настройка Telegram Mini App и запуск.

## ВАЖНО ПЕРЕД ЗАПУСКОМ

1. Работай с отдельной копией `majestic_usdt.sqlite3`; оригинал не изменяй до завершения проверки.
2. Сохрани текущий файл бота и его `.env`.
3. В `.env` укажи путь к существующей базе, `BOT_TOKEN` и Telegram ID администраторов.
4. Не запускай одновременно два экземпляра Telegram-бота. Старый экземпляр нужно остановить перед запуском обновлённого.
5. API не запускает polling Telegram и не запускает TRON monitor. Мониторинг остаётся в одном процессе бота.

## Windows PowerShell

Для Windows нужен 64-битный Python 3.12. Распакуй проект в отдельную папку, например `C:\Users\Admin\Desktop\USDT MONITORING FULL`. Сначала скопируй существующую БД в `data`, чтобы тестовый запуск не менял оригинал. Если БД лежит на VPS, скачай её через SFTP в отдельную временную папку, затем выполни из корня проекта:

```powershell
python deploy\copy_database.py "C:\путь\к\majestic_usdt.sqlite3" ".\data\majestic_usdt.sqlite3"
python deploy\migrate_database.py --db ".\data\majestic_usdt.sqlite3"
python deploy\preflight.py --db ".\data\majestic_usdt.sqlite3"
Copy-Item .env.example .env
notepad .env
```

Укажи абсолютный путь к созданной копии БД. Пример:

```env
DB_PATH=C:\Users\Admin\Desktop\USDT MONITORING FULL\data\majestic_usdt.sqlite3
BOT_TOKEN=твой_токен
ADMIN_IDS=твой_telegram_id
WEBAPP_URL=https://твой-домен/
TRONGRID_API_KEY=твой_ключ_trongrid
POLL_SECONDS=30
BACKUP_KEEP=100
CORS_ORIGINS=http://localhost:8000
LOCAL_DEV_AUTH=true
```

Запусти API + Mini App:

```powershell
.\START-LOCAL.ps1
```

Открой `http://127.0.0.1:8000/` для локального просмотра интерфейса и `/health` для проверки API. На localhost можно включить `LOCAL_DEV_AUTH=true`: dev-идентификация автоматически включается только для loopback host и никогда не принимается с публичного домена. Для проверки интерфейса от имени участника открой `http://127.0.0.1:8000/?dev_user=TELEGRAM_ID` (подставь Telegram ID участника); сервер всё равно проверяет его членство через Bot API. Для реального использования открой Mini App через Telegram Web App, авторизация основана на подписанном Telegram `initData`. Для временного Telegram-теста без собственного домена установи `cloudflared`, оставь API запущенным и во втором окне PowerShell выполни `.\START-TUNNEL.ps1`. Возьми HTTPS-адрес `trycloudflare.com`, укажи его в `WEBAPP_URL` и BotFather, поставь `LOCAL_DEV_AUTH=false`, перезапусти API и бота. Не публикуй локальный dev-auth через туннель.

## Подключение обновлённого Telegram-бота

Сначала останови старый экземпляр бота (иначе будет `TelegramConflictError`). Затем запусти:

```powershell
.\START-BOT.ps1
```

В обновлённой версии добавлена таблица `bot_groups` через `CREATE TABLE IF NOT EXISTS` — существующие таблицы и строки не удаляются. При добавлении бота в группу Telegram бот фиксирует группу автоматически. Для уже добавленного бота можно выполнить в группе `/registergroup`.

Для надёжной проверки участников через Bot API выдай боту права администратора в группе. API проверяет членство через `getChatMember` перед созданием заявки обычным участником. Каждый администратор из `ADMIN_IDS` должен хотя бы один раз открыть личный чат с ботом и нажать `/start`, иначе бот не сможет доставить ему уведомления о заявках. Обычный участник открывает личный чат и нажимает `/start` или `/app`, после чего получает кнопку запуска Mini App; для этого `WEBAPP_URL` должен содержать публичный HTTPS URL.

## Telegram Mini App настройка

Следуй `docs/TELEGRAM_SETUP.md`: создай Mini App в BotFather и задай HTTPS URL. Для реального использования нужен публичный HTTPS-домен и reverse proxy (например, Caddy/Nginx) до порта 8000. Локальный `127.0.0.1` Telegram не сможет открыть как production Web App.

## Реализовано в интерфейсе

**Администратор:** обзор, создание/переименование/удаление кошельков (удаление блокируется при наличии истории), привязка и отвязка кошельков, ручное обновление балансов через TRONGrid, публикация и закрепление адреса кошелька в привязанной Telegram-группе, список групп, история переводов с фильтрами и пагинацией, ручные расходы, удаление записей расходов, групповой drill-down расходов (группа → кошелёк → период), аналитика за 24 часа / 7 дней / 30 дней / всё время, разбивка по группам и кошелькам, CSV-экспорт, пагинация очередей выплат и расходов, обработка заявок, просмотр подтверждений.

**Участник:** список только тех зарегистрированных Telegram-групп, в которых Telegram подтвердил членство, баланс и кошельки выбранной группы, ручное обновление баланса каждого кошелька, постраничная история переводов с фильтром по кошельку, постраничные расходы и заявки группы, создание заявки на выплату, создание заявки на расход со скриншотом-подтверждением (необязательно), история только собственных заявок и доступ к собственным подтверждениям.

**Изоляция доступа:** все проверки выполняются на backend. Обычный участник не получает администраторские API, чужие заявки, чужие группы или данные другой группы; для групповых данных членство повторно проверяется через Telegram Bot API.

## Ограничения и безопасность

- Mini App проверяет HMAC подпись Telegram `initData` на backend. Не используйте `initDataUnsafe` как доказательство личности.
- `ADMIN_IDS` — единственный источник глобальной роли администратора Mini App.
- Операции записи делают timestamped SQLite online backup до изменения; по умолчанию хранятся последние 100 копий (`BACKUP_KEEP`).
- API отказывается работать, если `DB_PATH` не существует.
- Удаление кошелька с историей запрещено; используй отвязку от группы.
- Изменение статуса заявки `paid` требует корректный 64-символьный TXID и серверную проверку в TRONGrid: подтверждённый USDT TRC20 Transfer, правильный адрес получателя и точная сумма. Это фиксирует факт ручной оплаты, но **не отправляет USDT автоматически**. Реальный перевод остаётся ручной операцией через кошелёк; только после подтверждения в блокчейне администратор отмечает заявку оплаченной.
- Бот и API должны использовать один и тот же `DB_PATH`.
- `LOCAL_DEV_AUTH` оставляй `false`. Не включай dev-auth на публичном сервере.
- До первого боевого запуска проверь схему на копии БД и протестируй сценарии одобрения/отклонения.
- Для проверки API запусти `pip install -r requirements-dev.txt`, затем `pytest -q`. Тесты создают временную БД по точной схеме из исходного бота и не затрагивают твою рабочую БД.

## API

- `GET /health`
- `GET /api/v1/auth/me`
- `GET /api/v1/overview`
- `GET /api/v1/wallets`, `POST /api/v1/wallets`, `PATCH /api/v1/wallets/{id}`, `PUT /api/v1/wallets/{id}/group`, `DELETE /api/v1/wallets/{id}`
- `GET /api/v1/groups`, `GET /api/v1/member/groups`
- `GET /api/v1/transactions` (фильтры `wallet_id` и `group_id`, `limit`/`offset`), `GET /api/v1/transactions/count`, `GET /api/v1/expenses`, `GET /api/v1/expenses/count`, `GET /api/v1/expenses/report`, `GET /api/v1/expenses/export`, `DELETE /api/v1/expenses/{id}`
- `GET /api/v1/requests/payouts`, `GET /api/v1/requests/payouts/count`, `POST /api/v1/requests/payouts`, `POST /api/v1/requests/payouts/{id}/status`, `GET/POST /api/v1/requests/payouts/{id}/proof`
- `GET /api/v1/requests/expenses`, `GET /api/v1/requests/expenses/count`, `POST /api/v1/requests/expenses`, `POST /api/v1/requests/expenses/{id}/decision`, `GET /api/v1/requests/expenses/{id}/screenshot`
- `POST /api/v1/admin/expenses`, `POST /api/v1/admin/wallets/refresh-balances`, `POST /api/v1/admin/wallets/{id}/pin`
- `GET /api/v1/member/requests`, `GET /api/v1/member/group-data` (пагинация и фильтр кошелька), `GET /api/v1/member/group-expense-requests`, `POST /api/v1/member/wallets/{id}/refresh`
- `GET /api/v1/admin/database-audit`

Заявки на расход принимают необязательный скриншот JPG/PNG/WEBP до 8 МБ. При отправке заявки backend уведомляет администраторов в личном Telegram-чате; для этого администраторы должны заранее нажать `/start` у бота.

Swagger: `/docs`.


## Ubuntu VPS (production)

1. Распакуй проект в `/opt/usdt-monitoring`. Останови старый процесс бота перед копированием SQLite.
2. Один раз установи системного пользователя, Python-окружение и systemd units (скрипт не запускает службы):

```bash
sudo bash deploy/ubuntu-install.sh
```

3. Сделай online-backup старой БД в новое расположение, не удаляя оригинал:

```bash
sudo python3 /opt/usdt-monitoring/deploy/copy_database.py /root/bot/majestic_usdt.sqlite3 /opt/usdt-monitoring/data/majestic_usdt.sqlite3
chown -R usdtmonitor:usdtmonitor /opt/usdt-monitoring/data
chmod 600 /opt/usdt-monitoring/data/majestic_usdt.sqlite3
```

4. Отредактируй `.env`: укажи `DB_PATH=/opt/usdt-monitoring/data/majestic_usdt.sqlite3`, `BOT_TOKEN`, `ADMIN_IDS`, `WEBAPP_URL=https://твой-домен/`, `TRONGRID_API_KEY`, `POLL_SECONDS=30`, `BACKUP_KEEP=100`, `LOCAL_DEV_AUTH=false`. Убедись, что файл `.env` доступен только владельцу.
5. Примени аддитивные миграции к копии БД без запуска polling и без обращения к Telegram:

```bash
sudo nano /opt/usdt-monitoring/.env
sudo -u usdtmonitor /opt/usdt-monitoring/.venv/bin/python /opt/usdt-monitoring/deploy/migrate_database.py --db /opt/usdt-monitoring/data/majestic_usdt.sqlite3
sudo -u usdtmonitor /opt/usdt-monitoring/.venv/bin/python /opt/usdt-monitoring/deploy/preflight.py --db /opt/usdt-monitoring/data/majestic_usdt.sqlite3
sudo systemctl start usdt-monitoring-bot
sudo systemctl start usdt-monitoring-api
sudo systemctl status usdt-monitoring-api usdt-monitoring-bot
```

6. Настрой Caddy по примеру `deploy/caddy/Caddyfile.example`, замени домен и перезагрузи Caddy. В BotFather укажи полученный HTTPS URL.
7. Не запускай старый бот параллельно с новым: Telegram polling даст `TelegramConflictError`, а два TRON monitor процесса могут дублировать работу.

Сервисы разделены: API обслуживает Mini App, а только один экземпляр Telegram-бота опрашивает Telegram и TRON. SQLite-копия в `/opt/usdt-monitoring/data` становится рабочей; оригинал в `/root/bot/` сохраняй как резерв, пока не проверишь все данные.


## No-VPS deployment (Vercel + Supabase Free)

A separate in-progress serverless deployment path is being developed in `feature/serverless-no-vps`. It replaces local SQLite with Supabase PostgreSQL, changes Telegram polling to webhook delivery, and schedules TRON monitoring every five minutes with Supabase Cron.

**Do not deploy this branch against production or import the live database until the migration and end-to-end tests are complete.** Follow [deploy/serverless/README.md](deploy/serverless/README.md) for the architecture, SQLite copy/import procedure, Vercel environment variables, Telegram webhook setup, and Supabase Cron configuration.
