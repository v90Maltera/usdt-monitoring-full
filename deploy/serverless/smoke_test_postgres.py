#!/usr/bin/env python3
"""Read-only smoke test for the imported Supabase PostgreSQL schema."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
REQUIRED = {
    "settings": {"key", "value"},
    "wallets": {"id", "name", "address", "added_at", "group_id", "blockchain_balance", "balance_updated_at"},
    "expenses": {"id", "wallet_id", "amount", "currency", "category", "note", "created_at", "created_by", "created_by_name", "group_id"},
    "expense_requests": {"id", "group_id", "requester_id", "requester_name", "amount", "note", "wallet_id", "screenshot_file_id", "status", "created_at", "decided_at", "decided_by", "expense_id", "admin_message_ids"},
    "payout_requests": {"id", "source_chat_id", "source_chat_title", "requester_id", "requester_name", "requester_username", "wallet_address", "amount", "purpose", "status", "created_at", "paid_at", "screenshot_file_id", "tx_hash", "admin_message_id", "admin_id", "confirmation_admin_id", "confirmation_started_at"},
    "payout_admin_sessions": {"admin_id", "request_id", "started_at"},
    "transactions": {"id", "wallet_id", "txid", "event_key", "from_address", "to_address", "amount", "block_timestamp", "notified"},
    "bot_groups": {"chat_id", "title", "chat_type", "bot_status", "added_by", "updated_at"},
    "wallet_monitor_state": {"wallet_id", "last_txid"},
    "bot_fsm_state": {"storage_key", "state", "data", "updated_at"},
    "telegram_update_receipts": {"update_id", "received_at", "processed_at", "status"},
}


def main() -> int:
    load_dotenv(ROOT / ".env")
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL is missing; set the Supabase Transaction Pooler URL.")
    from app.db_compat import connect_postgres

    report = {"status": "ok", "database": "supabase-postgres", "tables": {}, "identity_sequences": {}}
    with connect_postgres(dsn, readonly=True) as con:
        con.execute("SELECT 1").fetchone()
        for table, required_columns in REQUIRED.items():
            exists = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                raise RuntimeError(f"Required table is missing: {table}")
            columns = {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")')}
            missing = sorted(required_columns - columns)
            if missing:
                raise RuntimeError(f"{table} is missing columns: {', '.join(missing)}")
            count = int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            report["tables"][table] = {"rows": count, "columns": len(columns)}

        indexes = con.execute('PRAGMA index_list("transactions")').fetchall()
        if not any(row["name"] == "idx_transactions_event_key" and int(row["unique"]) == 1 for row in indexes):
            raise RuntimeError("transactions.event_key unique index is missing")

        for table in ("wallets", "expenses", "expense_requests", "payout_requests", "transactions"):
            sequence = con.execute(
                "SELECT pg_get_serial_sequence(?, 'id')", (f"public.{table}",)
            ).fetchone()[0]
            if not sequence:
                raise RuntimeError(f"Identity sequence is missing for {table}.id")
            report["identity_sequences"][table] = sequence

        local_refs = {}
        for table in ("expense_requests", "payout_requests"):
            local_refs[table] = int(con.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE screenshot_file_id LIKE ?',
                ("local:%",),
            ).fetchone()[0])
        if any(local_refs.values()):
            raise RuntimeError(f"Local-only proof references remain: {local_refs}")
        report["local_proof_references"] = local_refs

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"POSTGRES SMOKE TEST FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
