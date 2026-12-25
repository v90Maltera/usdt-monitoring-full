"""Small SQLite-compatible DB facade for this project's PostgreSQL deployment.

It deliberately implements only the SQLite SQL constructs used by the existing
bot/API. Local development continues to use sqlite3.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from typing import Any, Iterable

import psycopg
from psycopg.rows import tuple_row


class HybridRow(Mapping):
    """Supports both sqlite3.Row-style integer and column-name indexing."""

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
    def __init__(self, cursor):
        self._cursor = cursor
        self._names = [item.name for item in (cursor.description or ())]
        self._lastrowid: int | None = None
        self._lastrowid_loaded = False

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> int | None:
        if not self._lastrowid_loaded:
            self._lastrowid_loaded = True
            if self._cursor.description:
                row = self.fetchone()
                if row is not None and "id" in row:
                    self._lastrowid = int(row["id"])
        return self._lastrowid

    def _wrap(self, values):
        return None if values is None else HybridRow(self._names, values)

    def fetchone(self):
        return self._wrap(self._cursor.fetchone())

    def fetchall(self):
        return [self._wrap(row) for row in self._cursor.fetchall()]

    def fetchmany(self, size: int = 1):
        return [self._wrap(row) for row in self._cursor.fetchmany(size)]

    def __iter__(self):
        return iter(self.fetchall())


class PostgresCompatConnection:
    """Translate the small SQLite dialect subset used by the bot into PostgreSQL."""

    _ID_TABLES = {"wallets", "expenses", "expense_requests", "payout_requests", "transactions"}

    def __init__(self, dsn: str, *, readonly: bool = False):
        self._conn = psycopg.connect(
            dsn,
            sslmode="require",
            connect_timeout=10,
            prepare_threshold=None,
            row_factory=tuple_row,
        )
        if readonly:
            self._conn.read_only = True

    @staticmethod
    def _pragma(sql: str) -> str | None:
        match = re.fullmatch(
            r'\s*PRAGMA\s+table_info\s*\(\s*["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*\)\s*;?\s*',
            sql, re.I,
        )
        if match:
            table = match.group(1)
            return (
                "SELECT (c.ordinal_position - 1)::int AS cid, c.column_name AS name, "
                'c.data_type AS type, CASE WHEN c.is_nullable=\'NO\' THEN 1 ELSE 0 END AS "notnull", '
                "c.column_default AS dflt_value, "
                "CASE WHEN EXISTS (SELECT 1 FROM pg_constraint con "
                "JOIN pg_class rel ON rel.oid=con.conrelid "
                "JOIN pg_namespace ns ON ns.oid=rel.relnamespace "
                "JOIN pg_attribute att ON att.attrelid=rel.oid AND att.attnum=ANY(con.conkey) "
                "WHERE con.contype='p' AND ns.nspname=current_schema() "
                f"AND rel.relname='{table}' AND att.attname=c.column_name) THEN 1 ELSE 0 END AS pk "
                "FROM information_schema.columns c WHERE c.table_schema=current_schema() "
                f"AND c.table_name='{table}' ORDER BY c.ordinal_position"
            )
        match = re.fullmatch(
            r'\s*PRAGMA\s+index_list\s*\(\s*["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*\)\s*;?\s*',
            sql, re.I,
        )
        if match:
            table = match.group(1)
            return (
                'SELECT row_number() OVER (ORDER BY indexname)::int AS seq, indexname AS name, '
                'CASE WHEN indexdef ILIKE \'%UNIQUE%\' THEN 1 ELSE 0 END AS "unique", '
                "'c'::text AS origin, 0::int AS partial FROM pg_indexes "
                f"WHERE schemaname=current_schema() AND tablename='{table}' ORDER BY indexname"
            )
        if re.fullmatch(r'\s*PRAGMA\s+integrity_check\s*;?\s*', sql, re.I):
            return "SELECT 'ok'::text AS integrity_check"
        if re.fullmatch(r'\s*PRAGMA\s+(foreign_keys|busy_timeout|query_only)(\s*=\s*[A-Za-z0-9_]+)?\s*;?\s*', sql, re.I):
            return "SELECT 1 AS pragma_noop"
        return None

    @classmethod
    def _translate(cls, sql: str) -> str:
        original = sql.strip()
        pragma = cls._pragma(original)
        if pragma:
            return pragma

        if re.search(
            r"SELECT\s+1\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*\?",
            original, re.I,
        ):
            return (
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_type='BASE TABLE' AND table_name=%s"
            )

        if re.search(r"FROM\s+sqlite_master", original, re.I):
            return (
                "SELECT table_name AS name FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_type='BASE TABLE' "
                "AND table_name NOT LIKE 'sqlite_%' ORDER BY table_name"
            )

        sql_text = original
        sql_text = re.sub(
            r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
            "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
            sql_text, flags=re.I,
        )
        sql_text = re.sub(r"^BEGIN\s+IMMEDIATE\s*;?$", "BEGIN", sql_text, flags=re.I)
        if re.match(r"CREATE\s+TABLE\b", sql_text, re.I):
            # SQLite INTEGER columns map to BIGINT in the Supabase schema.
            sql_text = re.sub(r"\bINTEGER\b", "BIGINT", sql_text, flags=re.I)

        if re.match(r"INSERT\s+OR\s+REPLACE\s+INTO\s+wallet_monitor_state\b", sql_text, re.I):
            sql_text = re.sub(
                r"INSERT\s+OR\s+REPLACE\s+INTO", "INSERT INTO", sql_text, count=1, flags=re.I
            )
            sql_text += " ON CONFLICT (wallet_id) DO UPDATE SET last_txid=EXCLUDED.last_txid"
        elif re.match(r"INSERT\s+OR\s+IGNORE\s+INTO\b", sql_text, re.I):
            sql_text = re.sub(
                r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", sql_text, count=1, flags=re.I
            )
            sql_text += " ON CONFLICT DO NOTHING"

        # All parameterized SQL in this project uses qmark placeholders.
        return sql_text.replace("?", "%s")

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> CompatCursor:
        translated = self._translate(sql)
        match = re.match(r"\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", translated, re.I)
        if match and match.group(1).lower() in self._ID_TABLES and not re.search(r"\bRETURNING\b", translated, re.I):
            translated += " RETURNING id"
        cur = self._conn.cursor()
        try:
            cur.execute(translated, tuple(params or ()))
            return CompatCursor(cur)
        except psycopg.IntegrityError as exc:
            cur.close()
            raise sqlite3.IntegrityError(str(exc)) from exc
        except psycopg.Error as exc:
            cur.close()
            raise sqlite3.Error(str(exc)) from exc

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]):
        translated = self._translate(sql)
        cur = self._conn.cursor()
        try:
            cur.executemany(translated, [tuple(item) for item in seq_of_params])
            return CompatCursor(cur)
        except psycopg.IntegrityError as exc:
            cur.close()
            raise sqlite3.IntegrityError(str(exc)) from exc
        except psycopg.Error as exc:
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
