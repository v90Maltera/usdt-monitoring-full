#!/usr/bin/env python3
"""Move legacy local screenshot/proof files to Telegram and replace local DB refs.

Run this on the SQLite COPY before importing it into Supabase. The source file
and local image files are never deleted.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sqlite3
import sys
import time
import urllib.request
import uuid
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def telegram_send_photo(token: str, chat_id: int, path: Path, caption: str) -> str:
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    boundary = "----USDTMonitoring" + uuid.uuid4().hex
    chunks = []

    def field(name: str, value: str):
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode())
        chunks.append(b"\r\n")

    field("chat_id", str(chat_id))
    field("caption", caption)
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="photo"; filename="{path.name}"\r\n'.encode()
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode())
    chunks.append(path.read_bytes())
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description") or "Telegram sendPhoto failed")
    photos = (payload.get("result") or {}).get("photo") or []
    if not photos or not photos[-1].get("file_id"):
        raise RuntimeError("Telegram did not return a photo file_id")
    return str(photos[-1]["file_id"])


def safe_local_file(directory: Path, reference: str | None, request_id: int) -> Path | None:
    if reference and reference.startswith("local:"):
        name = reference[6:]
        if Path(name).name != name or Path(name).suffix.lower() not in SUFFIXES:
            raise RuntimeError(f"Unsafe local file reference for request #{request_id}")
        path = directory / name
        if not path.is_file():
            raise RuntimeError(f"Referenced local file is missing: {path}")
        return path
    if reference:
        return None
    for suffix in SUFFIXES:
        path = directory / f"{request_id}{suffix}"
        if path.is_file():
            return path
    return None


def main() -> int:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Migrate local proof files to Telegram file IDs on a SQLite copy.")
    parser.add_argument("--db", required=True, help="Path to the already-migrated SQLite database copy")
    parser.add_argument("--expense-receipts-dir", default=str(ROOT / "private_uploads" / "expense_receipts"))
    parser.add_argument("--payout-proofs-dir", default=str(ROOT / "private_uploads" / "payout_proofs"))
    args = parser.parse_args()

    token = os.getenv("BOT_TOKEN", "").strip()
    admins = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]
    if not token:
        parser.error("BOT_TOKEN is required in the local .env")
    if not admins:
        parser.error("ADMIN_IDS is required; at least one admin must have opened the bot and sent /start")

    db_path = Path(args.db).expanduser().resolve()
    if not db_path.is_file():
        parser.error(f"SQLite database copy not found: {db_path}")
    expense_dir = Path(args.expense_receipts_dir).expanduser().resolve()
    payout_dir = Path(args.payout_proofs_dir).expanduser().resolve()

    con = sqlite3.connect(str(db_path), timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=15000")
        required = {
            "expense_requests": {"id", "screenshot_file_id"},
            "payout_requests": {"id", "screenshot_file_id"},
        }
        for table, columns in required.items():
            actual = {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")')}
            if not columns.issubset(actual):
                raise RuntimeError(f"{table} is missing required columns; run deploy/migrate_database.py first.")

        expense_jobs = []
        for row in con.execute("SELECT id,screenshot_file_id FROM expense_requests ORDER BY id"):
            path = safe_local_file(expense_dir, row["screenshot_file_id"], int(row["id"]))
            if path:
                expense_jobs.append((int(row["id"]), path))

        payout_jobs = []
        for row in con.execute("SELECT id,screenshot_file_id FROM payout_requests ORDER BY id"):
            path = safe_local_file(payout_dir, row["screenshot_file_id"], int(row["id"]))
            if path:
                payout_jobs.append((int(row["id"]), path))

        if not expense_jobs and not payout_jobs:
            print(json.dumps({
                "status": "ok",
                "expense_receipts_migrated": 0,
                "payout_proofs_migrated": 0,
                "message": "No local receipt/proof files found; existing Telegram file IDs remain unchanged.",
            }, ensure_ascii=False, indent=2))
            return 0

        backup_path = db_path.with_name(
            f"{db_path.stem}_before_telegram_file_migration_{time.time_ns()}.sqlite3"
        )
        backup = sqlite3.connect(str(backup_path))
        try:
            con.backup(backup)
            if backup.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("SQLite backup integrity check failed")
        finally:
            backup.close()

        migrated_expenses = 0
        migrated_payouts = 0
        for request_id, path in expense_jobs:
            file_id = None
            last_error = None
            for admin_id in admins:
                try:
                    file_id = telegram_send_photo(
                        token, admin_id, path, f"Архивный скриншот заявки на расход #{request_id}"
                    )
                    break
                except Exception as exc:
                    last_error = exc
            if not file_id:
                raise RuntimeError(f"Could not deliver expense receipt #{request_id} to any admin: {last_error}")
            con.execute(
                "UPDATE expense_requests SET screenshot_file_id=? WHERE id=?",
                (file_id, request_id),
            )
            con.commit()
            migrated_expenses += 1

        for request_id, path in payout_jobs:
            file_id = None
            last_error = None
            for admin_id in admins:
                try:
                    file_id = telegram_send_photo(
                        token, admin_id, path, f"Архивное подтверждение выплаты #{request_id}"
                    )
                    break
                except Exception as exc:
                    last_error = exc
            if not file_id:
                raise RuntimeError(f"Could not deliver payout proof #{request_id} to any admin: {last_error}")
            con.execute(
                "UPDATE payout_requests SET screenshot_file_id=? WHERE id=?",
                (file_id, request_id),
            )
            con.commit()
            migrated_payouts += 1

        print(json.dumps({
            "status": "ok",
            "backup": str(backup_path),
            "expense_receipts_migrated": migrated_expenses,
            "payout_proofs_migrated": migrated_payouts,
            "sqlite_copy_updated": True,
            "original_database_unchanged": True,
            "original_image_files_deleted": False,
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FILE MIGRATION FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
