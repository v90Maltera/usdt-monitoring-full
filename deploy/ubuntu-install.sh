#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/usdt-monitoring"
SERVICE_USER="${SERVICE_USER:-usdtmonitor}"
if [[ ! "$SERVICE_USER" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
  echo "Invalid SERVICE_USER: $SERVICE_USER" >&2
  exit 1
fi

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/ubuntu-install.sh" >&2
  exit 1
fi

apt-get update
apt-get install -y python3 python3-venv python3-pip ca-certificates curl
python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit('Python 3.10 or newer is required; install a supported Python before continuing.')
PY
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" "$APP_DIR" "$APP_DIR/backups" "$APP_DIR/private_uploads" "$APP_DIR/data"

if [[ ! -f "$APP_DIR/.env" ]]; then
  install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 600 "$APP_DIR/.env.example" "$APP_DIR/.env"
  echo "Created $APP_DIR/.env. Edit DB_PATH, BOT_TOKEN, ADMIN_IDS and TRONGRID_API_KEY before enabling services."
fi
chown "$SERVICE_USER:$SERVICE_USER" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"

runuser -u "$SERVICE_USER" -- python3 -m venv "$APP_DIR/.venv"
runuser -u "$SERVICE_USER" -- "$APP_DIR/.venv/bin/pip" install --upgrade pip
runuser -u "$SERVICE_USER" -- "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -r "$APP_DIR/bot/requirements.txt"

for unit in usdt-monitoring-api usdt-monitoring-bot; do
  sed -E "s/^User=usdtmonitor$/User=$SERVICE_USER/; s/^Group=usdtmonitor$/Group=$SERVICE_USER/" \
    "$APP_DIR/deploy/systemd/$unit.service" > "/etc/systemd/system/$unit.service"
  chmod 644 "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
systemctl enable usdt-monitoring-api.service usdt-monitoring-bot.service

echo "Services installed but not started. Verify .env and DB_PATH, then run:"
echo "  systemctl start usdt-monitoring-api"
echo "  systemctl start usdt-monitoring-bot"
