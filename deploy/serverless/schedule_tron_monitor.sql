-- Enable pg_cron, pg_net, and Vault in Supabase Dashboard > Database > Extensions first.
-- Run this script once in the Supabase SQL Editor after deploying the Vercel app.
-- Replace both placeholders, and store the same monitor secret as Vercel's TRON_MONITOR_SECRET.

select vault.create_secret(
  'https://YOUR-PROJECT.vercel.app',
  'usdt_monitor_vercel_url'
);

select vault.create_secret(
  'REPLACE_WITH_THE_SAME_RANDOM_TRON_MONITOR_SECRET_AS_VERCEL',
  'usdt_monitor_cron_secret'
);

select cron.schedule(
  'usdt-monitor-tron-every-five-minutes',
  '*/5 * * * *',
  $job$
    select net.http_post(
      url := (
        select decrypted_secret
        from vault.decrypted_secrets
        where name = 'usdt_monitor_vercel_url'
      ) || '/internal/tron-monitor',
      headers := jsonb_build_object(
        'Content-Type', 'application/json',
        'X-Tron-Monitor-Secret', (
          select decrypted_secret
          from vault.decrypted_secrets
          where name = 'usdt_monitor_cron_secret'
        )
      ),
      body := '{}'::jsonb,
      timeout_milliseconds := 280000
    );
  $job$
);
