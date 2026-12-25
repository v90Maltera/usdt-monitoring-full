#!/usr/bin/env python3
"""Merge the repository's current SQLite database into an existing Supabase DB.

Fail-closed and additive: never deletes target rows. The whole merge is one
PostgreSQL transaction, so any validation/conflict error rolls everything back.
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

TABLES = (
    "settings", "wallets", "expenses", "expense_requests", "payout_requests",
    "payout_admin_sessions", "transactions", "wallet_monitor_state",
    "bot_groups", "bot_fsm_state", "telegram_update_receipts",
)
IDENTITY_TABLES = ("wallets", "expenses", "expense_requests", "payout_requests", "transactions")
REQUIRED = {
    "wallets": {"id", "name", "address", "added_at", "group_id", "blockchain_balance", "balance_updated_at"},
    "transactions": {"id", "wallet_id", "txid", "event_key", "from_address", "to_address", "amount", "block_timestamp", "notified"},
    "expenses": {"id", "wallet_id", "amount", "currency", "category", "note", "created_at", "created_by", "created_by_name", "group_id"},
    "expense_requests": {"id", "group_id", "requester_id", "requester_name", "amount", "note", "wallet_id", "screenshot_file_id", "status", "created_at", "decided_at", "decided_by", "expense_id", "admin_message_ids"},
    "payout_requests": {"id", "source_chat_id", "source_chat_title", "requester_id", "requester_name", "requester_username", "wallet_address", "amount", "purpose", "status", "created_at", "paid_at", "screenshot_file_id", "tx_hash", "admin_message_id", "admin_id", "confirmation_admin_id", "confirmation_started_at"},
}
PK = {
    "settings": ("key",), "wallets": ("id",), "expenses": ("id",),
    "expense_requests": ("id",), "payout_requests": ("id",),
    "payout_admin_sessions": ("admin_id",), "transactions": ("id",),
    "wallet_monitor_state": ("wallet_id",), "bot_groups": ("chat_id",),
    "bot_fsm_state": ("storage_key",), "telegram_update_receipts": ("update_id",),
}


def qident(name: str):
    return sql.Identifier(name)


def source_columns(conn, table):
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def rows(conn, table, columns):
    quoted = ", ".join('"' + c.replace('"', '""') + '"' for c in columns)
    cur = conn.execute(f'SELECT {quoted} FROM "{table}"')
    while True:
        batch = cur.fetchmany(500)
        if not batch:
            break
        for row in batch:
            yield dict(zip(columns, row))


def target_count(dst, table):
    return dst.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(qident(table))).fetchone()[0]


def upsert(dst, table, record, pk_cols, *, omit=()):
    cols = [c for c in record if c not in omit]
    pk = [c for c in pk_cols if c in cols]
    update_cols = [c for c in cols if c not in pk]
    if not pk:
        raise RuntimeError(f"No primary key columns available for {table}")
    stmt = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        qident(table),
        sql.SQL(", ").join(map(qident, cols)),
        sql.SQL(", ").join(sql.Placeholder() for _ in cols),
    )
    if update_cols:
        stmt += sql.SQL(" ON CONFLICT ({}) DO UPDATE SET {}").format(
            sql.SQL(", ").join(map(qident, pk)),
            sql.SQL(", ").join(sql.SQL("{}=EXCLUDED.{}").format(qident(c), qident(c)) for c in update_cols),
        )
    else:
        stmt += sql.SQL(" ON CONFLICT ({}) DO NOTHING").format(sql.SQL(", ").join(map(qident, pk)))
    dst.execute(stmt, tuple(record[c] for c in cols))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    args = ap.parse_args()
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL secret is missing")
    path = Path(args.db)
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("Source SQLite file is missing or empty")

    src = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    report = {"source": path.name, "integrity_check": None, "tables": {}, "wallet_id_mapping": "omitted"}
    try:
        integrity = src.execute("PRAGMA integrity_check").fetchone()[0]
        report["integrity_check"] = integrity
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")

        available = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )}
        extra = available - set(TABLES)
        if extra:
            raise RuntimeError("Unmapped SQLite tables: " + ", ".join(sorted(extra)))
        unsupported = src.execute(
            "SELECT type,name FROM sqlite_master WHERE type IN ('view','trigger') AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if unsupported:
            raise RuntimeError("SQLite contains unsupported views/triggers")

        for table, required in REQUIRED.items():
            if table not in available:
                raise RuntimeError(f"Required SQLite table missing: {table}")
            missing = required - set(source_columns(src, table))
            if missing:
                raise RuntimeError(f"{table} missing columns: {', '.join(sorted(missing))}")

        for table in ("expense_requests", "payout_requests"):
            if "screenshot_file_id" in source_columns(src, table):
                n = src.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE screenshot_file_id LIKE ?', ("local:%",)
                ).fetchone()[0]
                if n:
                    raise RuntimeError(f"{table} contains {n} local: proof references; migrate proofs before syncing")

        duplicate = src.execute(
            "SELECT 1 FROM transactions GROUP BY event_key HAVING COUNT(*)>1 LIMIT 1"
        ).fetchone()
        if duplicate:
            raise RuntimeError("Source has duplicate transaction event_key values")

        with psycopg.connect(dsn, sslmode="require", connect_timeout=20, prepare_threshold=None) as dst:
            with dst.transaction():
                target_columns = {}
                before = {}
                for table in TABLES:
                    exists = dst.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()[0]
                    if not exists:
                        raise RuntimeError(f"Supabase table missing: {table}; refusing implicit schema changes")
                    target_columns[table] = [r[0] for r in dst.execute(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position",
                        (table,),
                    )]
                    before[table] = target_count(dst, table)

                for table in available:
                    unknown = set(source_columns(src, table)) - set(target_columns[table])
                    if unknown:
                        raise RuntimeError(f"{table} has unmapped columns: {', '.join(sorted(unknown))}")

                # Wallet IDs are remapped by unique address so references survive
                # when the two databases assigned different identity values.
                wallet_map = {}
                wallet_cols = source_columns(src, "wallets")
                for rec in rows(src, "wallets", wallet_cols):
                    found = dst.execute("SELECT id FROM wallets WHERE address=%s", (rec["address"],)).fetchone()
                    if found:
                        target_id = found[0]
                        values = dict(rec)
                        values["id"] = target_id
                        upsert(dst, "wallets", values, ("id",))
                    else:
                        id_collision = dst.execute("SELECT address FROM wallets WHERE id=%s", (rec["id"],)).fetchone()
                        if id_collision:
                            values = dict(rec)
                            values.pop("id")
                            target_id = dst.execute(
                                "INSERT INTO wallets (name,address,added_at,group_id,blockchain_balance,balance_updated_at) "
                                "VALUES (%(name)s,%(address)s,%(added_at)s,%(group_id)s,%(blockchain_balance)s,%(balance_updated_at)s) RETURNING id",
                                values,
                            ).fetchone()[0]
                        else:
                            upsert(dst, "wallets", dict(rec), ("id",))
                            target_id = rec["id"]
                    wallet_map[int(rec["id"])] = int(target_id)

                stats = {"wallets": {"source": len(wallet_map), "mapped": len(wallet_map)}}
                # Historical records may reference wallets that were deleted from
                # the source DB. Preserve the financial/request row, but clear
                # only the dangling optional wallet link rather than inventing a
                # mapping to an unrelated wallet.
                orphan_wallet_references = []

                # Tables with stable record IDs are updated by ID and never deleted.
                for table in ("expenses", "expense_requests", "payout_requests"):
                    cols = source_columns(src, table)
                    inserted_or_updated = 0
                    for rec in rows(src, table, cols):
                        values = dict(rec)
                        if "wallet_id" in values and values["wallet_id"] is not None:
                            old = int(values["wallet_id"])
                            if old not in wallet_map:
                                orphan_wallet_references.append({
                                    "table": table, "row_id": values.get("id"),
                                    "source_wallet_id": old,
                                })
                                values["wallet_id"] = None
                            else:
                                values["wallet_id"] = wallet_map[old]
                        upsert(dst, table, values, ("id",))
                        inserted_or_updated += 1
                    stats[table] = {"source_rows_merged": inserted_or_updated}

                # Transactions use event_key as their natural identity. If an
                # unrelated target row occupies the incoming numeric ID, let
                # PostgreSQL allocate a fresh ID rather than dropping the event.
                cols = source_columns(src, "transactions")
                tx_merged = 0
                for rec in rows(src, "transactions", cols):
                    values = dict(rec)
                    if values["wallet_id"] is not None:
                        old = int(values["wallet_id"])
                        if old not in wallet_map:
                            orphan_wallet_references.append({
                                "table": "transactions", "row_id": values.get("id"),
                                "source_wallet_id": old,
                            })
                            values["wallet_id"] = None
                        else:
                            values["wallet_id"] = wallet_map[old]
                    existing = dst.execute("SELECT id FROM transactions WHERE event_key=%s", (values["event_key"],)).fetchone()
                    if existing:
                        values["id"] = existing[0]
                        upsert(dst, "transactions", values, ("event_key",))
                    else:
                        collision = dst.execute("SELECT event_key FROM transactions WHERE id=%s", (values["id"],)).fetchone()
                        if collision:
                            values.pop("id")
                            names = list(values)
                            dst.execute(
                                sql.SQL("INSERT INTO transactions ({}) VALUES ({})").format(
                                    sql.SQL(", ").join(map(qident, names)),
                                    sql.SQL(", ").join(sql.Placeholder() for _ in names),
                                ),
                                tuple(values[n] for n in names),
                            )
                        else:
                            upsert(dst, "transactions", values, ("id",))
                    tx_merged += 1
                stats["transactions"] = {"source_rows_merged": tx_merged}

                # Volatile monitor cursor state belongs to a wallet. If its source
                # wallet was deleted, skip only that orphan cursor: there is no
                # valid target wallet to attach it to, and the cursor is rebuildable.
                if "wallet_monitor_state" in available:
                    cols = source_columns(src, "wallet_monitor_state")
                    n = 0
                    skipped_orphans = 0
                    for rec in rows(src, "wallet_monitor_state", cols):
                        wid = int(rec["wallet_id"])
                        if wid not in wallet_map:
                            orphan_wallet_references.append({
                                "table": "wallet_monitor_state", "row_id": wid,
                                "source_wallet_id": wid, "action": "skipped_orphan_monitor_cursor",
                            })
                            skipped_orphans += 1
                            continue
                        upsert(dst, "wallet_monitor_state", {"wallet_id": wallet_map[wid], "last_txid": rec["last_txid"]}, ("wallet_id",))
                        n += 1
                    stats["wallet_monitor_state"] = {
                        "source_rows_merged": n, "orphan_rows_skipped": skipped_orphans,
                    }

                # Remaining tables are merged only when present in the source.
                for table in ("settings", "payout_admin_sessions", "bot_groups", "bot_fsm_state", "telegram_update_receipts"):
                    if table not in available:
                        continue
                    cols = source_columns(src, table)
                    n = 0
                    for rec in rows(src, table, cols):
                        upsert(dst, table, dict(rec), PK[table])
                        n += 1
                    stats[table] = {"source_rows_merged": n}

                # Keep identity sequences ahead of all preserved/generated IDs.
                for table in IDENTITY_TABLES:
                    dst.execute(
                        "SELECT setval(pg_get_serial_sequence(%s,'id'), GREATEST(COALESCE((SELECT MAX(id) FROM " + table + "),0),1), "
                        "COALESCE((SELECT MAX(id) FROM " + table + "),0)>0)",
                        (f"public.{table}",),
                    )

                after = {t: target_count(dst, t) for t in TABLES}
                report["tables"] = {
                    t: {"before": before[t], "after": after[t], "delta": after[t] - before[t],
                        "source_rows": src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] if t in available else 0}
                    for t in TABLES
                }
                report["merge_stats"] = stats
                report["orphan_wallet_references"] = orphan_wallet_references
                report["orphan_wallet_reference_count"] = len(orphan_wallet_references)
                report["target_rows_before"] = sum(before.values())
                report["target_rows_after"] = sum(after.values())
                report["deleted_rows"] = 0
            print(json.dumps({"status": "success", **report}, ensure_ascii=False, indent=2))
    finally:
        src.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SYNC FAILED (transaction rolled back): {exc}", file=sys.stderr)
        raise SystemExit(1)
