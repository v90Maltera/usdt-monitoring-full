#!/usr/bin/env python3
"""Create a consistent SQLite online-backup copy without modifying the source."""
import argparse
import os
import sqlite3
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('source', type=Path, help='Existing majestic_usdt.sqlite3')
parser.add_argument('destination', type=Path, help='New database path; must not exist')
args = parser.parse_args()
source = args.source.expanduser().resolve()
destination = args.destination.expanduser().resolve()
if not source.is_file():
    raise SystemExit(f'Source database not found: {source}')
if destination.exists():
    raise SystemExit(f'Destination already exists; refusing to overwrite: {destination}')
destination.parent.mkdir(parents=True, exist_ok=True)
src = sqlite3.connect(f'file:{source}?mode=ro', uri=True)
dst = sqlite3.connect(destination)
try:
    src.backup(dst)
    integrity = dst.execute('PRAGMA integrity_check').fetchone()[0]
    if integrity != 'ok':
        raise SystemExit(f'Backup integrity check failed: {integrity}')
finally:
    dst.close()
    src.close()
if os.name != 'nt':
    destination.chmod(0o600)
print(f'Backup copy created: {destination}')
print('PRAGMA integrity_check: ok')
print('Original database was not modified.')
