#!/usr/bin/env python3
"""Register the existing Telegram bot webhook on the deployed Vercel URL."""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]


def telegram_call(token: str, method: str, payload: dict) -> dict:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(result.get("description") or f"Telegram {method} failed")
    return result.get("result") or {}


def main() -> int:
    load_dotenv(ROOT / ".env")
    token = os.getenv("BOT_TOKEN", "").strip()
    app_url = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is missing from .env")
    if not app_url.startswith("https://") or ".vercel.app" not in urllib.parse.urlparse(app_url).netloc:
        raise RuntimeError("WEBAPP_URL must be the deployed HTTPS Vercel URL")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret):
        raise RuntimeError("TELEGRAM_WEBHOOK_SECRET must be 32-256 chars: letters, digits, _ or -")

    result = telegram_call(token, "setWebhook", {
        "url": app_url + "/telegram/webhook",
        "secret_token": secret,
        "allowed_updates": ["message", "callback_query", "my_chat_member"],
        "drop_pending_updates": False,
    })
    info = telegram_call(token, "getWebhookInfo", {})
    print(json.dumps({
        "set_webhook": result,
        "webhook_url": info.get("url"),
        "pending_update_count": info.get("pending_update_count"),
        "last_error_date": info.get("last_error_date"),
        "last_error_message": info.get("last_error_message"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"WEBHOOK SETUP FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
