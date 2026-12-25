#!/usr/bin/env python3
"""One-way, fail-closed SQLite -> Supabase PostgreSQL data migration.

The source database is opened read-only. The destination must be empty. The
script never deletes or updates source rows and refuses to merge into a
non-empty Supabase schema.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
TABLES = (
    "settings",
    "wallets",
    "bot_groups",
    "expenses",
    "expense_requests",
    "payout_requests",
    "payout_admin_sessions",
    "transactions",
    "wallet_monitor_state",
    "bot_fsm_state",
    "telegram_update_receipts",
)
IDENTITY_TABLES = ("wallets", "expenses", "expense_requests", "payout_requests", "transactions")
REQUIRED_SOURCE = {
    "wallets": {"id", "name", "address", "added_at", "group_id", "blockchain_balance", "balance_updated_at"},
    "transactions": {"id", "wallet_id", "txid", "event_key", "from_address", "to_address", "amount", "block_timestamp", "notified"},
    "expenses": {"id", "wallet_id", "amount", "currency", "category", "note", "created_at", "created_by", "created_by_name", "group_id"},
    "expense_requests": {"id", "group_id", "requester_id", "requester_name", "amount", "note", "wallet_id", "screenshot_file_id", "status", "created_at", "decided_at", "decided_by", "expense_id", "admin_message_ids"},
    "payout_requests": {"id", "source_chat_id", "source_chat_title", "requester_id", "requester_name", "requester_username", "wallet_address", "amount", "purpose", "status", "created_at", "paid_at", "screenshot_file_id", "tx_hash", "admin_message_id", "admin_id", "confirmation_admin_id", "confirmation_started_at"},
}


def source_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row["name"] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]


def main() -> int:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Copy existing SQLite data into an empty Supabase PostgreSQL database.")
    parser.add_argument("--db", required=True, help="Path to the already-migrated SQLite database copy")
    args = parser.parse_args()

    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        parser.error("Set DATABASE_URL in the environment (Supabase transaction-pooler connection string).")
    source_path = Path(args.db).expanduser().resolve()
    if not source_path.is_file():
        parser.error(f"SQLite source file does not exist: {source_path}")

    source_uri = source_path.as_uri() + "?mode=ro"
    source = sqlite3.connect(source_uri, uri=True)
    source.row_factory = sqlite3.Row
    target = None
    try:
        integrity = source.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")

        available = {
            row["name"] for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        missing_tables = {"wallets", "transactions", "expenses", "expense_requests", "payout_requests"} - available
        if missing_tables:
            raise RuntimeError(
                "Source DB is missing required tables: " + ", ".join(sorted(missing_tables)) +
                ". Run deploy/migrate_database.py on a COPY of the SQLite DB first."
            )

        unhandled_tables = available - set(TABLES)
        if unhandled_tables:
            raise RuntimeError(
                "Source DB contains tables not represented in the PostgreSQL schema: "
                + ", ".join(sorted(unhandled_tables)) + ". Refusing to leave source data behind."
            )

        unsupported_objects = source.execute(
            "SELECT type,name FROM sqlite_master "
            "WHERE type IN ('view','trigger') AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if unsupported_objects:
            names = [f"{row['type']}:{row['name']}" for row in unsupported_objects]
            raise RuntimeError(
                "Source DB contains views/triggers not represented in PostgreSQL: "
                + ", ".join(names) + ". Refusing to omit database objects."
            )

        for table, required in REQUIRED_SOURCE.items():
            missing = required - set(source_columns(source, table))
            if missing:
                raise RuntimeError(
                    f"Source table {table} is missing columns: {', '.join(sorted(missing))}. "
                    "Run deploy/migrate_database.py on a COPY of the SQLite DB first."
                )

        for table in ("expense_requests", "payout_requests"):
            if "screenshot_file_id" in source_columns(source, table):
                local_refs = source.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE screenshot_file_id LIKE ?',
                    ("local:%",),
                ).fetchone()[0]
                if local_refs:
                    raise RuntimeError(
                        f"{table} still contains {local_refs} local screenshot/proof references. "
                        "Run deploy/serverless/migrate_local_proofs_to_telegram.py on this SQLite COPY first."
                    )

        duplicate = source.execute(
            "SELECT event_key, COUNT(*) AS n FROM transactions GROUP BY event_key HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone()
        if duplicate:
            raise RuntimeError("Source transactions contain duplicate event_key values; migrate/repair the SQLite copy first.")

        schema_path = ROOT / "deploy" / "serverless" / "schema.sql"
        schema_sql = schema_path.read_text(encoding="utf-8")
        target = psycopg.connect(dsn, sslmode="require", connect_timeout=15, prepare_threshold=None)
        with target.transaction():
            for statement in schema_sql.split(";"):
                statement = statement.strip()
                if statement:
                    target.execute(statement)

            for table in TABLES:
                exists = target.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name=%s",
                    (table,),
                ).fetchone()
                if not exists:
                    raise RuntimeError(f"Destination schema is missing table {table}.")
                count = target.execute(
                    sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(table))
                ).fetchone()[0]
                if count:
                    raise RuntimeError(
                        f"Destination table {table} already contains {count} rows. "
                        "Migration is intentionally fail-closed; use a new empty Supabase project."
                    )

            copied: dict[str, int] = {}
            for table in TABLES:
                if table not in available:
                    copied[table] = 0
                    continue
                src_cols = source_columns(source, table)
                dst_cols = [
                    row[0] for row in target.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema=current_schema() AND table_name=%s ORDER BY ordinal_position",
                        (table,),
                    ).fetchall()
                ]
                unmapped_columns = sorted(set(src_cols) - set(dst_cols))
                if unmapped_columns:
                    raise RuntimeError(
                        f"Source table {table} has columns not represented in the target schema: "
                        + ", ".join(unmapped_columns) + ". Refusing to discard source data."
                    )
                columns = [name for name in src_cols if name in dst_cols]
                if not columns:
                    copied[table] = 0
                    continue
                query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                    sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                )
                quoted_columns = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
                source_rows = source.execute(f'SELECT {quoted_columns} FROM "{table}"')
                batch = []
                copied_count = 0
                while True:
                    rows = source_rows.fetchmany(500)
                    if not rows:
                        break
                    batch = [tuple(row[name] for name in columns) for row in rows]
                    target.cursor().executemany(query, batch)
                    copied_count += len(batch)
                copied[table] = copied_count

            sequence_values: dict[str, int] = {}
            for table in IDENTITY_TABLES:
                max_id = source.execute(f'SELECT COALESCE(MAX(id),0) FROM "{table}"').fetchone()[0]
                try:
                    saved_sequence = source.execute(
                        "SELECT seq FROM sqlite_sequence WHERE name=?", (table,)
                    ).fetchone()
                    source_seq = int(saved_sequence[0]) if saved_sequence else 0
                except sqlite3.OperationalError:
                    source_seq = 0
                next_value = max(int(max_id or 0), source_seq)
                sequence_values[table] = next_value
                target.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, 'id'), %s, %s)",
                    (f"public.{table}", max(1, next_value), next_value > 0),
                )

            for table, expected in copied.items():
                actual = target.execute(
                    sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(table))
                ).fetchone()[0]
                if actual != expected:
                    raise RuntimeError(f"Verification failed for {table}: copied={expected}, destination={actual}")

        print(json.dumps({
            "status": "ok",
            "source": str(source_path),
            "integrity_check": integrity,
            "copied_rows": copied,
            "identity_sequence_values": sequence_values,
            "total_rows": sum(copied.values()),
            "source_unchanged": True,
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        source.close()
        if target is not None:
            target.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"MIGRATION FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
