# Проверки сборки и интеграции

## Автоматические проверки в GitHub Actions

Последний подтверждённый CI запуск: commit `c666a14432213977b126637b7763d71011cdff20` ([GitHub Actions](https://github.com/v90Maltera/usdt-monitoring-full/actions/runs/51681578076)).

- Python compilation и `bash -n deploy/ubuntu-install.sh` — PASS.
- `node --check web/app.js` — PASS.
- Frontend USDT formatter — 6 assertions passed.
- `pytest` — 13 passed, 1 предупреждение Starlette/httpx.

Тесты создают временную SQLite-базу из схемы исходного бота. Они не содержат и не проверяют производственную `majestic_usdt.sqlite3`.

## Проверка реальной базы

Файл `majestic_usdt.sqlite3` не хранится в Git-репозитории. Поэтому целостность, совместимость схемы и сохранность данных конкретной рабочей базы должны быть проверены на отдельной копии перед запуском.

Создай online-backup копию, примени аддитивные миграции (скрипт автоматически создаст отдельный backup перед изменением), затем выполни read-only preflight:

```powershell
python deploy\copy_database.py "C:\path\to\majestic_usdt.sqlite3" ".\data\majestic_usdt.preflight.sqlite3"
python deploy\migrate_database.py --db ".\data\majestic_usdt.preflight.sqlite3"
python deploy\preflight.py --db ".\data\majestic_usdt.preflight.sqlite3"
```

На Ubuntu используй аналогичные пути. Preflight открывает БД в режиме read-only, проверяет `PRAGMA integrity_check`, обязательные таблицы/колонки и выводит количество строк. Он не изменяет БД.

`migrate_database.py` извлекает только функции схемы `db()` и `init_db()` из исходника бота, применяет миграции без запуска Telegram polling и сохраняет резервную копию рядом с файлом. После этого preflight должен завершиться с `status: pass`. Не запускай миграции впервые на единственном оригинале.

## Не проверено без пользовательской инфраструктуры

- Реальные Telegram Bot API вызовы (`getChatMember`, `sendMessage`, `sendPhoto`) требуют действующего токена и проверки в рабочих группах.
- Реальный TRONGrid `balanceOf` и проверка TXID в основной сети требуют сетевого доступа и действующих лимитов/API key.
- HTTPS, BotFather Mini App URL, systemd и Caddy требуют развёртывания на VPS.
- Полный end-to-end сценарий Mini App должен быть проверен в Telegram отдельно под администратором и обычным участником.

Ни один результат автоматических тестов не означает, что production-инфраструктура уже подключена или что реальная база была проверена.