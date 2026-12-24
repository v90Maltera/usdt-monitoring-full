# Serverless migration test report

Latest checked CI commit: `824e09f42f2b0b0628330dcffcda30d85edaada7`
GitHub Actions run: `51684164191` (run #242)
Result: **success**

## Automated checks

- Python compileall across `app/`, `bot/`, `deploy/`, `tests/`, and Vercel `app/main.py` entrypoint: passed.
- `bash -n deploy/ubuntu-install.sh`: passed.
- `node --check web/app.js`: passed.
- Frontend USDT formatter: 6 assertions passed.
- Pytest: 21 passed, 1 existing Starlette/httpx deprecation warning.

The new PostgreSQL compatibility unit tests cover:
- SQLite-style row mapping (integer and column-name access).
- `PRAGMA table_info` and `PRAGMA index_list` translation.
- `sqlite_master` table lookup translation.
- `INSERT OR IGNORE` and monitor cursor upsert translation.
- `AUTOINCREMENT` and `BEGIN IMMEDIATE` translation.

## Not yet tested (must be verified before production)

- A live Supabase PostgreSQL connection and actual data import.
- Row-for-row comparison against the user's real `majestic_usdt.sqlite3`.
- Vercel deployment and cold-start behavior.
- Telegram webhook delivery, duplicate update handling, callbacks and persistent FSM on the real bot.
- Supabase Cron invoking the Vercel monitor endpoint every five minutes.
- Real TRONGrid polling, wallet balance refresh, notifications and payout TXID verification.
- Admin/member end-to-end Mini App sessions on real Telegram accounts.

CI passing is not a claim that a live serverless deployment has been tested. Keep the production SQLite file unchanged until the live migration and end-to-end checks pass.
