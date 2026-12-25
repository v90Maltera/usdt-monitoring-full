#!/usr/bin/env python3
"""Read-only preflight for an existing USDT MONITORING SQLite database."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

REQUIRED_COLUMNS = {
    "settings": {"key", "value"},
    "wallets": {"id", "name", "address", "added_at", "group_id", "blockchain_balance", "balance_updated_at"},
    "transactions": {"id", "wallet_id", "txid", "event_key", "from_address", "to_address", "amount", "block_timestamp", "notified"},
    "expenses": {"id", "wallet_id", "amount", "currency", "category", "note", "created_at", "created_by", "created_by_name", "group_id"},
    "expense_requests": {"id", "group_id", "requester_id", "requester_name", "amount", "note", "wallet_id", "screenshot_file_id", "status", "created_at", "decided_at", "decided_by", "expense_id", "admin_message_ids"},
    "payout_requests": {"id", "source_chat_id", "source_chat_title", "requester_id", "requester_name", "requester_username", "wallet_address", "amount", "purpose", "status", "created_at", "paid_at", "screenshot_file_id", "tx_hash", "admin_message_id", "admin_id", "confirmation_admin_id", "confirmation_started_at"},
    "payout_admin_sessions": {"admin_id", "request_id", "started_at"},
    "bot_groups": {"chat_id", "title", "chat_type", "bot_status", "added_by", "updated_at"},
    "wallet_monitor_state": {"wallet_id", "last_txid"},
    "bot_fsm_state": {"storage_key", "state", "data", "updated_at"},
    "telegram_update_receipts": {"update_id", "received_at", "processed_at", "status"},
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Path to an existing database COPY")
    args = parser.parse_args()
    source = args.db.expanduser().resolve()
    if not source.is_file():
        print(json.dumps({"status": "fail", "error": f"Database file not found: {source}"}, ensure_ascii=False))
        return 2

    try:
        uri = source.as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=10)
        try:
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing_tables = sorted(set(REQUIRED_COLUMNS) - tables)
            missing_columns = {}
            for table in sorted(set(REQUIRED_COLUMNS) & tables):
                columns = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
                missing = sorted(REQUIRED_COLUMNS[table] - columns)
                if missing:
                    missing_columns[table] = missing
            counts = {
                table: int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                for table in sorted(set(REQUIRED_COLUMNS) & tables)
            }
            unique_event_key = False
            if "transactions" in tables:
                for index in con.execute("PRAGMA index_list('transactions')"):
                    if int(index[2]):
                        index_name = str(index[1]).replace('"', '""')
                        indexed_columns = [row[2] for row in con.execute(f'PRAGMA index_info("{index_name}")')]
                        if indexed_columns == ["event_key"]:
                            unique_event_key = True
                            break
        finally:
            con.close()
        missing_constraints = [] if unique_event_key else ["transactions.event_key must be unique"]
        ok = integrity == "ok" and not missing_tables and not missing_columns and not missing_constraints
        report = {
            "status": "pass" if ok else "fail",
            "database": str(source),
            "read_only": True,
            "integrity_check": integrity,
            "missing_tables": missing_tables,
            "missing_columns": missing_columns,
            "missing_constraints": missing_constraints,
            "row_counts": counts,
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 2
    except sqlite3.Error as exc:
        print(json.dumps({"status": "fail", "database": str(source), "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
