#!/usr/bin/env python3
"""Back up and apply the bot's additive SQLite schema migrations without starting polling."""
from __future__ import annotations

import argparse
import ast
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def online_backup(source: Path, destination: Path) -> None:
    if destination.exists():
        raise FileExistsError(f"Backup destination already exists: {destination}")
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=15)
    try:
        dst = sqlite3.connect(destination, timeout=15)
    except Exception:
        src.close()
        raise
    backup_error = None
    try:
        src.backup(dst)
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"Backup integrity check failed: {integrity}")
    except Exception as exc:
        backup_error = exc
    finally:
        dst.close()
        src.close()
    if backup_error is not None:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise backup_error
    if sys.platform != "win32":
        destination.chmod(0o600)


def validate_existing_database(source: Path) -> None:
    con = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    if integrity != "ok":
        raise RuntimeError(f"Source database integrity check failed: {integrity}")
    # The original monitor database always has wallets and transactions.
    # Refuse to turn an empty/new SQLite file into a fresh application database.
    required = {"wallets", "transactions"}
    if not required.issubset(tables):
        raise RuntimeError(f"Not an existing monitoring database; missing core tables: {sorted(required - tables)}")


def apply_bot_init_db(source: Path) -> None:
    bot_source = ROOT / "bot" / "botTTT_ux_update.py"
    tree = ast.parse(bot_source.read_text(encoding="utf-8"), filename=str(bot_source))
    required = {"db", "init_db"}
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in required]
    found = {node.name for node in nodes}
    if found != required:
        raise RuntimeError(f"Could not locate bot schema functions: {sorted(required - found)}")
    namespace = {"sqlite3": sqlite3, "DB_PATH": str(source), "os": os}
    module = ast.Module(body=nodes, type_ignores=[])
    # A serverless DATABASE_URL may be present in the developer's .env. This
    # migration must always operate on the SQLite COPY passed via --db.
    saved_database_url = os.environ.pop("DATABASE_URL", None)
    try:
        exec(compile(module, str(bot_source), "exec"), namespace)
        namespace["init_db"]()
    finally:
        if saved_database_url is not None:
            os.environ["DATABASE_URL"] = saved_database_url


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Existing database COPY; original is backed up before migration")
    args = parser.parse_args()
    source = args.db.expanduser().resolve()
    if not source.is_file():
        print(json.dumps({"status": "fail", "error": f"Database file not found: {source}"}, ensure_ascii=False))
        return 2
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    backup = source.with_name(f"{source.stem}.before-migration-{stamp}{source.suffix}")
    try:
        validate_existing_database(source)
        online_backup(source, backup)
        apply_bot_init_db(source)
        result = subprocess.run(
            [sys.executable, str(ROOT / "deploy" / "preflight.py"), "--db", str(source)],
            capture_output=True, text=True, check=False,
        )
        report = json.loads(result.stdout) if result.stdout.strip() else {"status": "fail", "error": result.stderr.strip()}
        report.update({"migration_backup": str(backup), "migration_applied": True})
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if result.returncode == 0 else 2
    except Exception as exc:
        print(json.dumps({"status": "fail", "database": str(source), "migration_backup": str(backup) if backup.exists() else None, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
