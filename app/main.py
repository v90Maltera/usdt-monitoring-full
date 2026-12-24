from __future__ import annotations
import hashlib, hmac, json, os, sqlite3, time, urllib.request, urllib.parse
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from datetime import datetime, timezone
from contextlib import contextmanager
from html import escape as html_escape
from dotenv import load_dotenv
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Body, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.responses import FileResponse

APP_DIR = Path(__file__).resolve().parent.parent
RECEIPTS_DIR = APP_DIR / 'private_uploads' / 'expense_receipts'
PAYOUT_PROOFS_DIR = APP_DIR / 'private_uploads' / 'payout_proofs'
load_dotenv(APP_DIR / '.env')
DB_PATH = Path(os.getenv('DB_PATH', str(APP_DIR / 'data' / 'majestic_usdt.sqlite3'))).expanduser()
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
TRONGRID_API_KEY = os.getenv('TRONGRID_API_KEY', '').strip()
USDT_CONTRACT = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t'
LOCAL_DEV_AUTH = os.getenv('LOCAL_DEV_AUTH', 'false').lower() == 'true'
BACKUP_KEEP = max(10, min(1000, int(os.getenv('BACKUP_KEEP', '100'))))
ADMIN_IDS = {int(x) for x in os.getenv('ADMIN_IDS', '').split(',') if x.strip().isdigit()}

app = FastAPI(title='USDT MONITORING API', version='1.0.0', description='Telegram Mini App API sharing the existing USDT monitoring SQLite database')
origins = [x.strip() for x in os.getenv('CORS_ORIGINS', 'http://localhost:5173').split(',') if x.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=['GET','POST','PATCH','DELETE','OPTIONS'], allow_headers=['*'])


def connect() -> sqlite3.Connection:
    if not DB_PATH.is_file():
        raise HTTPException(503, f'Database file not found: {DB_PATH}. Copy the existing majestic_usdt.sqlite3; do not start with an empty database.')
    con = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA query_only=ON')
    return con


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with connect() as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def count_table(con: sqlite3.Connection, name: str) -> int:
    if not table_exists(con, name): return 0
    return int(con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])



def backup_database() -> Path:
    if not DB_PATH.is_file():
        raise HTTPException(503, 'Existing database is missing; refusing to create an empty database')
    folder = APP_DIR / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{DB_PATH.stem}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}.sqlite3"
    src = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True)
    dst = sqlite3.connect(str(target))
    try: src.backup(dst)
    finally: dst.close(); src.close()
    old_backups=sorted(folder.glob(f'{DB_PATH.stem}_*.sqlite3'),key=lambda item:item.stat().st_mtime,reverse=True)
    for old in old_backups[BACKUP_KEEP:]:
        try: old.unlink()
        except OSError: pass
    return target

@contextmanager
def write_connect():
    if not DB_PATH.is_file():
        raise HTTPException(503, 'Existing database is missing; refusing to create an empty database')
    backup_database()
    con = sqlite3.connect(str(DB_PATH), timeout=15, isolation_level='IMMEDIATE')
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA busy_timeout=15000')
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def require_columns(con: sqlite3.Connection, table: str, required: set[str]):
    if not table_exists(con, table): raise HTTPException(409, f'Missing table: {table}')
    actual = {r['name'] for r in con.execute(f'PRAGMA table_info("{table}")')}
    missing = required - actual
    if missing: raise HTTPException(409, f'{table} missing columns: {", ".join(sorted(missing))}')

def valid_tron_address(value: str) -> bool:
    import re
    if not re.fullmatch(r'T[1-9A-HJ-NP-Za-km-z]{33}', value or ''): return False
    alphabet='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    number=0
    try:
        for char in value: number=number*58+alphabet.index(char)
    except ValueError: return False
    decoded=number.to_bytes((number.bit_length()+7)//8,'big') if number else b''
    decoded=(b'\x00' * (len(value)-len(value.lstrip('1'))))+decoded
    if len(decoded)!=25: return False
    payload, checksum=decoded[:-4], decoded[-4:]
    expected=hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    return payload[:1]==b'\x41' and hmac.compare_digest(checksum,expected)


def tron_address_hex(value: str) -> str | None:
    alphabet='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    number=0
    try:
        for char in value: number=number*58+alphabet.index(char)
    except (ValueError, TypeError): return None
    decoded=number.to_bytes((number.bit_length()+7)//8,'big') if number else b''
    decoded=(b'\x00' * (len(value)-len(value.lstrip('1'))))+decoded
    if len(decoded)!=25: return None
    payload,checksum=decoded[:-4],decoded[-4:]
    expected=hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if payload[:1]!=b'\x41' or not hmac.compare_digest(checksum,expected): return None
    return payload.hex().lower()

def normalized_tron_address(value: Any) -> str | None:
    raw=str(value or '').strip()
    if raw.lower().startswith('0x'): raw=raw[2:]
    if len(raw)==42 and raw[:2].lower()=='41' and all(c in '0123456789abcdefABCDEF' for c in raw): return raw.lower()
    if len(raw)==40 and all(c in '0123456789abcdefABCDEF' for c in raw): return ('41'+raw).lower()
    return tron_address_hex(raw)

def verify_tron_payout(txid: str, recipient: str, amount: str) -> None:
    query=urllib.parse.urlencode({'only_confirmed':'true','limit':200})
    quoted_txid=urllib.parse.quote(txid, safe='')
    url=f'https://api.trongrid.io/v1/transactions/{quoted_txid}/events?{query}'
    headers={'Accept':'application/json'}
    if TRONGRID_API_KEY: headers['TRON-PRO-API-KEY']=TRONGRID_API_KEY
    request=urllib.request.Request(url,headers=headers)
    try:
        with urllib.request.urlopen(request,timeout=15) as response: payload=json.loads(response.read().decode('utf-8'))
    except Exception as exc:
        raise HTTPException(503,'Could not verify TXID on TRONGrid. Check network/API key and try again.') from exc
    target=normalized_tron_address(recipient)
    contract=normalized_tron_address(USDT_CONTRACT)
    expected=Decimal(str(amount))
    for event in payload.get('data') or []:
        if str(event.get('transaction_id') or '').lower()!=txid.lower(): continue
        if str(event.get('event_name') or '')!='Transfer': continue
        if normalized_tron_address(event.get('contract_address'))!=contract: continue
        result=event.get('result') or {}
        if normalized_tron_address(result.get('to'))!=target: continue
        try: transferred=Decimal(str(result.get('value'))) / Decimal(10**6)
        except Exception: continue
        if transferred==expected: return
    raise HTTPException(422,'TXID is not a confirmed USDT TRC20 transfer to the requested address for the exact amount')


def positive_amount(value: Any) -> str:
    try:
        n = Decimal(str(value).replace(',', '.'))
        if not n.is_finite() or n <= 0 or max(0, -n.normalize().as_tuple().exponent) > 6: raise ValueError
        formatted=format(n, 'f')
        if len(formatted)>32: raise ValueError
        return formatted
    except Exception: raise HTTPException(422, 'Amount must be a positive decimal')

def verify_telegram_init_data(init_data: str) -> dict[str, Any]:
    if not BOT_TOKEN:
        raise HTTPException(503, 'BOT_TOKEN is not configured on backend')
    try:
        raw_pairs=parse_qsl(init_data,keep_blank_values=True,strict_parsing=True)
        if len({key for key,_ in raw_pairs}) != len(raw_pairs): raise ValueError('duplicate initData key')
        pairs=dict(raw_pairs)
        received_hash=pairs.pop('hash')
        pairs.pop('signature',None)
        if len(received_hash)!=64 or any(c not in '0123456789abcdefABCDEF' for c in received_hash): raise ValueError('invalid hash')
        auth_date=int(pairs.get('auth_date','0'))
    except Exception:
        raise HTTPException(401, 'Invalid Telegram initData')
    now = int(time.time())
    if not auth_date or auth_date > now + 60 or now - auth_date > 86400:
        raise HTTPException(401, 'Telegram initData expired')
    data_check = '\n'.join(f'{k}={v}' for k, v in sorted(pairs.items()))
    secret = hmac.new(b'WebAppData', BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise HTTPException(401, 'Telegram initData signature mismatch')
    try: user = json.loads(pairs['user'])
    except Exception: raise HTTPException(401, 'Telegram user is missing')
    if not isinstance(user,dict) or not str(user.get('id','')).isdigit() or int(user.get('id',0))<=0:
        raise HTTPException(401,'Telegram user identity is invalid')
    return user


def current_user(request: Request, authorization: str | None = Header(default=None), x_dev_user: str | None = Header(default=None)) -> dict[str, Any]:
    if LOCAL_DEV_AUTH and x_dev_user:
        # Development identity is accepted only from a loopback browser session.
        host = (request.url.hostname or '').lower()
        peer = request.client.host if request.client else ''
        if host not in {'localhost', '127.0.0.1', '::1'} or peer not in {'127.0.0.1', '::1', 'testclient'}:
            raise HTTPException(403, 'Local development authentication is restricted to localhost')
        try: uid = int(x_dev_user)
        except ValueError: raise HTTPException(401, 'Invalid local dev user')
        return {'id': uid, 'first_name': 'Local', 'last_name': 'Developer', 'username': 'localdev', 'is_admin': uid in ADMIN_IDS}
    if not authorization or not authorization.startswith('tma '):
        raise HTTPException(401, 'Send Telegram WebApp initData as Authorization: tma <initData>')
    user = verify_telegram_init_data(authorization[4:])
    user['is_admin'] = int(user.get('id', 0)) in ADMIN_IDS
    return user


def admin(user: dict = Depends(current_user)) -> dict:
    if not user.get('is_admin'):
        raise HTTPException(403, 'Administrator access required')
    return user


@app.get('/dev-config.js')
def dev_config(request: Request):
    host = (request.url.hostname or '').lower()
    peer = request.client.host if request.client else ''
    enabled = LOCAL_DEV_AUTH and host in {'localhost','127.0.0.1','::1'} and peer in {'127.0.0.1','::1','testclient'}
    dev_user = min(ADMIN_IDS) if ADMIN_IDS else 1
    body = f'window.LOCAL_DEV_AUTH = {str(enabled).lower()}; window.LOCAL_DEV_USER = {dev_user};'
    return Response(body, media_type='application/javascript', headers={'Cache-Control':'no-store'})

@app.get('/health')
def health():
    with connect() as con:
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        return {'status': 'ok' if integrity == 'ok' else 'error', 'database': DB_PATH.name, 'integrity_check': integrity, 'read_only': True}

@app.get('/api/v1/auth/me')
def me(user: dict = Depends(current_user)):
    return {'id': user.get('id'), 'first_name': user.get('first_name'), 'last_name': user.get('last_name'), 'username': user.get('username'), 'photo_url': user.get('photo_url'), 'role': 'admin' if user['is_admin'] else 'member'}

@app.get('/api/v1/admin/database-audit')
def database_audit(_: dict = Depends(admin)):
    with connect() as con:
        names = [r['name'] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        tables = {}
        for name in names:
            cols = [dict(c) for c in con.execute(f'PRAGMA table_info("{name}")')]
            indexes = [dict(i) for i in con.execute(f'PRAGMA index_list("{name}")')]
            tables[name] = {'count': count_table(con, name), 'columns': cols, 'indexes': indexes}
        return {'database': DB_PATH.name, 'integrity_check': con.execute('PRAGMA integrity_check').fetchone()[0], 'tables': tables}

@app.get('/api/v1/overview')
def overview(_: dict = Depends(admin)):
    with connect() as con:
        wallets = count_table(con, 'wallets'); transactions = count_table(con, 'transactions')
        expenses = count_table(con, 'expenses'); payout = count_table(con, 'payout_requests'); expense_requests = count_table(con, 'expense_requests')
        groups = set()
        for table, col in [('wallets','group_id'),('expenses','group_id'),('expense_requests','group_id'),('payout_requests','source_chat_id')]:
            if table_exists(con, table) and col in {x['name'] for x in con.execute(f'PRAGMA table_info("{table}")')}:
                groups.update(r[0] for r in con.execute(f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL'))
        wallet_rows = [dict(r) for r in con.execute('SELECT id,name,address,group_id,blockchain_balance,balance_updated_at FROM wallets ORDER BY id') ] if table_exists(con,'wallets') else []
        total_balance = sum((Decimal(str(w.get('blockchain_balance') or '0')) for w in wallet_rows), Decimal(0))
        return {'counts': {'wallets':wallets,'transactions':transactions,'expenses':expenses,'payout_requests':payout,'expense_requests':expense_requests,'groups':len(groups)}, 'wallet_balance_total':str(total_balance), 'recent_transactions':[dict(r) for r in con.execute('SELECT t.*,w.name AS wallet_name,w.address AS wallet_address FROM transactions t LEFT JOIN wallets w ON w.id=t.wallet_id ORDER BY t.block_timestamp DESC LIMIT 8')] if table_exists(con,'transactions') else []}

@app.get('/api/v1/wallets')
def get_wallets(_: dict = Depends(admin)):
    return rows('SELECT id,name,address,added_at,group_id,blockchain_balance,balance_updated_at FROM wallets ORDER BY id')


def telegram_group_member(chat_id: int, user_id: int) -> bool:
    if not BOT_TOKEN:
        raise HTTPException(503, 'BOT_TOKEN is not configured; group membership cannot be verified')
    query=urllib.parse.urlencode({'chat_id':chat_id,'user_id':user_id})
    url=f'https://api.telegram.org/bot{BOT_TOKEN}/getChatMember?{query}'
    try:
        with urllib.request.urlopen(url, timeout=8) as response:
            payload=json.loads(response.read().decode('utf-8'))
        if not payload.get('ok'): return False
        member=payload.get('result') or {}
        status=member.get('status')
        return status in {'creator','administrator','member'} or (status == 'restricted' and member.get('is_member') is True)
    except Exception:
        return False

@app.get('/api/v1/groups')
def get_groups(_: dict = Depends(admin)):
    with connect() as con:
        ids=set()
        for table,col in [('wallets','group_id'),('expenses','group_id'),('expense_requests','group_id'),('payout_requests','source_chat_id')]:
            if table_exists(con,table) and col in {x['name'] for x in con.execute(f'PRAGMA table_info("{table}")')}:
                ids.update(int(r[0]) for r in con.execute(f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL'))
        registry={}
        if table_exists(con,'bot_groups'):
            for r in con.execute("SELECT chat_id,title,chat_type,bot_status,updated_at FROM bot_groups WHERE bot_status NOT IN ('left','kicked')"):
                registry[int(r['chat_id'])]=dict(r)
                ids.add(int(r['chat_id']))
        result=[]
        for gid in sorted(ids):
            ws=[dict(r) for r in con.execute('SELECT id,name,address,blockchain_balance,balance_updated_at FROM wallets WHERE group_id=? ORDER BY id',(gid,))] if table_exists(con,'wallets') else []
            title=registry.get(gid,{}).get('title')
            if not title and table_exists(con,'payout_requests'):
                row=con.execute("SELECT source_chat_title FROM payout_requests WHERE source_chat_id=? AND source_chat_title<>'' ORDER BY id DESC LIMIT 1",(gid,)).fetchone(); title=row[0] if row else None
            meta=registry.get(gid,{})
            wallet_balance_total=sum((Decimal(str(w.get('blockchain_balance') or '0')) for w in ws),Decimal('0'))
            expense_total=Decimal('0')
            if table_exists(con,'expenses') and 'group_id' in {x['name'] for x in con.execute('PRAGMA table_info("expenses")')}:
                expense_rows=con.execute('SELECT amount FROM expenses WHERE group_id=?',(gid,)).fetchall()
                expense_total=sum((Decimal(str(row['amount'] or '0')) for row in expense_rows),Decimal('0'))
            result.append({'id':gid,'title':title or str(gid),'wallets':ws,'wallet_count':len(ws),'wallet_balance_total':format(wallet_balance_total,'f'),'expense_total':format(expense_total,'f'),'chat_type':meta.get('chat_type'),'bot_status':meta.get('bot_status'),'can_bind':meta.get('bot_status') not in (None,'left','kicked'),'updated_at':meta.get('updated_at')})
        return result

@app.get('/api/v1/member/groups')
def member_groups(user: dict = Depends(current_user)):
    with connect() as con:
        if not table_exists(con,'bot_groups'):
            return []
        found=con.execute("SELECT chat_id,title,chat_type,bot_status FROM bot_groups WHERE bot_status NOT IN ('left','kicked') ORDER BY title").fetchall()
        result=[]
        for r in found:
            gid=int(r['chat_id'])
            if not telegram_group_member(gid,int(user['id'])): continue
            wallets=[dict(w) for w in con.execute('SELECT id,name,address,blockchain_balance,balance_updated_at FROM wallets WHERE group_id=? ORDER BY id',(gid,))] if table_exists(con,'wallets') else []
            balance=sum((Decimal(str(w.get('blockchain_balance') or '0')) for w in wallets),Decimal(0))
            expense_total=Decimal('0')
            if table_exists(con,'expenses') and 'group_id' in {x['name'] for x in con.execute('PRAGMA table_info("expenses")')}:
                expense_rows=con.execute('SELECT amount FROM expenses WHERE group_id=?',(gid,)).fetchall()
                expense_total=sum((Decimal(str(row['amount'] or '0')) for row in expense_rows),Decimal('0'))
            result.append({**dict(r),'wallets':wallets,'wallet_count':len(wallets),'wallet_balance_total':str(balance),'expense_total':str(expense_total)})
        return result

@app.get('/api/v1/member/group-data')
def member_group_data(group_id: int, user: dict = Depends(current_user)):
    if not telegram_group_member(group_id,int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    with connect() as con:
        wallets=[dict(r) for r in con.execute('SELECT id,name,address,blockchain_balance,balance_updated_at FROM wallets WHERE group_id=? ORDER BY id',(group_id,))]
        transactions=[]
        expenses=[]
        if table_exists(con,'transactions'):
            transactions=[dict(r) for r in con.execute('SELECT t.*,w.name AS wallet_name,w.address AS wallet_address FROM transactions t JOIN wallets w ON w.id=t.wallet_id WHERE w.group_id=? ORDER BY t.block_timestamp DESC LIMIT 50',(group_id,))]
        if table_exists(con,'expenses') and 'group_id' in {r['name'] for r in con.execute('PRAGMA table_info("expenses")')}:
            expenses=[dict(r) for r in con.execute('SELECT e.*,w.name AS wallet_name FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id WHERE e.group_id=? ORDER BY e.created_at DESC LIMIT 50',(group_id,))]
        return {'wallets':wallets,'transactions':transactions,'expenses':expenses}

@app.get('/api/v1/transactions')
def get_transactions(limit:int=Query(50,ge=1,le=200), offset:int=Query(0,ge=0), wallet_id:int|None=None, group_id:int|None=None, _:dict=Depends(admin)):
    sql='SELECT t.*,w.name AS wallet_name,w.address AS wallet_address FROM transactions t LEFT JOIN wallets w ON w.id=t.wallet_id'
    where=[]; params=[]
    if wallet_id is not None: where.append('t.wallet_id=?'); params.append(wallet_id)
    if group_id is not None: where.append('w.group_id=?'); params.append(group_id)
    if where: sql+=' WHERE '+' AND '.join(where)
    sql+=' ORDER BY t.block_timestamp DESC,t.id DESC LIMIT ? OFFSET ?'; params.extend([limit,offset])
    return rows(sql,tuple(params))

@app.get('/api/v1/expenses')
def get_expenses(
    limit:int=Query(100,ge=1,le=500), offset:int=Query(0,ge=0),
    group_id:int|None=None, wallet_id:int|None=None,
    period:str=Query('all',pattern='^(1|7|30|all)

@app.get('/api/v1/expenses/report')
def expenses_report(period: str = Query('all', pattern='^(1|7|30|all)$'), group_id: int | None = None, wallet_id: int | None = None, _: dict = Depends(admin)):
    now = int(time.time())
    since = {'1': now - 86400, '7': now - 7 * 86400, '30': now - 30 * 86400}.get(period)
    where=[]; params=[]
    if since is not None:
        where.append('e.created_at >= ?'); params.append(since)
    if group_id is not None:
        where.append('e.group_id = ?'); params.append(group_id)
    if wallet_id is not None:
        where.append('e.wallet_id = ?'); params.append(wallet_id)
    sql='SELECT e.*, w.name AS wallet_name FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id'
    if where: sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY e.created_at DESC, e.id DESC'
    with connect() as con:
        found=[dict(r) for r in con.execute(sql,tuple(params)).fetchall()]
    total=sum((Decimal(str(r.get('amount') or '0')) for r in found),Decimal('0'))
    by_wallet={}
    by_group={}
    for r in found:
        wallet=r.get('wallet_name') or 'Без кошелька'
        group=str(r.get('group_id') or 'Без группы')
        by_wallet[wallet]=by_wallet.get(wallet,Decimal('0'))+Decimal(str(r.get('amount') or '0'))
        by_group[group]=by_group.get(group,Decimal('0'))+Decimal(str(r.get('amount') or '0'))
    return {'period':period,'count':len(found),'total':format(total,'f'),
            'by_wallet':[{'name':k,'total':format(v,'f')} for k,v in sorted(by_wallet.items(),key=lambda x:x[1],reverse=True)],
            'by_group':[{'group_id':k,'total':format(v,'f')} for k,v in sorted(by_group.items(),key=lambda x:x[1],reverse=True)],
            'items':found}

@app.get('/api/v1/expenses/export')
def export_expenses(period: str = Query('all', pattern='^(1|7|30|all)$'), group_id: int | None = None, wallet_id: int | None = None, _: dict = Depends(admin)):
    import csv, io
    report=expenses_report(period,group_id,wallet_id,{'is_admin':True})
    output=io.StringIO()
    writer=csv.writer(output,delimiter=';')
    writer.writerow(['ID','Дата','Кошелёк','Группа','Сумма','Валюта','Категория','Назначение','Автор'])
    for r in reversed(report['items']):
        created=datetime.fromtimestamp(int(r['created_at']),timezone.utc).astimezone().strftime('%d.%m.%Y %H:%M:%S')
        writer.writerow([r['id'],created,r.get('wallet_name') or '',r.get('group_id') or '',str(r.get('amount') or '').replace('.',','),r.get('currency') or 'USDT',r.get('category') or '',r.get('note') or '',r.get('created_by_name') or ''])
    data=('\ufeff'+output.getvalue()).encode('utf-8')
    return Response(content=data,media_type='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="expenses_{period}.csv"'})

@app.delete('/api/v1/expenses/{expense_id}')
def delete_expense(expense_id: int, _: dict = Depends(admin)):
    with write_connect() as con:
        require_columns(con,'expenses',{'id'})
        row=con.execute('SELECT id FROM expenses WHERE id=?',(expense_id,)).fetchone()
        if not row: raise HTTPException(404,'Expense not found')
        # Keep request history intact; only remove the ledger entry itself.
        con.execute('DELETE FROM expenses WHERE id=?',(expense_id,))
    return {'deleted':expense_id}

@app.get('/api/v1/requests/payouts')
def get_payout_requests(limit:int=Query(100,ge=1,le=500), offset:int=Query(0,ge=0), status:str|None=None, _:dict=Depends(admin)):
    sql='SELECT * FROM payout_requests'; params=[]
    if status: sql+=' WHERE status=?'; params.append(status)
    sql+=' ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?'; params.extend([limit,offset])
    result=rows(sql,tuple(params))
    for item in result:
        item['has_screenshot']=bool(item.get('screenshot_file_id') or local_payout_proof_for(int(item['id'])))
    return result

def local_receipt_for(request_id: int) -> Path | None:
    for suffix in ('.jpg','.jpeg','.png','.webp'):
        candidate = RECEIPTS_DIR / f'{request_id}{suffix}'
        if candidate.is_file(): return candidate
    return None

def local_payout_proof_for(request_id: int) -> Path | None:
    for suffix in ('.jpg','.jpeg','.png','.webp'):
        candidate = PAYOUT_PROOFS_DIR / f'{request_id}{suffix}'
        if candidate.is_file(): return candidate
    return None

@app.get('/api/v1/requests/payouts/{request_id}/proof')
def get_payout_proof(request_id: int, user: dict = Depends(current_user)):
    with connect() as con:
        require_columns(con,'payout_requests',{'id','requester_id','source_chat_id','screenshot_file_id'})
        row=con.execute('SELECT id,requester_id,source_chat_id,screenshot_file_id FROM payout_requests WHERE id=?',(request_id,)).fetchone()
        if not row: raise HTTPException(404,'Payout request not found')
        if not user.get('is_admin'):
            if int(row['requester_id'] or 0) != int(user['id']): raise HTTPException(403,'You can only view proof for your own payout')
            if not telegram_group_member(int(row['source_chat_id']),int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    path=local_payout_proof_for(request_id)
    if path:
        media={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}[path.suffix.lower()]
        return FileResponse(path,media_type=media,filename=path.name,headers={'Cache-Control':'private, no-store'})
    file_id=row['screenshot_file_id']
    if file_id and not str(file_id).startswith('local:') and BOT_TOKEN:
        try:
            meta_url=f'https://api.telegram.org/bot{BOT_TOKEN}/getFile?{urllib.parse.urlencode({"file_id":file_id})}'
            with urllib.request.urlopen(meta_url,timeout=10) as response: meta=json.loads(response.read().decode('utf-8'))
            if not meta.get('ok'): raise RuntimeError('Telegram getFile failed')
            remote_path=str(meta['result']['file_path'])
            file_url=f'https://api.telegram.org/file/bot{BOT_TOKEN}/{urllib.parse.quote(remote_path,safe="/")}'
            with urllib.request.urlopen(file_url,timeout=15) as response: image_bytes=response.read(8*1024*1024+1)
            if len(image_bytes)>8*1024*1024: raise HTTPException(413,'Stored proof exceeds 8 MB')
            suffix=Path(remote_path).suffix.lower()
            media={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}.get(suffix,'application/octet-stream')
            return Response(image_bytes,media_type=media,headers={'Cache-Control':'private, no-store','Content-Disposition':f'inline; filename=payout-proof{suffix}'})
        except HTTPException: raise
        except Exception as exc: raise HTTPException(502,'Could not retrieve payout proof from Telegram') from exc
    raise HTTPException(404,'No payout proof is stored for this request')

@app.post('/api/v1/requests/payouts/{request_id}/proof', status_code=200)
def upload_payout_proof(
    request_id: int,
    screenshot: UploadFile = File(...),
    user: dict = Depends(admin)
):
    content_type=screenshot.content_type or ''
    allowed={'image/jpeg':('.jpg',b'\\xff\\xd8\\xff'),'image/png':('.png',b'\\x89PNG\\r\\n\\x1a\\n'),'image/webp':('.webp',None)}
    if content_type not in allowed: raise HTTPException(422,'Proof must be JPG, PNG or WEBP')
    image_bytes=screenshot.file.read(8*1024*1024+1)
    if len(image_bytes)>8*1024*1024: raise HTTPException(413,'Proof must be 8 MB or smaller')
    suffix,signature=allowed[content_type]
    valid=(image_bytes.startswith(signature) if signature else len(image_bytes)>=12 and image_bytes[:4]==b'RIFF' and image_bytes[8:12]==b'WEBP')
    if not valid: raise HTTPException(422,'Uploaded file content does not match its image format')
    with connect() as con:
        require_columns(con,'payout_requests',{'id','status','confirmation_admin_id','source_chat_id','wallet_address','amount','purpose','requester_id'})
        row=con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone()
        if not row: raise HTTPException(404,'Payout request not found')
        if row['status']!='awaiting_confirmation': raise HTTPException(409,'Start payment confirmation before uploading proof')
        if row['confirmation_admin_id'] not in (None,int(user['id'])): raise HTTPException(409,'Another administrator is confirming this payout')
    PAYOUT_PROOFS_DIR.mkdir(parents=True,exist_ok=True)
    final_path=PAYOUT_PROOFS_DIR/f'{request_id}{suffix}'
    temp_path=PAYOUT_PROOFS_DIR/f'{request_id}{suffix}.tmp'
    try:
        temp_path.write_bytes(image_bytes)
        temp_path.replace(final_path)
    except OSError as exc:
        try: temp_path.unlink(missing_ok=True)
        except OSError: pass
        raise HTTPException(507,'Could not securely store payout proof') from exc
    now=int(time.time())
    with write_connect() as con:
        current=con.execute('SELECT status,confirmation_admin_id FROM payout_requests WHERE id=?',(request_id,)).fetchone()
        if not current or current['status']!='awaiting_confirmation' or current['confirmation_admin_id'] not in (None,int(user['id'])):
            try: final_path.unlink(missing_ok=True)
            except OSError: pass
            raise HTTPException(409,'Payout state changed while uploading proof')
        con.execute("UPDATE payout_requests SET status='paid',paid_at=?,screenshot_file_id=?,tx_hash=NULL,admin_id=?,confirmation_admin_id=? WHERE id=?",
                    (now,f'local:{final_path.name}',int(user['id']),int(user['id']),request_id))
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    message=(f"✅ <b>ВЫПЛАТА ОТМЕЧЕНА ПО РУЧНОМУ ПОДТВЕРЖДЕНИЮ · #{request_id}</b>\\n\\n"
             f"💰 Сумма: <b>{html_escape(str(result['amount']))} USDT</b>\\n"
             f"👛 Получатель: <code>{html_escape(str(result['wallet_address']))}</code>\\n"
             f"📝 Назначение: {html_escape(str(result['purpose'] or '—'))}\\n"
             "📸 Администратор приложил скриншот. Это ручное подтверждение, не проверка блокчейна.")
    try:
        telegram_send_message(int(result['source_chat_id']),message)
        result['group_notification_sent']=True
    except Exception:
        result['group_notification_sent']=False
    return result

@app.get('/api/v1/requests/expenses/{request_id}/screenshot')
def get_expense_screenshot(request_id: int, user: dict = Depends(current_user)):
    with connect() as con:
        require_columns(con,'expense_requests',{'id','requester_id','group_id','screenshot_file_id'})
        row=con.execute('SELECT id,requester_id,group_id,screenshot_file_id FROM expense_requests WHERE id=?',(request_id,)).fetchone()
        if not row: raise HTTPException(404,'Expense request not found')
        if not user.get('is_admin'):
            if int(row['requester_id'] or 0) != int(user['id']): raise HTTPException(403,'You can only view your own receipt')
            if not telegram_group_member(int(row['group_id']),int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    path=local_receipt_for(request_id)
    if path:
        media={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}[path.suffix.lower()]
        return FileResponse(path,media_type=media,filename=path.name,headers={'Cache-Control':'private, no-store'})
    file_id=row['screenshot_file_id']
    if file_id and BOT_TOKEN:
        try:
            meta_url=f'https://api.telegram.org/bot{BOT_TOKEN}/getFile?{urllib.parse.urlencode({"file_id":file_id})}'
            with urllib.request.urlopen(meta_url,timeout=10) as response: meta=json.loads(response.read().decode('utf-8'))
            if not meta.get('ok'): raise RuntimeError('Telegram getFile failed')
            remote_path=str(meta['result']['file_path'])
            file_url=f'https://api.telegram.org/file/bot{BOT_TOKEN}/{urllib.parse.quote(remote_path,safe="/")}'
            with urllib.request.urlopen(file_url,timeout=15) as response: image_bytes=response.read(8*1024*1024+1)
            if len(image_bytes)>8*1024*1024: raise HTTPException(413,'Stored screenshot exceeds 8 MB')
            suffix=Path(remote_path).suffix.lower()
            media={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}.get(suffix,'application/octet-stream')
            return Response(image_bytes,media_type=media,headers={'Cache-Control':'private, no-store','Content-Disposition':f'inline; filename=receipt{suffix}'})
        except HTTPException: raise
        except Exception as exc: raise HTTPException(502,'Could not retrieve screenshot from Telegram') from exc
    raise HTTPException(404,'No screenshot is stored for this request')

@app.get('/api/v1/requests/expenses')
def get_expense_requests(limit:int=Query(100,ge=1,le=500), offset:int=Query(0,ge=0), status:str|None=None, _:dict=Depends(admin)):
    sql='SELECT * FROM expense_requests'; params=[]
    if status: sql+=' WHERE status=?'; params.append(status)
    sql+=' ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?'; params.extend([limit,offset])
    result=rows(sql,tuple(params))
    for item in result: item['has_screenshot']=bool(item.get('screenshot_file_id') or local_receipt_for(int(item['id'])))
    return result

# ------------------------- Stage 2: controlled write API -------------------------
@app.post('/api/v1/admin/wallets/refresh-balances')
def refresh_wallet_balances(_: dict = Depends(admin)):
    if not TRONGRID_API_KEY and not BOT_TOKEN:
        # A key is optional on public TronGrid, but this message helps diagnose a restricted endpoint.
        pass
    with connect() as con:
        wallet_rows=[dict(r) for r in con.execute('SELECT id,name,address FROM wallets ORDER BY id').fetchall()]
    if not wallet_rows:
        return {'updated':0,'failed':0,'items':[]}
    results=[]
    for wallet in wallet_rows:
        owner_hex=tron_address_hex(str(wallet['address']))
        if not owner_hex:
            results.append({'id':wallet['id'],'name':wallet['name'],'ok':False,'error':'Invalid stored TRON address'})
            continue
        payload={'owner_address':owner_hex,'contract_address':tron_address_hex(USDT_CONTRACT),
                 'function_selector':'balanceOf(address)','parameter':owner_hex[2:].lower().rjust(64,'0'),'visible':False}
        headers={'Content-Type':'application/json','Accept':'application/json'}
        if TRONGRID_API_KEY: headers['TRON-PRO-API-KEY']=TRONGRID_API_KEY
        request=urllib.request.Request('https://api.trongrid.io/wallet/triggerconstantcontract',data=json.dumps(payload).encode(),headers=headers,method='POST')
        try:
            with urllib.request.urlopen(request,timeout=20) as response: body=json.loads(response.read().decode('utf-8'))
            values=body.get('constant_result') or []
            if body.get('result',{}).get('result') is False or not values: raise ValueError('TRONGrid did not return balanceOf result')
            balance=Decimal(int(values[0],16))/Decimal(10**6)
            results.append({'id':wallet['id'],'name':wallet['name'],'ok':True,'balance':format(balance,'f')})
        except Exception as exc:
            results.append({'id':wallet['id'],'name':wallet['name'],'ok':False,'error':str(exc)[:180]})
    successful=[r for r in results if r['ok']]
    if successful:
        now=int(time.time())
        with write_connect() as con:
            require_columns(con,'wallets',{'id','blockchain_balance','balance_updated_at'})
            con.executemany('UPDATE wallets SET blockchain_balance=?,balance_updated_at=? WHERE id=?',[(r['balance'],now,r['id']) for r in successful])
    return {'updated':len(successful),'failed':len(results)-len(successful),'items':results}

@app.post('/api/v1/admin/wallets/{wallet_id}/pin')
def pin_wallet_in_group(wallet_id: int, _: dict = Depends(admin)):
    with connect() as con:
        row=con.execute('SELECT id,name,address,group_id FROM wallets WHERE id=?',(wallet_id,)).fetchone()
    if not row: raise HTTPException(404,'Wallet not found')
    if row['group_id'] is None: raise HTTPException(409,'Bind this wallet to a Telegram group first')
    message=(f"👛 <b>КОШЕЛЁК {html_escape(str(row['name']))}</b>\n\n"
             f"<code>{html_escape(str(row['address']))}</code>\n\n"
             "⚠️ Проверяйте адрес перед отправкой средств.")
    try:
        message_id=telegram_send_message(int(row['group_id']),message)
    except Exception as exc:
        raise HTTPException(502,f'Could not publish wallet message: {str(exc)[:200]}') from exc
    try:
        telegram_pin_message(int(row['group_id']),message_id)
        return {'sent':True,'pinned':True,'message_id':message_id}
    except Exception as exc:
        return {'sent':True,'pinned':False,'message_id':message_id,'warning':str(exc)[:200]}

@app.post('/api/v1/wallets', status_code=201)
def create_wallet(payload: dict = Body(...), _: dict = Depends(admin)):
    name, address = str(payload.get('name','')).strip(), str(payload.get('address','')).strip()
    if not name or len(name) > 80: raise HTTPException(422, 'Name is required (max 80 chars)')
    if not valid_tron_address(address): raise HTTPException(422, 'Invalid TRON address or Base58Check checksum')
    with write_connect() as con:
        require_columns(con, 'wallets', {'name','address','added_at'})
        try: cur=con.execute('INSERT INTO wallets(name,address,added_at) VALUES(?,?,?)',(name,address,int(time.time())))
        except sqlite3.IntegrityError as e: raise HTTPException(409,'Wallet address already exists') from e
        return dict(con.execute('SELECT * FROM wallets WHERE id=?',(cur.lastrowid,)).fetchone())

@app.patch('/api/v1/wallets/{wallet_id}')
def rename_wallet(wallet_id: int, payload: dict = Body(...), _: dict = Depends(admin)):
    name=str(payload.get('name','')).strip()
    if not name or len(name)>80: raise HTTPException(422,'Name is required (max 80 chars)')
    with write_connect() as con:
        require_columns(con,'wallets',{'id','name'})
        cur=con.execute('UPDATE wallets SET name=? WHERE id=?',(name,wallet_id))
        if not cur.rowcount: raise HTTPException(404,'Wallet not found')
        return dict(con.execute('SELECT * FROM wallets WHERE id=?',(wallet_id,)).fetchone())

@app.put('/api/v1/wallets/{wallet_id}/group')
def bind_wallet_group(wallet_id: int, payload: dict = Body(...), _: dict = Depends(admin)):
    group_id=payload.get('group_id')
    if group_id is not None:
        try: group_id=int(group_id)
        except Exception: raise HTTPException(422,'group_id must be an integer or null')
        if group_id >= 0: raise HTTPException(422,'Telegram group ID must be negative')
    with write_connect() as con:
        require_columns(con,'wallets',{'id','group_id'})
        if group_id is not None:
            if not table_exists(con,'bot_groups') or not con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(group_id,)).fetchone():
                raise HTTPException(422,'Group is not registered or the bot is no longer in that group')
        cur=con.execute('UPDATE wallets SET group_id=? WHERE id=?',(group_id,wallet_id))
        if not cur.rowcount: raise HTTPException(404,'Wallet not found')
        return dict(con.execute('SELECT id,name,address,group_id,blockchain_balance,balance_updated_at FROM wallets WHERE id=?',(wallet_id,)).fetchone())

@app.delete('/api/v1/wallets/{wallet_id}')
def delete_wallet(wallet_id: int, _: dict = Depends(admin)):
    with write_connect() as con:
        require_columns(con,'wallets',{'id'})
        linked=[]
        for table in ('transactions','expenses','expense_requests'):
            if table_exists(con,table):
                cols={r['name'] for r in con.execute(f'PRAGMA table_info("{table}")')}
                if 'wallet_id' in cols and con.execute(f'SELECT 1 FROM "{table}" WHERE wallet_id=? LIMIT 1',(wallet_id,)).fetchone(): linked.append(table)
        if linked: raise HTTPException(409,'Wallet has history ('+', '.join(linked)+'); unlink it instead')
        if table_exists(con,'wallet_monitor_state'):
            con.execute('DELETE FROM wallet_monitor_state WHERE wallet_id=?',(wallet_id,))
        cur=con.execute('DELETE FROM wallets WHERE id=?',(wallet_id,))
        if not cur.rowcount: raise HTTPException(404,'Wallet not found')
        return {'deleted':wallet_id}

def telegram_send_message(chat_id: int, message: str) -> int:
    if not BOT_TOKEN:
        raise RuntimeError('BOT_TOKEN is not configured')
    url=f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage'
    data=urllib.parse.urlencode({'chat_id':chat_id,'text':message,'parse_mode':'HTML','disable_web_page_preview':'true'}).encode()
    req=urllib.request.Request(url,data=data,headers={'Content-Type':'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req,timeout=10) as response:
        result=json.loads(response.read().decode('utf-8'))
    if not result.get('ok'):
        raise RuntimeError(str(result.get('description') or 'Telegram sendMessage failed'))
    return int(result['result']['message_id'])



def telegram_pin_message(chat_id: int, message_id: int) -> None:
    if not BOT_TOKEN: raise RuntimeError('BOT_TOKEN is not configured')
    url=f'https://api.telegram.org/bot{BOT_TOKEN}/pinChatMessage'
    data=urllib.parse.urlencode({'chat_id':chat_id,'message_id':message_id,'disable_notification':'true'}).encode()
    req=urllib.request.Request(url,data=data,headers={'Content-Type':'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req,timeout=10) as response: result=json.loads(response.read().decode('utf-8'))
    if not result.get('ok'): raise RuntimeError(str(result.get('description') or 'Telegram pinChatMessage failed'))


def telegram_send_photo(chat_id: int, caption: str, image_bytes: bytes, filename: str, content_type: str) -> tuple[int,str]:
    if not BOT_TOKEN: raise RuntimeError('BOT_TOKEN is not configured')
    boundary='----USDTMonitoringBoundary7MA4YWxkTrZu0gW'
    parts=[]
    def field(name: str, value: str):
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n').encode())
    field('chat_id',str(chat_id)); field('caption',caption); field('parse_mode','HTML')
    head=(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
          f'Content-Type: {content_type}\r\n\r\n').encode()
    body=b''.join(parts)+head+image_bytes+f'\r\n--{boundary}--\r\n'.encode()
    req=urllib.request.Request(f'https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto',data=body,headers={'Content-Type':f'multipart/form-data; boundary={boundary}'})
    with urllib.request.urlopen(req,timeout=20) as response: result=json.loads(response.read().decode('utf-8'))
    if not result.get('ok'): raise RuntimeError(str(result.get('description') or 'Telegram sendPhoto failed'))
    msg=result['result']; photo=(msg.get('photo') or [])[-1]
    return int(msg['message_id']),str(photo.get('file_id') or '')


def notify_admins_photo(message: str, image_bytes: bytes, filename: str, content_type: str) -> list[tuple[int,int,str]]:
    delivered=[]
    for admin_id in sorted(ADMIN_IDS):
        try:
            mid,file_id=telegram_send_photo(admin_id,message,image_bytes,filename,content_type)
            delivered.append((admin_id,mid,file_id))
        except Exception:
            continue
    return delivered

def notify_admins(message: str) -> list[tuple[int,int]]:
    delivered=[]
    for admin_id in sorted(ADMIN_IDS):
        try:
            delivered.append((admin_id,telegram_send_message(admin_id,message)))
        except Exception:
            # A user must open the bot in private chat before the bot can DM them.
            continue
    return delivered

@app.post('/api/v1/requests/payouts', status_code=201)
def create_payout(payload: dict = Body(...), user: dict = Depends(current_user)):
    gid=payload.get('group_id'); address=str(payload.get('wallet_address','')).strip(); purpose=str(payload.get('purpose','')).strip()
    if not isinstance(gid,int) or gid>=0: raise HTTPException(422,'Valid group_id required')
    if not user.get('is_admin') and not telegram_group_member(gid, int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    if not valid_tron_address(address): raise HTTPException(422,'Invalid TRON address or Base58Check checksum')
    if not purpose or len(purpose)>500: raise HTTPException(422,'Purpose required (max 500 chars)')
    amount=positive_amount(payload.get('amount'))
    with write_connect() as con:
        require_columns(con, 'payout_requests', {'source_chat_id','source_chat_title','requester_id','requester_name','requester_username','wallet_address','amount','purpose','created_at','status'})
        known=False
        if table_exists(con,'bot_groups') and con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(gid,)).fetchone(): known=True
        for table,col in (('wallets','group_id'),('expenses','group_id'),('expense_requests','group_id'),('payout_requests','source_chat_id')):
            if table_exists(con,table) and col in {r['name'] for r in con.execute(f'PRAGMA table_info("{table}")')}:
                if con.execute(f'SELECT 1 FROM "{table}" WHERE "{col}"=? LIMIT 1',(gid,)).fetchone(): known=True; break
        if not known: raise HTTPException(403,'Group is not registered in this monitoring database')
        title=str(gid)
        if table_exists(con,'bot_groups'):
            group_row=con.execute('SELECT title FROM bot_groups WHERE chat_id=?',(gid,)).fetchone()
            if group_row and group_row['title']: title=str(group_row['title'])[:255]
        if title == str(gid) and table_exists(con,'payout_requests'):
            prior=con.execute("SELECT source_chat_title FROM payout_requests WHERE source_chat_id=? AND source_chat_title<>'' ORDER BY id DESC LIMIT 1",(gid,)).fetchone()
            if prior: title=str(prior['source_chat_title'])[:255]
        cur=con.execute('INSERT INTO payout_requests(source_chat_id,source_chat_title,requester_id,requester_name,requester_username,wallet_address,amount,purpose,created_at) VALUES(?,?,?,?,?,?,?,?,?)',(gid,title,int(user['id']),str(user.get('first_name') or 'Telegram user'),user.get('username'),address,amount,purpose,int(time.time())))
        request_id=cur.lastrowid
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    message=(f"💸 <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id}</b>\n\n"
             f"👤 Пользователь: {html_escape(str(user.get('first_name') or 'Telegram user'))} · <code>{int(user['id'])}</code>\n"
             f"💰 Сумма: <b>{html_escape(amount)} USDT</b>\n"
             f"👛 Получатель: <code>{html_escape(address)}</code>\n"
             f"📝 Назначение: {html_escape(purpose)}\n"
             f"👥 Группа: {html_escape(title)}")
    delivered=notify_admins(message)
    with write_connect() as con:
        cols={r['name'] for r in con.execute('PRAGMA table_info("payout_requests")')}
        if delivered and {'admin_id','admin_message_id'} <= cols:
            con.execute('UPDATE payout_requests SET admin_id=?,admin_message_id=? WHERE id=?',(delivered[0][0],delivered[0][1],request_id))
        elif not delivered:
            con.execute("UPDATE payout_requests SET status='delivery_failed' WHERE id=?",(request_id,))
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    return result

@app.post('/api/v1/requests/payouts/{request_id}/status')
def set_payout_status(request_id: int, payload: dict = Body(...), user: dict = Depends(admin)):
    import re
    status=str(payload.get('status',''))
    if status not in {'awaiting_confirmation','cancelled','paid'}: raise HTTPException(422,'Unsupported payout status')
    now=int(time.time())
    tx=None
    # Do slow external chain verification before opening a SQLite write transaction.
    # The state is checked again after verification to prevent a stale concurrent update.
    if status=='paid':
        tx=str(payload.get('tx_hash','')).strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', tx):
            raise HTTPException(422,'A valid 64-character TRON transaction hash is required to confirm payment')
        with connect() as check_con:
            require_columns(check_con,'payout_requests',{'id','status','wallet_address','amount'})
            payout=check_con.execute('SELECT status,wallet_address,amount FROM payout_requests WHERE id=?',(request_id,)).fetchone()
            if not payout: raise HTTPException(404,'Request not found')
            if payout['status']!='awaiting_confirmation': raise HTTPException(409,f"Invalid transition {payout['status']} -> paid")
            verify_tron_payout(tx,str(payout['wallet_address']),str(payout['amount']))
    with write_connect() as con:
        require_columns(con,'payout_requests',{'id','status','admin_id','confirmation_admin_id','confirmation_started_at','paid_at','tx_hash'})
        row=con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone()
        if not row: raise HTTPException(404,'Request not found')
        old=row['status']; allowed={'pending':{'awaiting_confirmation','cancelled'},'delivery_failed':{'awaiting_confirmation','cancelled'},'awaiting_confirmation':{'paid','cancelled'}}
        if status not in allowed.get(old,set()): raise HTTPException(409,f'Invalid transition {old} -> {status}')
        if status=='awaiting_confirmation':
            con.execute('UPDATE payout_requests SET status=?,confirmation_admin_id=?,confirmation_started_at=?,admin_id=? WHERE id=?',(status,int(user['id']),now,int(user['id']),request_id))
        elif status=='paid':
            duplicate=con.execute("SELECT 1 FROM payout_requests WHERE lower(COALESCE(tx_hash,''))=? AND id<>? AND status='paid' LIMIT 1",(tx,request_id)).fetchone()
            if duplicate: raise HTTPException(409,'This TXID is already assigned to another paid request')
            con.execute('UPDATE payout_requests SET status=?,paid_at=?,tx_hash=?,admin_id=? WHERE id=?',(status,now,tx,int(user['id']),request_id))
        else:
            con.execute('UPDATE payout_requests SET status=?,confirmation_admin_id=NULL,admin_id=? WHERE id=?',(status,int(user['id']),request_id))
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    if status in {'paid','cancelled'}:
        if status=='paid':
            group_message=(f"✅ <b>ВЫПЛАТА ВЫПОЛНЕНА · #{request_id}</b>\n\n"
                           f"💰 Сумма: <b>{html_escape(str(result['amount']))} USDT</b>\n"
                           f"👛 Получатель: <code>{html_escape(str(result['wallet_address']))}</code>\n"
                           f"📝 Назначение: {html_escape(str(result['purpose'] or '—'))}\n"
                           f"🔗 <a href=\"https://tronscan.org/#/transaction/{tx}\">Проверить транзакцию</a>\n"
                           f"<code>{tx}</code>")
        else:
            group_message=(f"❌ <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id} ОТМЕНЕНА</b>\n\n"
                           f"💰 Сумма: {html_escape(str(result['amount']))} USDT\n"
                           f"👛 Получатель: <code>{html_escape(str(result['wallet_address']))}</code>\n"
                           f"📝 Назначение: {html_escape(str(result['purpose'] or '—'))}")
        try:
            telegram_send_message(int(result['source_chat_id']),group_message)
            result['group_notification_sent']=True
        except Exception:
            result['group_notification_sent']=False
    return result

@app.post('/api/v1/requests/expenses/{request_id}/decision')
def decide_expense(request_id: int, payload: dict = Body(...), user: dict = Depends(admin)):
    action=str(payload.get('action',''))
    if action not in {'approve','reject'}: raise HTTPException(422,'action must be approve or reject')
    now=int(time.time())
    with write_connect() as con:
        require_columns(con,'expense_requests',{'id','group_id','amount','note','requester_id','requester_name','status','decided_at','decided_by','wallet_id','expense_id'})
        req=con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone()
        if not req: raise HTTPException(404,'Request not found')
        if req['status'] not in {'pending','delivery_failed'}: raise HTTPException(409,'Request already processed')
        if action=='reject':
            con.execute("UPDATE expense_requests SET status='rejected',decided_at=?,decided_by=? WHERE id=? AND status IN ('pending','delivery_failed')",(now,int(user['id']),request_id))
        else:
            wid=payload.get('wallet_id')
            if not isinstance(wid,int): raise HTTPException(422,'wallet_id required')
            require_columns(con,'wallets',{'id','group_id'})
            if not con.execute('SELECT 1 FROM wallets WHERE id=? AND group_id=?',(wid,req['group_id'])).fetchone(): raise HTTPException(422,'Wallet is not linked to this group')
            require_columns(con,'expenses',{'wallet_id','amount','currency','category','note','created_at','created_by','created_by_name','group_id'})
            cur=con.execute('INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)',(wid,req['amount'],'USDT','расход группы',req['note'],now,req['requester_id'],req['requester_name'],req['group_id']))
            con.execute("UPDATE expense_requests SET status='approved',wallet_id=?,decided_at=?,decided_by=?,expense_id=? WHERE id=? AND status IN ('pending','delivery_failed')",(wid,now,int(user['id']),cur.lastrowid,request_id))
        result=dict(con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone())
    if action=='approve':
        group_message=(f"📤 <b>ПОДТВЕРЖДЁННЫЙ РАСХОД</b>\n\n"
                       f"👤 {html_escape(str(req['requester_name']))}\n"
                       f"💸 −{html_escape(str(req['amount']))} USDT\n"
                       f"📝 {html_escape(str(req['note'] or '—'))}\n"
                       f"🧾 Запись #{result.get('expense_id')}")
        requester_message=(f"✅ Ваша заявка на расход подтверждена · #{request_id}\n"
                           f"Сумма: {html_escape(str(req['amount']))} USDT\nОписание: {html_escape(str(req['note'] or '—'))}")
    else:
        group_message=(f"❌ <b>ЗАЯВКА НА РАСХОД #{request_id} ОТКЛОНЕНА</b>\n\n"
                       f"👤 {html_escape(str(req['requester_name']))}\n"
                       f"💸 {html_escape(str(req['amount']))} USDT\n"
                       f"📝 {html_escape(str(req['note'] or '—'))}")
        requester_message=(f"❌ Ваша заявка на расход отклонена · #{request_id}\n"
                           f"Сумма: {html_escape(str(req['amount']))} USDT\nОписание: {html_escape(str(req['note'] or '—'))}")
    try:
        telegram_send_message(int(req['group_id']),group_message)
        result['group_notification_sent']=True
    except Exception:
        result['group_notification_sent']=False
    try:
        if req['requester_id'] is not None: telegram_send_message(int(req['requester_id']),requester_message)
        result['requester_notified']=True
    except Exception:
        result['requester_notified']=False
    return result

@app.post('/api/v1/requests/expenses', status_code=201)
def create_expense_request(
    group_id: int = Form(...), amount: str = Form(...), note: str = Form(...),
    screenshot: UploadFile | None = File(default=None), user: dict = Depends(current_user)
):
    gid=group_id
    if gid>=0: raise HTTPException(422,'Valid group_id required')
    if not user.get('is_admin') and not telegram_group_member(gid,int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    with connect() as check_con:
        registered = table_exists(check_con,'bot_groups') and check_con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(gid,)).fetchone()
    if not registered: raise HTTPException(403,'Group is not registered in this monitoring database')
    amount=positive_amount(amount); note=note.strip()
    if not note or len(note)>1000: raise HTTPException(422,'Expense description is required (max 1000 chars)')
    image_bytes=None; filename='receipt.jpg'; content_type='image/jpeg'
    if screenshot is not None and screenshot.filename:
        content_type=screenshot.content_type or ''
        if content_type not in {'image/jpeg','image/png','image/webp'}: raise HTTPException(422,'Screenshot must be JPG, PNG or WEBP')
        image_bytes=screenshot.file.read(8*1024*1024+1)
        if len(image_bytes)>8*1024*1024: raise HTTPException(413,'Screenshot must be 8 MB or smaller')
        valid_image = (content_type=='image/jpeg' and image_bytes.startswith(b'\xff\xd8\xff')) or (content_type=='image/png' and image_bytes.startswith(b'\x89PNG\r\n\x1a\n')) or (content_type=='image/webp' and len(image_bytes)>=12 and image_bytes[:4]==b'RIFF' and image_bytes[8:12]==b'WEBP')
        if not valid_image: raise HTTPException(422,'Uploaded file content does not match JPG, PNG or WEBP format')
        filename={'image/jpeg':'receipt.jpg','image/png':'receipt.png','image/webp':'receipt.webp'}[content_type]
    with write_connect() as con:
        require_columns(con,'expense_requests',{'group_id','requester_id','requester_name','amount','note','status','created_at'})
        cur=con.execute("INSERT INTO expense_requests(group_id,requester_id,requester_name,amount,note,status,created_at) VALUES(?,?,?,?,?,'pending',?)",(gid,int(user['id']),str(user.get('first_name') or 'Telegram user'),amount,note,int(time.time())))
        request_id=cur.lastrowid
        result=dict(con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone())
    if image_bytes:
        try:
            RECEIPTS_DIR.mkdir(parents=True,exist_ok=True)
            suffix={'image/jpeg':'.jpg','image/png':'.png','image/webp':'.webp'}[content_type]
            temp_path=RECEIPTS_DIR / f'{request_id}{suffix}.tmp'
            final_path=RECEIPTS_DIR / f'{request_id}{suffix}'
            temp_path.write_bytes(image_bytes)
            temp_path.replace(final_path)
        except OSError:
            raise HTTPException(507,'Could not securely store the receipt image')
    with connect() as con:
        group_title=str(gid)
        if table_exists(con,'bot_groups'):
            row=con.execute('SELECT title FROM bot_groups WHERE chat_id=?',(gid,)).fetchone()
            if row: group_title=row['title']
    message=(f"🆕 <b>ЗАЯВКА НА РАСХОД #{request_id}</b>\n\n"
             f"👥 Группа: {html_escape(group_title)}\n"
             f"👤 Автор: {html_escape(str(user.get('first_name') or 'Telegram user'))} · <code>{int(user['id'])}</code>\n"
             f"💸 Сумма: <b>−{html_escape(amount)} USDT</b>\n"
             f"📝 Описание: {html_escape(note)}\n\n"
             "Согласуй заявку в админке USDT MONITORING.")
    if image_bytes:
        delivered=notify_admins_photo(message,image_bytes,filename,content_type)
        admin_pairs=[(a,m) for a,m,_ in delivered]
        file_id=delivered[0][2] if delivered else None
    else:
        admin_pairs=notify_admins(message); file_id=None
    with write_connect() as con:
        cols={r['name'] for r in con.execute('PRAGMA table_info("expense_requests")')}
        if 'admin_message_ids' in cols:
            con.execute('UPDATE expense_requests SET admin_message_ids=? WHERE id=?',(','.join(f'{a}:{m}' for a,m in admin_pairs),request_id))
        if file_id and 'screenshot_file_id' in cols:
            con.execute('UPDATE expense_requests SET screenshot_file_id=? WHERE id=?',(file_id,request_id))
        if not admin_pairs:
            con.execute("UPDATE expense_requests SET status='delivery_failed' WHERE id=?",(request_id,))
        result=dict(con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone())
    return result

@app.post('/api/v1/admin/expenses', status_code=201)
def create_manual_expense(payload: dict = Body(...), user: dict = Depends(admin)):
    amount=positive_amount(payload.get('amount')); note=str(payload.get('note','')).strip()
    if not note: raise HTTPException(422,'Description is required')
    wallet_id=payload.get('wallet_id'); group_id=payload.get('group_id')
    if group_id is not None:
        try: group_id=int(group_id)
        except Exception: raise HTTPException(422,'group_id must be an integer or null')
        if group_id >= 0: raise HTTPException(422,'Telegram group ID must be negative')
    wallet_name='без привязки к кошельку'
    with write_connect() as con:
        require_columns(con,'expenses',{'wallet_id','amount','currency','category','note','created_at','created_by','created_by_name','group_id'})
        if wallet_id is not None:
            try: wallet_id=int(wallet_id)
            except Exception: raise HTTPException(422,'wallet_id must be an integer')
            w=con.execute('SELECT id,group_id,name FROM wallets WHERE id=?',(wallet_id,)).fetchone()
            if not w: raise HTTPException(404,'Wallet not found')
            wallet_name=str(w['name'])
            if group_id is None: group_id=w['group_id']
            elif w['group_id'] is not None and int(group_id)!=int(w['group_id']): raise HTTPException(422,'Wallet belongs to another group')
        if group_id is not None:
            known = table_exists(con,'bot_groups') and con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(group_id,)).fetchone()
            if not known: raise HTTPException(422,'Group is not registered in this monitoring database')
        category=str(payload.get('category') or 'прочее').strip()[:80]
        if len(note)>1000: raise HTTPException(422,'Description is too long (max 1000 chars)')
        cur=con.execute('INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)',(wallet_id,amount,'USDT',category,note,int(time.time()),int(user['id']),str(user.get('first_name') or 'Admin'),group_id))
        result=dict(con.execute('SELECT * FROM expenses WHERE id=?',(cur.lastrowid,)).fetchone())
    if group_id is not None:
        message=(f"📤 <b>РУЧНОЙ РАСХОД</b>\n\n"
                 f"👛 Кошелёк: <b>{html_escape(wallet_name)}</b>\n"
                 f"💸 Сумма: <b>−{html_escape(amount)} USDT</b>\n"
                 f"📝 Назначение: {html_escape(note)}\n"
                 f"🧾 Запись #{result['id']}")
        try:
            telegram_send_message(int(group_id),message)
            result['group_notification_sent']=True
        except Exception:
            result['group_notification_sent']=False
    return result

@app.get('/api/v1/member/requests')
def my_requests(limit: int = Query(50,ge=1,le=200), user: dict = Depends(current_user)):
    with connect() as con:
        out={}
        for key,table in (('payouts','payout_requests'),('expenses','expense_requests')):
            if not table_exists(con,table): out[key]=[]; continue
            if user.get('is_admin'): found=con.execute(f'SELECT * FROM "{table}" ORDER BY id DESC LIMIT ?',(limit,)).fetchall()
            else: found=con.execute(f'SELECT * FROM "{table}" WHERE requester_id=? ORDER BY id DESC LIMIT ?',(int(user['id']),limit)).fetchall()
            out[key]=[dict(r) for r in found]
            if key=='expenses':
                for item in out[key]: item['has_screenshot']=bool(item.get('screenshot_file_id') or local_receipt_for(int(item['id'])))
            elif key=='payouts':
                for item in out[key]: item['has_screenshot']=bool(item.get('screenshot_file_id') or local_payout_proof_for(int(item['id'])))
        return out

# Serve the Telegram Mini App from the same origin as the API.
from fastapi.staticfiles import StaticFiles
WEB_DIR = APP_DIR / 'web'
if WEB_DIR.is_dir():
    app.mount('/', StaticFiles(directory=str(WEB_DIR), html=True), name='web')
),
    _:dict=Depends(admin)
):
    sql='SELECT e.*,w.name AS wallet_name FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id'
    where=[]; params=[]
    if group_id is not None: where.append('e.group_id=?'); params.append(group_id)
    if wallet_id is not None: where.append('e.wallet_id=?'); params.append(wallet_id)
    if period!='all':
        seconds=int(period)*24*60*60
        where.append('e.created_at>=?'); params.append(int(time.time())-seconds)
    if where: sql+=' WHERE '+' AND '.join(where)
    sql+=' ORDER BY e.created_at DESC,e.id DESC LIMIT ? OFFSET ?'; params.extend([limit,offset])
    return rows(sql,tuple(params))

@app.get('/api/v1/expenses/report')
def expenses_report(period: str = Query('all', pattern='^(1|7|30|all)$'), group_id: int | None = None, wallet_id: int | None = None, _: dict = Depends(admin)):
    now = int(time.time())
    since = {'1': now - 86400, '7': now - 7 * 86400, '30': now - 30 * 86400}.get(period)
    where=[]; params=[]
    if since is not None:
        where.append('e.created_at >= ?'); params.append(since)
    if group_id is not None:
        where.append('e.group_id = ?'); params.append(group_id)
    if wallet_id is not None:
        where.append('e.wallet_id = ?'); params.append(wallet_id)
    sql='SELECT e.*, w.name AS wallet_name FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id'
    if where: sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY e.created_at DESC, e.id DESC'
    with connect() as con:
        found=[dict(r) for r in con.execute(sql,tuple(params)).fetchall()]
    total=sum((Decimal(str(r.get('amount') or '0')) for r in found),Decimal('0'))
    by_wallet={}
    by_group={}
    for r in found:
        wallet=r.get('wallet_name') or 'Без кошелька'
        group=str(r.get('group_id') or 'Без группы')
        by_wallet[wallet]=by_wallet.get(wallet,Decimal('0'))+Decimal(str(r.get('amount') or '0'))
        by_group[group]=by_group.get(group,Decimal('0'))+Decimal(str(r.get('amount') or '0'))
    return {'period':period,'count':len(found),'total':format(total,'f'),
            'by_wallet':[{'name':k,'total':format(v,'f')} for k,v in sorted(by_wallet.items(),key=lambda x:x[1],reverse=True)],
            'by_group':[{'group_id':k,'total':format(v,'f')} for k,v in sorted(by_group.items(),key=lambda x:x[1],reverse=True)],
            'items':found}

@app.get('/api/v1/expenses/export')
def export_expenses(period: str = Query('all', pattern='^(1|7|30|all)$'), group_id: int | None = None, wallet_id: int | None = None, _: dict = Depends(admin)):
    import csv, io
    report=expenses_report(period,group_id,wallet_id,{'is_admin':True})
    output=io.StringIO()
    writer=csv.writer(output,delimiter=';')
    writer.writerow(['ID','Дата','Кошелёк','Группа','Сумма','Валюта','Категория','Назначение','Автор'])
    for r in reversed(report['items']):
        created=datetime.fromtimestamp(int(r['created_at']),timezone.utc).astimezone().strftime('%d.%m.%Y %H:%M:%S')
        writer.writerow([r['id'],created,r.get('wallet_name') or '',r.get('group_id') or '',str(r.get('amount') or '').replace('.',','),r.get('currency') or 'USDT',r.get('category') or '',r.get('note') or '',r.get('created_by_name') or ''])
    data=('\ufeff'+output.getvalue()).encode('utf-8')
    return Response(content=data,media_type='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="expenses_{period}.csv"'})

@app.delete('/api/v1/expenses/{expense_id}')
def delete_expense(expense_id: int, _: dict = Depends(admin)):
    with write_connect() as con:
        require_columns(con,'expenses',{'id'})
        row=con.execute('SELECT id FROM expenses WHERE id=?',(expense_id,)).fetchone()
        if not row: raise HTTPException(404,'Expense not found')
        # Keep request history intact; only remove the ledger entry itself.
        con.execute('DELETE FROM expenses WHERE id=?',(expense_id,))
    return {'deleted':expense_id}

@app.get('/api/v1/requests/payouts')
def get_payout_requests(limit:int=Query(100,ge=1,le=500), offset:int=Query(0,ge=0), status:str|None=None, _:dict=Depends(admin)):
    sql='SELECT * FROM payout_requests'; params=[]
    if status: sql+=' WHERE status=?'; params.append(status)
    sql+=' ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?'; params.extend([limit,offset])
    return rows(sql,tuple(params))

def local_receipt_for(request_id: int) -> Path | None:
    for suffix in ('.jpg','.jpeg','.png','.webp'):
        candidate = RECEIPTS_DIR / f'{request_id}{suffix}'
        if candidate.is_file(): return candidate
    return None

@app.get('/api/v1/requests/expenses/{request_id}/screenshot')
def get_expense_screenshot(request_id: int, user: dict = Depends(current_user)):
    with connect() as con:
        require_columns(con,'expense_requests',{'id','requester_id','group_id','screenshot_file_id'})
        row=con.execute('SELECT id,requester_id,group_id,screenshot_file_id FROM expense_requests WHERE id=?',(request_id,)).fetchone()
        if not row: raise HTTPException(404,'Expense request not found')
        if not user.get('is_admin'):
            if int(row['requester_id'] or 0) != int(user['id']): raise HTTPException(403,'You can only view your own receipt')
            if not telegram_group_member(int(row['group_id']),int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    path=local_receipt_for(request_id)
    if path:
        media={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}[path.suffix.lower()]
        return FileResponse(path,media_type=media,filename=path.name,headers={'Cache-Control':'private, no-store'})
    file_id=row['screenshot_file_id']
    if file_id and BOT_TOKEN:
        try:
            meta_url=f'https://api.telegram.org/bot{BOT_TOKEN}/getFile?{urllib.parse.urlencode({"file_id":file_id})}'
            with urllib.request.urlopen(meta_url,timeout=10) as response: meta=json.loads(response.read().decode('utf-8'))
            if not meta.get('ok'): raise RuntimeError('Telegram getFile failed')
            remote_path=str(meta['result']['file_path'])
            file_url=f'https://api.telegram.org/file/bot{BOT_TOKEN}/{urllib.parse.quote(remote_path,safe="/")}'
            with urllib.request.urlopen(file_url,timeout=15) as response: image_bytes=response.read(8*1024*1024+1)
            if len(image_bytes)>8*1024*1024: raise HTTPException(413,'Stored screenshot exceeds 8 MB')
            suffix=Path(remote_path).suffix.lower()
            media={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}.get(suffix,'application/octet-stream')
            return Response(image_bytes,media_type=media,headers={'Cache-Control':'private, no-store','Content-Disposition':f'inline; filename=receipt{suffix}'})
        except HTTPException: raise
        except Exception as exc: raise HTTPException(502,'Could not retrieve screenshot from Telegram') from exc
    raise HTTPException(404,'No screenshot is stored for this request')

@app.get('/api/v1/requests/expenses')
def get_expense_requests(limit:int=Query(100,ge=1,le=500), offset:int=Query(0,ge=0), status:str|None=None, _:dict=Depends(admin)):
    sql='SELECT * FROM expense_requests'; params=[]
    if status: sql+=' WHERE status=?'; params.append(status)
    sql+=' ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?'; params.extend([limit,offset])
    result=rows(sql,tuple(params))
    for item in result: item['has_screenshot']=bool(item.get('screenshot_file_id') or local_receipt_for(int(item['id'])))
    return result

# ------------------------- Stage 2: controlled write API -------------------------
@app.post('/api/v1/admin/wallets/refresh-balances')
def refresh_wallet_balances(_: dict = Depends(admin)):
    if not TRONGRID_API_KEY and not BOT_TOKEN:
        # A key is optional on public TronGrid, but this message helps diagnose a restricted endpoint.
        pass
    with connect() as con:
        wallet_rows=[dict(r) for r in con.execute('SELECT id,name,address FROM wallets ORDER BY id').fetchall()]
    if not wallet_rows:
        return {'updated':0,'failed':0,'items':[]}
    results=[]
    for wallet in wallet_rows:
        owner_hex=tron_address_hex(str(wallet['address']))
        if not owner_hex:
            results.append({'id':wallet['id'],'name':wallet['name'],'ok':False,'error':'Invalid stored TRON address'})
            continue
        payload={'owner_address':owner_hex,'contract_address':tron_address_hex(USDT_CONTRACT),
                 'function_selector':'balanceOf(address)','parameter':owner_hex[2:].lower().rjust(64,'0'),'visible':False}
        headers={'Content-Type':'application/json','Accept':'application/json'}
        if TRONGRID_API_KEY: headers['TRON-PRO-API-KEY']=TRONGRID_API_KEY
        request=urllib.request.Request('https://api.trongrid.io/wallet/triggerconstantcontract',data=json.dumps(payload).encode(),headers=headers,method='POST')
        try:
            with urllib.request.urlopen(request,timeout=20) as response: body=json.loads(response.read().decode('utf-8'))
            values=body.get('constant_result') or []
            if body.get('result',{}).get('result') is False or not values: raise ValueError('TRONGrid did not return balanceOf result')
            balance=Decimal(int(values[0],16))/Decimal(10**6)
            results.append({'id':wallet['id'],'name':wallet['name'],'ok':True,'balance':format(balance,'f')})
        except Exception as exc:
            results.append({'id':wallet['id'],'name':wallet['name'],'ok':False,'error':str(exc)[:180]})
    successful=[r for r in results if r['ok']]
    if successful:
        now=int(time.time())
        with write_connect() as con:
            require_columns(con,'wallets',{'id','blockchain_balance','balance_updated_at'})
            con.executemany('UPDATE wallets SET blockchain_balance=?,balance_updated_at=? WHERE id=?',[(r['balance'],now,r['id']) for r in successful])
    return {'updated':len(successful),'failed':len(results)-len(successful),'items':results}

@app.post('/api/v1/admin/wallets/{wallet_id}/pin')
def pin_wallet_in_group(wallet_id: int, _: dict = Depends(admin)):
    with connect() as con:
        row=con.execute('SELECT id,name,address,group_id FROM wallets WHERE id=?',(wallet_id,)).fetchone()
    if not row: raise HTTPException(404,'Wallet not found')
    if row['group_id'] is None: raise HTTPException(409,'Bind this wallet to a Telegram group first')
    message=(f"👛 <b>КОШЕЛЁК {html_escape(str(row['name']))}</b>\n\n"
             f"<code>{html_escape(str(row['address']))}</code>\n\n"
             "⚠️ Проверяйте адрес перед отправкой средств.")
    try:
        message_id=telegram_send_message(int(row['group_id']),message)
    except Exception as exc:
        raise HTTPException(502,f'Could not publish wallet message: {str(exc)[:200]}') from exc
    try:
        telegram_pin_message(int(row['group_id']),message_id)
        return {'sent':True,'pinned':True,'message_id':message_id}
    except Exception as exc:
        return {'sent':True,'pinned':False,'message_id':message_id,'warning':str(exc)[:200]}

@app.post('/api/v1/wallets', status_code=201)
def create_wallet(payload: dict = Body(...), _: dict = Depends(admin)):
    name, address = str(payload.get('name','')).strip(), str(payload.get('address','')).strip()
    if not name or len(name) > 80: raise HTTPException(422, 'Name is required (max 80 chars)')
    if not valid_tron_address(address): raise HTTPException(422, 'Invalid TRON address or Base58Check checksum')
    with write_connect() as con:
        require_columns(con, 'wallets', {'name','address','added_at'})
        try: cur=con.execute('INSERT INTO wallets(name,address,added_at) VALUES(?,?,?)',(name,address,int(time.time())))
        except sqlite3.IntegrityError as e: raise HTTPException(409,'Wallet address already exists') from e
        return dict(con.execute('SELECT * FROM wallets WHERE id=?',(cur.lastrowid,)).fetchone())

@app.patch('/api/v1/wallets/{wallet_id}')
def rename_wallet(wallet_id: int, payload: dict = Body(...), _: dict = Depends(admin)):
    name=str(payload.get('name','')).strip()
    if not name or len(name)>80: raise HTTPException(422,'Name is required (max 80 chars)')
    with write_connect() as con:
        require_columns(con,'wallets',{'id','name'})
        cur=con.execute('UPDATE wallets SET name=? WHERE id=?',(name,wallet_id))
        if not cur.rowcount: raise HTTPException(404,'Wallet not found')
        return dict(con.execute('SELECT * FROM wallets WHERE id=?',(wallet_id,)).fetchone())

@app.put('/api/v1/wallets/{wallet_id}/group')
def bind_wallet_group(wallet_id: int, payload: dict = Body(...), _: dict = Depends(admin)):
    group_id=payload.get('group_id')
    if group_id is not None:
        try: group_id=int(group_id)
        except Exception: raise HTTPException(422,'group_id must be an integer or null')
        if group_id >= 0: raise HTTPException(422,'Telegram group ID must be negative')
    with write_connect() as con:
        require_columns(con,'wallets',{'id','group_id'})
        if group_id is not None:
            if not table_exists(con,'bot_groups') or not con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(group_id,)).fetchone():
                raise HTTPException(422,'Group is not registered or the bot is no longer in that group')
        cur=con.execute('UPDATE wallets SET group_id=? WHERE id=?',(group_id,wallet_id))
        if not cur.rowcount: raise HTTPException(404,'Wallet not found')
        return dict(con.execute('SELECT id,name,address,group_id,blockchain_balance,balance_updated_at FROM wallets WHERE id=?',(wallet_id,)).fetchone())

@app.delete('/api/v1/wallets/{wallet_id}')
def delete_wallet(wallet_id: int, _: dict = Depends(admin)):
    with write_connect() as con:
        require_columns(con,'wallets',{'id'})
        linked=[]
        for table in ('transactions','expenses','expense_requests'):
            if table_exists(con,table):
                cols={r['name'] for r in con.execute(f'PRAGMA table_info("{table}")')}
                if 'wallet_id' in cols and con.execute(f'SELECT 1 FROM "{table}" WHERE wallet_id=? LIMIT 1',(wallet_id,)).fetchone(): linked.append(table)
        if linked: raise HTTPException(409,'Wallet has history ('+', '.join(linked)+'); unlink it instead')
        if table_exists(con,'wallet_monitor_state'):
            con.execute('DELETE FROM wallet_monitor_state WHERE wallet_id=?',(wallet_id,))
        cur=con.execute('DELETE FROM wallets WHERE id=?',(wallet_id,))
        if not cur.rowcount: raise HTTPException(404,'Wallet not found')
        return {'deleted':wallet_id}

def telegram_send_message(chat_id: int, message: str) -> int:
    if not BOT_TOKEN:
        raise RuntimeError('BOT_TOKEN is not configured')
    url=f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage'
    data=urllib.parse.urlencode({'chat_id':chat_id,'text':message,'parse_mode':'HTML','disable_web_page_preview':'true'}).encode()
    req=urllib.request.Request(url,data=data,headers={'Content-Type':'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req,timeout=10) as response:
        result=json.loads(response.read().decode('utf-8'))
    if not result.get('ok'):
        raise RuntimeError(str(result.get('description') or 'Telegram sendMessage failed'))
    return int(result['result']['message_id'])



def telegram_pin_message(chat_id: int, message_id: int) -> None:
    if not BOT_TOKEN: raise RuntimeError('BOT_TOKEN is not configured')
    url=f'https://api.telegram.org/bot{BOT_TOKEN}/pinChatMessage'
    data=urllib.parse.urlencode({'chat_id':chat_id,'message_id':message_id,'disable_notification':'true'}).encode()
    req=urllib.request.Request(url,data=data,headers={'Content-Type':'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req,timeout=10) as response: result=json.loads(response.read().decode('utf-8'))
    if not result.get('ok'): raise RuntimeError(str(result.get('description') or 'Telegram pinChatMessage failed'))


def telegram_send_photo(chat_id: int, caption: str, image_bytes: bytes, filename: str, content_type: str) -> tuple[int,str]:
    if not BOT_TOKEN: raise RuntimeError('BOT_TOKEN is not configured')
    boundary='----USDTMonitoringBoundary7MA4YWxkTrZu0gW'
    parts=[]
    def field(name: str, value: str):
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n').encode())
    field('chat_id',str(chat_id)); field('caption',caption); field('parse_mode','HTML')
    head=(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
          f'Content-Type: {content_type}\r\n\r\n').encode()
    body=b''.join(parts)+head+image_bytes+f'\r\n--{boundary}--\r\n'.encode()
    req=urllib.request.Request(f'https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto',data=body,headers={'Content-Type':f'multipart/form-data; boundary={boundary}'})
    with urllib.request.urlopen(req,timeout=20) as response: result=json.loads(response.read().decode('utf-8'))
    if not result.get('ok'): raise RuntimeError(str(result.get('description') or 'Telegram sendPhoto failed'))
    msg=result['result']; photo=(msg.get('photo') or [])[-1]
    return int(msg['message_id']),str(photo.get('file_id') or '')


def notify_admins_photo(message: str, image_bytes: bytes, filename: str, content_type: str) -> list[tuple[int,int,str]]:
    delivered=[]
    for admin_id in sorted(ADMIN_IDS):
        try:
            mid,file_id=telegram_send_photo(admin_id,message,image_bytes,filename,content_type)
            delivered.append((admin_id,mid,file_id))
        except Exception:
            continue
    return delivered

def notify_admins(message: str) -> list[tuple[int,int]]:
    delivered=[]
    for admin_id in sorted(ADMIN_IDS):
        try:
            delivered.append((admin_id,telegram_send_message(admin_id,message)))
        except Exception:
            # A user must open the bot in private chat before the bot can DM them.
            continue
    return delivered

@app.post('/api/v1/requests/payouts', status_code=201)
def create_payout(payload: dict = Body(...), user: dict = Depends(current_user)):
    gid=payload.get('group_id'); address=str(payload.get('wallet_address','')).strip(); purpose=str(payload.get('purpose','')).strip()
    if not isinstance(gid,int) or gid>=0: raise HTTPException(422,'Valid group_id required')
    if not user.get('is_admin') and not telegram_group_member(gid, int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    if not valid_tron_address(address): raise HTTPException(422,'Invalid TRON address or Base58Check checksum')
    if not purpose or len(purpose)>500: raise HTTPException(422,'Purpose required (max 500 chars)')
    amount=positive_amount(payload.get('amount'))
    with write_connect() as con:
        require_columns(con, 'payout_requests', {'source_chat_id','source_chat_title','requester_id','requester_name','requester_username','wallet_address','amount','purpose','created_at','status'})
        known=False
        if table_exists(con,'bot_groups') and con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(gid,)).fetchone(): known=True
        for table,col in (('wallets','group_id'),('expenses','group_id'),('expense_requests','group_id'),('payout_requests','source_chat_id')):
            if table_exists(con,table) and col in {r['name'] for r in con.execute(f'PRAGMA table_info("{table}")')}:
                if con.execute(f'SELECT 1 FROM "{table}" WHERE "{col}"=? LIMIT 1',(gid,)).fetchone(): known=True; break
        if not known: raise HTTPException(403,'Group is not registered in this monitoring database')
        title=str(gid)
        if table_exists(con,'bot_groups'):
            group_row=con.execute('SELECT title FROM bot_groups WHERE chat_id=?',(gid,)).fetchone()
            if group_row and group_row['title']: title=str(group_row['title'])[:255]
        if title == str(gid) and table_exists(con,'payout_requests'):
            prior=con.execute("SELECT source_chat_title FROM payout_requests WHERE source_chat_id=? AND source_chat_title<>'' ORDER BY id DESC LIMIT 1",(gid,)).fetchone()
            if prior: title=str(prior['source_chat_title'])[:255]
        cur=con.execute('INSERT INTO payout_requests(source_chat_id,source_chat_title,requester_id,requester_name,requester_username,wallet_address,amount,purpose,created_at) VALUES(?,?,?,?,?,?,?,?,?)',(gid,title,int(user['id']),str(user.get('first_name') or 'Telegram user'),user.get('username'),address,amount,purpose,int(time.time())))
        request_id=cur.lastrowid
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    message=(f"💸 <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id}</b>\n\n"
             f"👤 Пользователь: {html_escape(str(user.get('first_name') or 'Telegram user'))} · <code>{int(user['id'])}</code>\n"
             f"💰 Сумма: <b>{html_escape(amount)} USDT</b>\n"
             f"👛 Получатель: <code>{html_escape(address)}</code>\n"
             f"📝 Назначение: {html_escape(purpose)}\n"
             f"👥 Группа: {html_escape(title)}")
    delivered=notify_admins(message)
    with write_connect() as con:
        cols={r['name'] for r in con.execute('PRAGMA table_info("payout_requests")')}
        if delivered and {'admin_id','admin_message_id'} <= cols:
            con.execute('UPDATE payout_requests SET admin_id=?,admin_message_id=? WHERE id=?',(delivered[0][0],delivered[0][1],request_id))
        elif not delivered:
            con.execute("UPDATE payout_requests SET status='delivery_failed' WHERE id=?",(request_id,))
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    return result

@app.post('/api/v1/requests/payouts/{request_id}/status')
def set_payout_status(request_id: int, payload: dict = Body(...), user: dict = Depends(admin)):
    import re
    status=str(payload.get('status',''))
    if status not in {'awaiting_confirmation','cancelled','paid'}: raise HTTPException(422,'Unsupported payout status')
    now=int(time.time())
    tx=None
    # Do slow external chain verification before opening a SQLite write transaction.
    # The state is checked again after verification to prevent a stale concurrent update.
    if status=='paid':
        tx=str(payload.get('tx_hash','')).strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', tx):
            raise HTTPException(422,'A valid 64-character TRON transaction hash is required to confirm payment')
        with connect() as check_con:
            require_columns(check_con,'payout_requests',{'id','status','wallet_address','amount'})
            payout=check_con.execute('SELECT status,wallet_address,amount FROM payout_requests WHERE id=?',(request_id,)).fetchone()
            if not payout: raise HTTPException(404,'Request not found')
            if payout['status']!='awaiting_confirmation': raise HTTPException(409,f"Invalid transition {payout['status']} -> paid")
            verify_tron_payout(tx,str(payout['wallet_address']),str(payout['amount']))
    with write_connect() as con:
        require_columns(con,'payout_requests',{'id','status','admin_id','confirmation_admin_id','confirmation_started_at','paid_at','tx_hash'})
        row=con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone()
        if not row: raise HTTPException(404,'Request not found')
        old=row['status']; allowed={'pending':{'awaiting_confirmation','cancelled'},'delivery_failed':{'awaiting_confirmation','cancelled'},'awaiting_confirmation':{'paid','cancelled'}}
        if status not in allowed.get(old,set()): raise HTTPException(409,f'Invalid transition {old} -> {status}')
        if status=='awaiting_confirmation':
            con.execute('UPDATE payout_requests SET status=?,confirmation_admin_id=?,confirmation_started_at=?,admin_id=? WHERE id=?',(status,int(user['id']),now,int(user['id']),request_id))
        elif status=='paid':
            duplicate=con.execute("SELECT 1 FROM payout_requests WHERE lower(COALESCE(tx_hash,''))=? AND id<>? AND status='paid' LIMIT 1",(tx,request_id)).fetchone()
            if duplicate: raise HTTPException(409,'This TXID is already assigned to another paid request')
            con.execute('UPDATE payout_requests SET status=?,paid_at=?,tx_hash=?,admin_id=? WHERE id=?',(status,now,tx,int(user['id']),request_id))
        else:
            con.execute('UPDATE payout_requests SET status=?,confirmation_admin_id=NULL,admin_id=? WHERE id=?',(status,int(user['id']),request_id))
        result=dict(con.execute('SELECT * FROM payout_requests WHERE id=?',(request_id,)).fetchone())
    if status in {'paid','cancelled'}:
        if status=='paid':
            group_message=(f"✅ <b>ВЫПЛАТА ВЫПОЛНЕНА · #{request_id}</b>\n\n"
                           f"💰 Сумма: <b>{html_escape(str(result['amount']))} USDT</b>\n"
                           f"👛 Получатель: <code>{html_escape(str(result['wallet_address']))}</code>\n"
                           f"📝 Назначение: {html_escape(str(result['purpose'] or '—'))}\n"
                           f"🔗 <a href=\"https://tronscan.org/#/transaction/{tx}\">Проверить транзакцию</a>\n"
                           f"<code>{tx}</code>")
        else:
            group_message=(f"❌ <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id} ОТМЕНЕНА</b>\n\n"
                           f"💰 Сумма: {html_escape(str(result['amount']))} USDT\n"
                           f"👛 Получатель: <code>{html_escape(str(result['wallet_address']))}</code>\n"
                           f"📝 Назначение: {html_escape(str(result['purpose'] or '—'))}")
        try:
            telegram_send_message(int(result['source_chat_id']),group_message)
            result['group_notification_sent']=True
        except Exception:
            result['group_notification_sent']=False
    return result

@app.post('/api/v1/requests/expenses/{request_id}/decision')
def decide_expense(request_id: int, payload: dict = Body(...), user: dict = Depends(admin)):
    action=str(payload.get('action',''))
    if action not in {'approve','reject'}: raise HTTPException(422,'action must be approve or reject')
    now=int(time.time())
    with write_connect() as con:
        require_columns(con,'expense_requests',{'id','group_id','amount','note','requester_id','requester_name','status','decided_at','decided_by','wallet_id','expense_id'})
        req=con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone()
        if not req: raise HTTPException(404,'Request not found')
        if req['status'] not in {'pending','delivery_failed'}: raise HTTPException(409,'Request already processed')
        if action=='reject':
            con.execute("UPDATE expense_requests SET status='rejected',decided_at=?,decided_by=? WHERE id=? AND status IN ('pending','delivery_failed')",(now,int(user['id']),request_id))
        else:
            wid=payload.get('wallet_id')
            if not isinstance(wid,int): raise HTTPException(422,'wallet_id required')
            require_columns(con,'wallets',{'id','group_id'})
            if not con.execute('SELECT 1 FROM wallets WHERE id=? AND group_id=?',(wid,req['group_id'])).fetchone(): raise HTTPException(422,'Wallet is not linked to this group')
            require_columns(con,'expenses',{'wallet_id','amount','currency','category','note','created_at','created_by','created_by_name','group_id'})
            cur=con.execute('INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)',(wid,req['amount'],'USDT','расход группы',req['note'],now,req['requester_id'],req['requester_name'],req['group_id']))
            con.execute("UPDATE expense_requests SET status='approved',wallet_id=?,decided_at=?,decided_by=?,expense_id=? WHERE id=? AND status IN ('pending','delivery_failed')",(wid,now,int(user['id']),cur.lastrowid,request_id))
        result=dict(con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone())
    if action=='approve':
        group_message=(f"📤 <b>ПОДТВЕРЖДЁННЫЙ РАСХОД</b>\n\n"
                       f"👤 {html_escape(str(req['requester_name']))}\n"
                       f"💸 −{html_escape(str(req['amount']))} USDT\n"
                       f"📝 {html_escape(str(req['note'] or '—'))}\n"
                       f"🧾 Запись #{result.get('expense_id')}")
        requester_message=(f"✅ Ваша заявка на расход подтверждена · #{request_id}\n"
                           f"Сумма: {html_escape(str(req['amount']))} USDT\nОписание: {html_escape(str(req['note'] or '—'))}")
    else:
        group_message=(f"❌ <b>ЗАЯВКА НА РАСХОД #{request_id} ОТКЛОНЕНА</b>\n\n"
                       f"👤 {html_escape(str(req['requester_name']))}\n"
                       f"💸 {html_escape(str(req['amount']))} USDT\n"
                       f"📝 {html_escape(str(req['note'] or '—'))}")
        requester_message=(f"❌ Ваша заявка на расход отклонена · #{request_id}\n"
                           f"Сумма: {html_escape(str(req['amount']))} USDT\nОписание: {html_escape(str(req['note'] or '—'))}")
    try:
        telegram_send_message(int(req['group_id']),group_message)
        result['group_notification_sent']=True
    except Exception:
        result['group_notification_sent']=False
    try:
        if req['requester_id'] is not None: telegram_send_message(int(req['requester_id']),requester_message)
        result['requester_notified']=True
    except Exception:
        result['requester_notified']=False
    return result

@app.post('/api/v1/requests/expenses', status_code=201)
def create_expense_request(
    group_id: int = Form(...), amount: str = Form(...), note: str = Form(...),
    screenshot: UploadFile | None = File(default=None), user: dict = Depends(current_user)
):
    gid=group_id
    if gid>=0: raise HTTPException(422,'Valid group_id required')
    if not user.get('is_admin') and not telegram_group_member(gid,int(user['id'])): raise HTTPException(403,'You are not a member of this Telegram group')
    with connect() as check_con:
        registered = table_exists(check_con,'bot_groups') and check_con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(gid,)).fetchone()
    if not registered: raise HTTPException(403,'Group is not registered in this monitoring database')
    amount=positive_amount(amount); note=note.strip()
    if not note or len(note)>1000: raise HTTPException(422,'Expense description is required (max 1000 chars)')
    image_bytes=None; filename='receipt.jpg'; content_type='image/jpeg'
    if screenshot is not None and screenshot.filename:
        content_type=screenshot.content_type or ''
        if content_type not in {'image/jpeg','image/png','image/webp'}: raise HTTPException(422,'Screenshot must be JPG, PNG or WEBP')
        image_bytes=screenshot.file.read(8*1024*1024+1)
        if len(image_bytes)>8*1024*1024: raise HTTPException(413,'Screenshot must be 8 MB or smaller')
        valid_image = (content_type=='image/jpeg' and image_bytes.startswith(b'\xff\xd8\xff')) or (content_type=='image/png' and image_bytes.startswith(b'\x89PNG\r\n\x1a\n')) or (content_type=='image/webp' and len(image_bytes)>=12 and image_bytes[:4]==b'RIFF' and image_bytes[8:12]==b'WEBP')
        if not valid_image: raise HTTPException(422,'Uploaded file content does not match JPG, PNG or WEBP format')
        filename={'image/jpeg':'receipt.jpg','image/png':'receipt.png','image/webp':'receipt.webp'}[content_type]
    with write_connect() as con:
        require_columns(con,'expense_requests',{'group_id','requester_id','requester_name','amount','note','status','created_at'})
        cur=con.execute("INSERT INTO expense_requests(group_id,requester_id,requester_name,amount,note,status,created_at) VALUES(?,?,?,?,?,'pending',?)",(gid,int(user['id']),str(user.get('first_name') or 'Telegram user'),amount,note,int(time.time())))
        request_id=cur.lastrowid
        result=dict(con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone())
    if image_bytes:
        try:
            RECEIPTS_DIR.mkdir(parents=True,exist_ok=True)
            suffix={'image/jpeg':'.jpg','image/png':'.png','image/webp':'.webp'}[content_type]
            temp_path=RECEIPTS_DIR / f'{request_id}{suffix}.tmp'
            final_path=RECEIPTS_DIR / f'{request_id}{suffix}'
            temp_path.write_bytes(image_bytes)
            temp_path.replace(final_path)
        except OSError:
            raise HTTPException(507,'Could not securely store the receipt image')
    with connect() as con:
        group_title=str(gid)
        if table_exists(con,'bot_groups'):
            row=con.execute('SELECT title FROM bot_groups WHERE chat_id=?',(gid,)).fetchone()
            if row: group_title=row['title']
    message=(f"🆕 <b>ЗАЯВКА НА РАСХОД #{request_id}</b>\n\n"
             f"👥 Группа: {html_escape(group_title)}\n"
             f"👤 Автор: {html_escape(str(user.get('first_name') or 'Telegram user'))} · <code>{int(user['id'])}</code>\n"
             f"💸 Сумма: <b>−{html_escape(amount)} USDT</b>\n"
             f"📝 Описание: {html_escape(note)}\n\n"
             "Согласуй заявку в админке USDT MONITORING.")
    if image_bytes:
        delivered=notify_admins_photo(message,image_bytes,filename,content_type)
        admin_pairs=[(a,m) for a,m,_ in delivered]
        file_id=delivered[0][2] if delivered else None
    else:
        admin_pairs=notify_admins(message); file_id=None
    with write_connect() as con:
        cols={r['name'] for r in con.execute('PRAGMA table_info("expense_requests")')}
        if 'admin_message_ids' in cols:
            con.execute('UPDATE expense_requests SET admin_message_ids=? WHERE id=?',(','.join(f'{a}:{m}' for a,m in admin_pairs),request_id))
        if file_id and 'screenshot_file_id' in cols:
            con.execute('UPDATE expense_requests SET screenshot_file_id=? WHERE id=?',(file_id,request_id))
        if not admin_pairs:
            con.execute("UPDATE expense_requests SET status='delivery_failed' WHERE id=?",(request_id,))
        result=dict(con.execute('SELECT * FROM expense_requests WHERE id=?',(request_id,)).fetchone())
    return result

@app.post('/api/v1/admin/expenses', status_code=201)
def create_manual_expense(payload: dict = Body(...), user: dict = Depends(admin)):
    amount=positive_amount(payload.get('amount')); note=str(payload.get('note','')).strip()
    if not note: raise HTTPException(422,'Description is required')
    wallet_id=payload.get('wallet_id'); group_id=payload.get('group_id')
    if group_id is not None:
        try: group_id=int(group_id)
        except Exception: raise HTTPException(422,'group_id must be an integer or null')
        if group_id >= 0: raise HTTPException(422,'Telegram group ID must be negative')
    wallet_name='без привязки к кошельку'
    with write_connect() as con:
        require_columns(con,'expenses',{'wallet_id','amount','currency','category','note','created_at','created_by','created_by_name','group_id'})
        if wallet_id is not None:
            try: wallet_id=int(wallet_id)
            except Exception: raise HTTPException(422,'wallet_id must be an integer')
            w=con.execute('SELECT id,group_id,name FROM wallets WHERE id=?',(wallet_id,)).fetchone()
            if not w: raise HTTPException(404,'Wallet not found')
            wallet_name=str(w['name'])
            if group_id is None: group_id=w['group_id']
            elif w['group_id'] is not None and int(group_id)!=int(w['group_id']): raise HTTPException(422,'Wallet belongs to another group')
        if group_id is not None:
            known = table_exists(con,'bot_groups') and con.execute("SELECT 1 FROM bot_groups WHERE chat_id=? AND bot_status NOT IN ('left','kicked')",(group_id,)).fetchone()
            if not known: raise HTTPException(422,'Group is not registered in this monitoring database')
        category=str(payload.get('category') or 'прочее').strip()[:80]
        if len(note)>1000: raise HTTPException(422,'Description is too long (max 1000 chars)')
        cur=con.execute('INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)',(wallet_id,amount,'USDT',category,note,int(time.time()),int(user['id']),str(user.get('first_name') or 'Admin'),group_id))
        result=dict(con.execute('SELECT * FROM expenses WHERE id=?',(cur.lastrowid,)).fetchone())
    if group_id is not None:
        message=(f"📤 <b>РУЧНОЙ РАСХОД</b>\n\n"
                 f"👛 Кошелёк: <b>{html_escape(wallet_name)}</b>\n"
                 f"💸 Сумма: <b>−{html_escape(amount)} USDT</b>\n"
                 f"📝 Назначение: {html_escape(note)}\n"
                 f"🧾 Запись #{result['id']}")
        try:
            telegram_send_message(int(group_id),message)
            result['group_notification_sent']=True
        except Exception:
            result['group_notification_sent']=False
    return result

@app.get('/api/v1/member/requests')
def my_requests(limit: int = Query(50,ge=1,le=200), user: dict = Depends(current_user)):
    with connect() as con:
        out={}
        for key,table in (('payouts','payout_requests'),('expenses','expense_requests')):
            if not table_exists(con,table): out[key]=[]; continue
            if user.get('is_admin'): found=con.execute(f'SELECT * FROM "{table}" ORDER BY id DESC LIMIT ?',(limit,)).fetchall()
            else: found=con.execute(f'SELECT * FROM "{table}" WHERE requester_id=? ORDER BY id DESC LIMIT ?',(int(user['id']),limit)).fetchall()
            out[key]=[dict(r) for r in found]
            if key=='expenses':
                for item in out[key]: item['has_screenshot']=bool(item.get('screenshot_file_id') or local_receipt_for(int(item['id'])))
        return out

# Serve the Telegram Mini App from the same origin as the API.
from fastapi.staticfiles import StaticFiles
WEB_DIR = APP_DIR / 'web'
if WEB_DIR.is_dir():
    app.mount('/', StaticFiles(directory=str(WEB_DIR), html=True), name='web')
