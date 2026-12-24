# Serverless deployment (no VPS)

Target architecture for the no-VPS edition:

- Vercel Hobby: FastAPI API, Telegram webhook, and the existing Mini App static assets.
- Supabase Free: managed PostgreSQL database, private object storage, and pg_cron scheduler.
- Telegram Bot API: webhook delivery instead of long polling.
- Supabase Cron: calls the bounded TRON monitor endpoint every five minutes.

No process is kept alive. Every Telegram update is handled as a request; the TRON monitor is a bounded request triggered by Supabase Cron. Do not run the old polling bot at the same time as the webhook deployment.

## Required Vercel environment variables

- `DATABASE_URL`: Supabase Postgres connection string. Prefer the Supavisor transaction pooler URL.
- `BOT_TOKEN`: existing Telegram bot token.
- `ADMIN_IDS`: comma-separated Telegram numeric IDs.
- `WEBAPP_URL`: Vercel deployment URL ending in slash.
- `TRONGRID_API_KEY`: existing key (optional for public endpoints, recommended).
- `TELEGRAM_WEBHOOK_SECRET`: random 32-character-or-longer secret used by Telegram.
- `TRON_MONITOR_SECRET`: separate random 32-character-or-longer secret used by Supabase Cron.
- `SUPABASE_URL`: Supabase project URL (for private file storage).
- `SUPABASE_SERVICE_ROLE_KEY`: Supabase service-role key; server-side only, never expose it in browser code.
- `SUPABASE_STORAGE_BUCKET`: private bucket name, planned as `usdt-private`.

Set all secrets for Production and Preview only as needed. Never commit them to Git.

## Current implementation status

This branch is an in-progress migration. It adds the PostgreSQL compatibility layer, a webhook dispatcher with persistent FSM storage, a bounded monitor cycle, and secured serverless endpoints. Before deployment is considered ready, finish and test:

1. SQLite-to-Postgres migration and sequence repair.
2. Persistent private receipt/proof storage (no Vercel local filesystem writes).
3. Telegram webhook setup and replay/idempotency checks.
4. Supabase Cron SQL for five-minute monitoring.
5. Vercel build/runtime tests and end-to-end admin/member tests.
6. Verification that all legacy rows and feature flows survive the migration.

Do not connect a production bot or import the live database until these checks pass.
