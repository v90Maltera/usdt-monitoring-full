"""Small SQLite-compatible DB facade for the existing bot/API SQL on PostgreSQL.

The facade intentionally supports only SQL patterns used by this repository. It is
not a general SQLite emulator. Local development keeps using sqlite3; Vercel uses
Supabase Postgres when DATABASE_URL is configured.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from typing import Any, Iterable

import psycopg
from psycopg import errors
from psycopg.rows import tuple_row


class HybridRow(Mapping):
    """Row supporting both sqlite3.Row-style integer and name indexing."""

    def __init__(self, names: list[str], values: tuple[Any, ...]):
        self._names = names
        self._values = values
        self._mapping = dict(zip(names, values))

    def __getitem__(self, key: str | int) -> Any:
        return self._values[key] if isinstance(key, int) else self._mapping[key]

    def __iter__(self):
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


class CompatCursor:
    def __init__(self, cursor, *, lastrowid: int | None = None):
        self._cursor = cursor
        self._lastrowid = lastrowid
        self._names = [item.name for item in (cursor.description or ())]
        self._buffer: list[HybridRow] = []

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> int | None:
        if self._lastrowid is None and self._cursor.description:
            row = self.fetchone()
            if row is not None and "id" in row:
                self._lastrowid = int(row["id"])
        return self._lastrowid

    def _wrap(self, values):
        return None if values is None else HybridRow(self._names, values)

    def fetchone(self):
        if self._buffer:
            return self._buffer.pop(0)
        return self._wrap(self._cursor.fetchone())

    def fetchall(self):
        rows = self._buffer + [self._wrap(row) for row in self._cursor.fetchall()]
        self._buffer = []
        return rows

    def fetchmany(self, size: int = 1):
        rows = self.fetchall()
        self._buffer = rows[size:] + self._buffer
        return rows[:size]

    def __iter__(self):
        return iter(self.fetchall())


class PostgresCompatConnection:
    """Translate the limited SQLite SQL dialect used by the bot into PostgreSQL."""

    _ID_TABLES = {"wallets", "expenses", "expense_requests", "payout_requests", "transactions"}

    def __init__(self, dsn: str, *, readonly: bool = False):
        self._conn = psycopg.connect(
            dsn,
            sslmode="require",
            connect_timeout=10,
            prepare_threshold=None,
            row_factory=tuple_row,
        )
        self._readonly = readonly
        if readonly:
            self._conn.read_only = True

    @staticmethod
    def _pragma(sql: str) -> str | None:
        match = re.fullmatch(r'\s*PRAGMA\s+table_info\s*\(\s*["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*\)\s*;?\s*', sql, re.I)
        if match:
            table = match.group(1)
            return (
                "SELECT (ordinal_position - 1)::int AS cid, column_name AS name, "
                "data_type AS type, CASE WHEN is_nullable='NO' THEN 1 ELSE 0 END AS notnull, "
                "column_default AS dflt_value, 0::int AS pk "
                "FROM information_schema.columns WHERE table_schema=current_schema() "
                "AND table_name=%s ORDER BY ordinal_position"
            )
        match = re.fullmatch(r'\s*PRAGMA\s+index_list\s*\(\s*["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*\)\s*;?\s*', sql, re.I)
        if match:
            return (
                "SELECT row_number() OVER (ORDER BY indexname)::int AS seq, indexname AS name, "
                "CASE WHEN indexdef ILIKE '%UNIQUE%' THEN 1 ELSE 0 END AS "unique", "
                "'c'::text AS origin, 0::int AS partial FROM pg_indexes "
                "WHERE schemaname=current_schema() AND tablename=%s ORDER BY indexname"
            )
        if re.fullmatch(r'\s*PRAGMA\s+integrity_check\s*;?\s*', sql, re.I):
            return "SELECT 'ok'::text AS integrity_check"
        if re.fullmatch(r'\s*PRAGMA\s+(foreign_keys|busy_timeout|query_only)(\s*=\s*\d+)?\s*;?\s*', sql, re.I):
            return "SELECT 1 AS pragma_noop"
        return None

    @staticmethod
    def _translate(sql: str) -> tuple[str, bool]:
        original = sql.strip()
        pragma = PostgresCompatConnection._pragma(original)
        if pragma:
            return pragma, "?" not in pragma

        table_info = re.search(
            r"SELECT\s+1\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*\?",
            original,
            re.I,
        )
        if table_info:
            return (
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_type='BASE TABLE' AND table_name=%s",
                True,
            )

        if re.search(r"FROM\s+sqlite_master", original, re.I):
            return (
                "SELECT table_name AS name FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_type='BASE TABLE' "
                "AND table_name NOT LIKE 'sqlite_%' ORDER BY table_name",
                False,
            )

        sql_text = original
        sql_text = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
                          "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", sql_text, flags=re.I)
        sql_text = re.sub(r"^BEGIN\s+IMMEDIATE\s*;?$", "BEGIN", sql_text, flags=re.I)

        # The monitor uses REPLACE only for the single-row-per-wallet cursor table.
        if re.match(r"INSERT\s+OR\s+REPLACE\s+INTO\s+wallet_monitor_state\b", sql_text, re.I):
            sql_text = re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO", "INSERT INTO", sql_text, count=1, flags=re.I)
            sql_text += " ON CONFLICT (wallet_id) DO UPDATE SET last_txid=EXCLUDED.last_txid"
        else:
            ignore_insert = bool(re.match(r"INSERT\s+OR\s+IGNORE\s+INTO\b", sql_text, re.I))
            if ignore_insert:
                sql_text = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", sql_text, count=1, flags=re.I)
                sql_text += " ON CONFLICT DO NOTHING"

        # SQL in this codebase uses qmark parameters and does not put question
        # marks inside string literals.
        sql_text = sql_text.replace("?", "%s")
        return sql_text, False

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> CompatCursor:
        translated, _ = self._translate(sql)
        is_insert = bool(re.match(r"\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", translated, re.I))
        table_match = re.match(r"\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", translated, re.I)
        table = table_match.group(1).lower() if table_match else ""
        has_returning = bool(re.search(r"\bRETURNING\b", translated, re.I))
        add_returning = is_insert and table in self._ID_TABLES and not has_returning
        if add_returning:
            translated += " RETURNING id"
        cur = self._conn.cursor()
        try:
            cur.execute(translated, tuple(params or ()))
            return CompatCursor(cur)
        except errors.IntegrityError as exc:
            cur.close()
            raise sqlite3.IntegrityError(str(exc)) from exc
        except errors.Error as exc:
            cur.close()
            raise sqlite3.Error(str(exc)) from exc

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()
        return False


def connect_postgres(dsn: str, *, readonly: bool = False) -> PostgresCompatConnection:
    if not dsn or not dsn.strip():
        raise RuntimeError("DATABASE_URL is required for the serverless PostgreSQL backend")
    return PostgresCompatConnection(dsn.strip(), readonly=readonly)
