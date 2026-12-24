import ast
import importlib.util
import io
import sqlite3
import hashlib
import hmac
import json
import time
from contextlib import contextmanager
from urllib.parse import urlencode
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

def tron_address(seed: int) -> str:
    alphabet='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    payload=b'\x41'+seed.to_bytes(20,'big')
    checksum=hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    number=int.from_bytes(payload+checksum,'big')
    encoded=''
    while number:
        number, remainder=divmod(number,58)
        encoded=alphabet[remainder]+encoded
    return encoded


def make_database(path: Path):
    source = (ROOT / 'bot' / 'botTTT_ux_update.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    init_db = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'init_db')

    def db():
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        return con

    namespace = {'db': db, 'sqlite3': sqlite3}
    exec(compile(ast.Module(body=[init_db], type_ignores=[]), '<bot-init-db>', 'exec'), namespace)
    namespace['init_db']()
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO bot_groups(chat_id,title,chat_type,bot_status,updated_at) VALUES(-100123,'Test Group','supergroup','administrator',1)"
    )
    con.execute(
        "INSERT INTO wallets(name,address,added_at,group_id,blockchain_balance) VALUES(?,?,?,?,?)",
        ('Existing wallet', tron_address(1), 1, -100123, '123.45'),
    )
    con.execute(
        "INSERT INTO transactions(wallet_id,txid,event_key,from_address,to_address,amount,block_timestamp,notified) VALUES(1,?,?,?,?,?,?,1)",
        ('a' * 64, 'event1', tron_address(2), tron_address(1), '5.25', 2),
    )
    con.commit()
    con.close()


def load_app(monkeypatch, db_path: Path):
    monkeypatch.setenv('DB_PATH', str(db_path))
    monkeypatch.setenv('BOT_TOKEN', '')
    monkeypatch.setenv('ADMIN_IDS', '999,998')
    monkeypatch.setenv('LOCAL_DEV_AUTH', 'true')
    monkeypatch.setenv('CORS_ORIGINS', 'http://127.0.0.1')
    spec = importlib.util.spec_from_file_location('usdt_monitoring_test_app', ROOT / 'app' / 'main.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.APP_DIR = db_path.parent
    module.RECEIPTS_DIR = db_path.parent / 'private_uploads' / 'expense_receipts'
    module.PAYOUT_PROOFS_DIR = db_path.parent / 'private_uploads' / 'payout_proofs'
    module.telegram_group_member = lambda chat_id, user_id: True
    return module


def test_full_api_flow(tmp_path, monkeypatch):
    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    module.verify_tron_payout = lambda txid, recipient, amount: None
    client = TestClient(module.app, base_url='http://127.0.0.1')
    admin_headers = {'X-Dev-User': '999'}

    assert client.get('/health').json()['integrity_check'] == 'ok'
    assert client.get('/').status_code == 200
    assert client.get('/app.js').status_code == 200
    assert client.get('/styles.css').status_code == 200
    dev_config = client.get('/dev-config.js?dev_user=1001').text
    assert 'window.LOCAL_DEV_AUTH = true' in dev_config
    assert 'requestedDevUser' in dev_config
    assert client.get('/api/v1/auth/me', headers={'X-Dev-User':'1000'}).json()['role'] == 'member'
    assert client.get('/api/v1/overview', headers=admin_headers).json()['counts']['wallets'] == 1
    assert client.get('/api/v1/member/groups', headers={'X-Dev-User':'1000'}).json()[0]['chat_id'] == -100123
    assert client.get('/api/v1/member/group-data?group_id=-100123', headers={'X-Dev-User':'1000'}).status_code == 200
    admin_groups = client.get('/api/v1/groups', headers=admin_headers).json()
    assert admin_groups[0]['title'] == 'Test Group'
    assert admin_groups[0]['can_bind'] is True
    assert admin_groups[0]['wallet_balance_total'] == '123.45'
    assert admin_groups[0]['expense_total'] == '0'
    for amount in ('0.1', '0.2'):
        created_group_expense = client.post('/api/v1/admin/expenses', headers=admin_headers, json={
            'wallet_id': 1, 'amount': amount, 'note': 'Decimal precision check'
        })
        assert created_group_expense.status_code == 201
    admin_group_after_expenses = client.get('/api/v1/groups', headers=admin_headers).json()[0]
    assert admin_group_after_expenses['expense_total'] == '0.3'
    member_group_after_expenses = client.get('/api/v1/member/groups', headers={'X-Dev-User':'1000'}).json()[0]
    assert member_group_after_expenses['expense_total'] == '0.3'
    assert len(client.get('/api/v1/transactions', headers=admin_headers).json()) == 1
    assert len(client.get('/api/v1/transactions?wallet_id=1&group_id=-100123', headers=admin_headers).json()) == 1
    assert client.get('/api/v1/transactions?wallet_id=999', headers=admin_headers).json() == []
    assert client.get('/api/v1/transactions/count?group_id=-100123', headers=admin_headers).json()['total'] == 1
    assert client.get('/api/v1/transactions/count', headers={'X-Dev-User':'1000'}).status_code == 403

    module.telegram_send_message = lambda chat_id, message: 123
    module.telegram_pin_message = lambda chat_id, message_id: None
    pinned = client.post('/api/v1/admin/wallets/1/pin', headers=admin_headers)
    assert pinned.status_code == 200 and pinned.json()['pinned'] is True

    wallet = client.post('/api/v1/wallets', headers=admin_headers, json={'name': 'Second', 'address': tron_address(3)})
    assert wallet.status_code == 201
    wallet_id = wallet.json()['id']
    assert client.put(f'/api/v1/wallets/{wallet_id}/group', headers=admin_headers, json={'group_id': -100123}).status_code == 200
    assert client.patch(f'/api/v1/wallets/{wallet_id}', headers=admin_headers, json={'name': 'Renamed'}).status_code == 200

    expense = client.post('/api/v1/admin/expenses', headers=admin_headers, json={'wallet_id': wallet_id, 'amount': '2.5', 'note': 'Test expense'})
    assert expense.status_code == 201 and expense.json()['group_id'] == -100123

    payout = client.post('/api/v1/requests/payouts', headers=admin_headers, json={
        'group_id': -100123, 'wallet_address': tron_address(4), 'amount': '10', 'purpose': 'Test payout'
    })
    assert payout.status_code == 201 and payout.json()['status'] == 'pending'
    payout_id = payout.json()['id']
    assert client.post(f'/api/v1/requests/payouts/{payout_id}/status', headers=admin_headers, json={'status': 'awaiting_confirmation'}).status_code == 200
    invalid_paid = client.post(f'/api/v1/requests/payouts/{payout_id}/status', headers=admin_headers, json={'status': 'paid', 'tx_hash': 'bad'})
    assert invalid_paid.status_code == 422
    paid = client.post(f'/api/v1/requests/payouts/{payout_id}/status', headers=admin_headers, json={'status': 'paid', 'tx_hash': 'b' * 64})
    assert paid.status_code == 200 and paid.json()['status'] == 'paid'
    second_payout = client.post('/api/v1/requests/payouts', headers=admin_headers, json={
        'group_id': -100123, 'wallet_address': tron_address(5), 'amount': '10', 'purpose': 'Second test payout'
    }).json()
    assert client.post(f"/api/v1/requests/payouts/{second_payout['id']}/status", headers=admin_headers, json={'status':'awaiting_confirmation'}).status_code == 200
    duplicate_tx = client.post(f"/api/v1/requests/payouts/{second_payout['id']}/status", headers=admin_headers, json={'status':'paid','tx_hash':'b'*64})
    assert duplicate_tx.status_code == 409

    png = b'\x89PNG\r\n\x1a\n' + b'test-png-data'
    request = client.post('/api/v1/requests/expenses', headers=admin_headers, data={
        'group_id': '-100123', 'amount': '3.5', 'note': 'Test expense request'
    }, files={'screenshot': ('receipt.png', io.BytesIO(png), 'image/png')})
    assert request.status_code == 201 and request.json()['status'] == 'delivery_failed'
    request_id = request.json()['id']
    receipt = client.get(f'/api/v1/requests/expenses/{request_id}/screenshot', headers=admin_headers)
    assert receipt.status_code == 200 and receipt.content == png
    assert client.get(f'/api/v1/requests/expenses/{request_id}/screenshot', headers={'X-Dev-User':'1000'}).status_code == 403
    assert client.get('/api/v1/requests/expenses', headers=admin_headers).json()[0]['has_screenshot'] is True
    approved = client.post(f'/api/v1/requests/expenses/{request_id}/decision', headers=admin_headers, json={'action': 'approve', 'wallet_id': 1})
    assert approved.status_code == 200 and approved.json()['status'] == 'approved'

    assert client.get('/api/v1/member/requests', headers=admin_headers).status_code == 200
    assert client.get('/api/v1/admin/database-audit', headers=admin_headers).status_code == 200
    assert list((tmp_path / 'backups').glob('majestic_usdt_*.sqlite3'))


def test_local_dev_auth_is_not_exposed_on_public_host(tmp_path, monkeypatch):
    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    public_client = TestClient(module.app, base_url='https://monitor.example.com')
    assert public_client.get('/dev-config.js').text.find('window.LOCAL_DEV_AUTH = false') >= 0
    assert public_client.get('/api/v1/auth/me', headers={'X-Dev-User': '999'}).status_code == 403


def test_telegram_init_data_hmac(tmp_path, monkeypatch):
    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    module.BOT_TOKEN = '123456:TEST_TOKEN'
    client = TestClient(module.app, base_url='http://127.0.0.1')
    params = {
        'auth_date': str(int(time.time())),
        'user': json.dumps({'id': 999, 'first_name': 'Telegram', 'username': 'verified'}, separators=(',', ':')),
        'query_id': 'AAExample',
    }
    check = '\n'.join(f'{key}={value}' for key, value in sorted(params.items()))
    secret = hmac.new(b'WebAppData', module.BOT_TOKEN.encode(), hashlib.sha256).digest()
    params['hash'] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    response = client.get('/api/v1/auth/me', headers={'Authorization':'tma ' + urlencode(params)})
    assert response.status_code == 200
    assert response.json()['role'] == 'admin'


def test_missing_database_is_never_created(tmp_path, monkeypatch):
    db_path = tmp_path / 'majestic_usdt.sqlite3'
    module = load_app(monkeypatch, db_path)
    client = TestClient(module.app, base_url='http://127.0.0.1')
    response = client.get('/health')
    assert response.status_code == 503
    assert not db_path.exists()


def test_tron_address_and_confirmed_usdt_transfer_validation(tmp_path, monkeypatch):
    import json as json_module
    from fastapi import HTTPException
    import pytest

    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    recipient = tron_address(88)
    txid = 'c' * 64
    assert module.valid_tron_address(recipient)
    assert not module.valid_tron_address('T' + '1' * 33)

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            return json_module.dumps({'data':[{
                'transaction_id': txid,
                'event_name': 'Transfer',
                'contract_address': module.USDT_CONTRACT,
                'result': {'to': recipient, 'value': '10000000'},
            }]}).encode()

    monkeypatch.setattr(module.urllib.request, 'urlopen', lambda *args, **kwargs: FakeResponse())
    module.verify_tron_payout(txid, recipient, '10')
    with pytest.raises(HTTPException) as error:
        module.verify_tron_payout(txid, recipient, '11')
    assert error.value.status_code == 422


def test_member_scope_and_request_creation(tmp_path, monkeypatch):
    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    client = TestClient(module.app, base_url='http://127.0.0.1')
    member_headers = {'X-Dev-User': '1001'}
    other_headers = {'X-Dev-User': '1002'}

    assert client.get('/api/v1/wallets', headers=member_headers).status_code == 403
    groups = client.get('/api/v1/member/groups', headers=member_headers)
    assert groups.status_code == 200 and len(groups.json()) == 1
    assert client.get('/api/v1/member/group-data?group_id=-100123', headers=member_headers).status_code == 200
    module.telegram_group_member = lambda chat_id, user_id: chat_id == -100123 and user_id == 1001
    assert client.get('/api/v1/member/group-data?group_id=-100123', headers=other_headers).status_code == 403
    assert client.get('/api/v1/member/groups', headers=other_headers).json() == []
    assert client.get('/api/v1/member/group-data?group_id=-100123&wallet_id=999', headers=member_headers).status_code == 404
    assert client.get('/api/v1/member/group-expense-requests?group_id=-100123', headers=member_headers).json()['total'] == 0
    assert client.get('/api/v1/member/group-expense-requests?group_id=-100123', headers=other_headers).status_code == 403
    class FakeBalanceResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return json.dumps({'result':{'result':True},'constant_result':['989680']}).encode()
    monkeypatch.setattr(module.urllib.request,'urlopen',lambda *args,**kwargs:FakeBalanceResponse())
    refreshed = client.post('/api/v1/member/wallets/1/refresh', headers=member_headers)
    assert refreshed.status_code == 200 and refreshed.json()['balance'] == '10'
    assert client.post('/api/v1/member/wallets/1/refresh', headers=other_headers).status_code == 403
    with sqlite3.connect(db_path) as con:
        con.execute("UPDATE wallets SET blockchain_balance='0.1' WHERE id=1")
        con.execute(
            "INSERT INTO wallets(name,address,added_at,group_id,blockchain_balance) VALUES(?,?,?,?,?)",
            ('Second wallet', tron_address(202), 1, -100123, '0.2'),
        )

    payout = client.post('/api/v1/requests/payouts', headers=member_headers, json={
        'group_id': -100123, 'wallet_address': tron_address(101), 'amount': '2.5', 'purpose': 'Member request'
    })
    assert payout.status_code == 201 and payout.json()['requester_id'] == 1001
    assert client.get('/api/v1/requests/payouts/count', headers={'X-Dev-User':'999'}).json()['total'] == 1
    assert client.get('/api/v1/requests/expenses/count', headers={'X-Dev-User':'999'}).json()['total'] == 0
    module.telegram_send_message = lambda chat_id, message: 123
    module.telegram_send_photo = lambda chat_id, caption, image_bytes, filename, content_type: (124, 'telegram-file-id')
    admin_headers = {'X-Dev-User':'999'}
    payout_id = payout.json()['id']
    assert client.post(f'/api/v1/requests/payouts/{payout_id}/status', headers=admin_headers, json={'status':'awaiting_confirmation'}).status_code == 200
    proof_png = b'\x89PNG\r\n\x1a\n' + b'manual-proof'
    other_admin_headers = {'X-Dev-User':'998'}
    assert client.post(f'/api/v1/requests/payouts/{payout_id}/proof', headers=other_admin_headers,
                       files={'screenshot':('proof.png',io.BytesIO(proof_png),'image/png')}).status_code == 409
    assert client.post(f'/api/v1/requests/payouts/{payout_id}/status', headers=other_admin_headers,
                       json={'status':'paid','tx_hash':'a'*64}).status_code == 409
    manual_paid = client.post(f'/api/v1/requests/payouts/{payout_id}/proof', headers=admin_headers,
                              files={'screenshot':('proof.png',io.BytesIO(proof_png),'image/png')})
    assert manual_paid.status_code == 200 and manual_paid.json()['status'] == 'paid'
    assert manual_paid.json()['group_notification_sent'] is True
    assert manual_paid.json()['tx_hash'] is None
    assert manual_paid.json()['screenshot_file_id'].startswith('local:')
    assert manual_paid.json()['screenshot_file_id'].split(':',1)[1].startswith(f'{payout_id}-')
    assert module.payout_has_proof({'id':payout_id,'screenshot_file_id':manual_paid.json()['screenshot_file_id']}) is True
    assert module.payout_has_proof({'id':payout_id,'screenshot_file_id':'local:missing.png'}) is False
    assert client.get(f'/api/v1/requests/payouts/{payout_id}/proof', headers=member_headers).content == proof_png
    assert client.get(f'/api/v1/requests/payouts/{payout_id}/proof', headers=other_headers).status_code == 403
    assert client.get('/api/v1/requests/payouts', headers=admin_headers).json()[0]['has_screenshot'] is True

    # A failed DB commit must not leave a private proof file without a DB reference.
    second_payout = client.post('/api/v1/requests/payouts', headers=member_headers, json={
        'group_id': -100123, 'wallet_address': tron_address(102), 'amount': '3.5', 'purpose': 'Cleanup regression'
    })
    second_id = second_payout.json()['id']
    assert client.post(f'/api/v1/requests/payouts/{second_id}/status', headers=admin_headers,
                       json={'status':'awaiting_confirmation'}).status_code == 200
    original_write_connect = module.write_connect
    @contextmanager
    def fail_write_connect():
        raise RuntimeError('simulated database failure')
        yield
    module.write_connect = fail_write_connect
    try:
        try:
            client.post(f'/api/v1/requests/payouts/{second_id}/proof', headers=admin_headers,
                        files={'screenshot':('orphan.png',io.BytesIO(proof_png),'image/png')})
        except RuntimeError:
            pass
        else:
            assert False, 'Expected simulated database failure'
    finally:
        module.write_connect = original_write_connect
    assert not list(module.PAYOUT_PROOFS_DIR.glob(f'{second_id}-*.png'))
    assert not (module.PAYOUT_PROOFS_DIR / f'{second_id}.png').exists()

    expense = client.post('/api/v1/requests/expenses', headers=member_headers, data={
        'group_id': '-100123', 'amount': '1.25', 'note': 'Member expense'
    })
    assert expense.status_code == 201 and expense.json()['requester_id'] == 1001
    group_requests = client.get('/api/v1/member/group-expense-requests?group_id=-100123&limit=1&offset=0', headers=member_headers)
    assert group_requests.status_code == 200 and group_requests.json()['total'] == 1
    assert group_requests.json()['items'][0]['note'] == 'Member expense'
    group_data = client.get('/api/v1/member/group-data?group_id=-100123&transactions_limit=1&expenses_limit=1', headers=member_headers)
    assert group_data.status_code == 200 and group_data.json()['transaction_total'] == 1
    assert group_data.json()['wallet_balance_total'] == '0.3'
    assert group_data.json()['expense_total'] == 0

    own = client.get('/api/v1/member/requests', headers=member_headers).json()
    other = client.get('/api/v1/member/requests', headers=other_headers).json()
    assert len(own['payouts']) == 2 and len(own['expenses']) == 1
    assert 'confirmation_admin_id' not in own['payouts'][0]
    assert 'screenshot_file_id' not in own['payouts'][0]
    assert 'admin_message_ids' not in own['expenses'][0]
    assert 'screenshot_file_id' not in own['expenses'][0]
    assert other['payouts'] == [] and other['expenses'] == []


def test_online_database_copy_keeps_original_untouched(tmp_path):
    import subprocess

    source = tmp_path / 'source.sqlite3'
    destination = tmp_path / 'copy' / 'majestic_usdt.sqlite3'
    make_database(source)
    result = subprocess.run(
        [sys.executable, str(ROOT / 'deploy' / 'copy_database.py'), str(source), str(destination)],
        check=True, capture_output=True, text=True,
    )
    assert 'integrity_check: ok' in result.stdout
    with sqlite3.connect(source) as original, sqlite3.connect(destination) as copied:
        assert original.execute('SELECT COUNT(*) FROM wallets').fetchone()[0] == 1
        assert copied.execute('SELECT COUNT(*) FROM wallets').fetchone()[0] == 1
        assert copied.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_expense_reports_export_and_safe_delete(tmp_path, monkeypatch):
    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    client = TestClient(module.app, base_url='http://127.0.0.1')
    admin_headers = {'X-Dev-User': '999'}

    created = client.post('/api/v1/admin/expenses', headers=admin_headers, json={
        'wallet_id': 1, 'amount': '3.75', 'note': '=1+1'
    })
    assert created.status_code == 201
    expense_id = created.json()['id']

    report = client.get('/api/v1/expenses/report?period=all', headers=admin_headers)
    assert report.status_code == 200
    assert report.json()['count'] == 1
    assert report.json()['total'] == '3.75'
    assert report.json()['by_wallet'][0]['name'] == 'Existing wallet'
    filtered = client.get('/api/v1/expenses?group_id=-100123&wallet_id=1&period=all', headers=admin_headers)
    assert filtered.status_code == 200 and len(filtered.json()) == 1
    assert client.get('/api/v1/expenses/count?group_id=-100123&wallet_id=1&period=all', headers=admin_headers).json()['total'] == 1
    assert client.get('/api/v1/expenses/count?wallet_id=999&period=all', headers=admin_headers).json()['total'] == 0
    assert client.get('/api/v1/expenses/count?period=all', headers={'X-Dev-User':'1000'}).status_code == 403
    assert client.get('/api/v1/expenses?wallet_id=999&period=all', headers=admin_headers).json() == []

    export = client.get('/api/v1/expenses/export?period=all', headers=admin_headers)
    assert export.status_code == 200
    assert export.headers['content-type'].startswith('text/csv')
    assert "'=1+1" in export.text

    member = client.get('/api/v1/expenses/report?period=all', headers={'X-Dev-User':'1000'})
    assert member.status_code == 403

    deleted = client.delete(f'/api/v1/expenses/{expense_id}', headers=admin_headers)
    assert deleted.status_code == 200
    assert client.delete(f'/api/v1/expenses/{expense_id}', headers=admin_headers).status_code == 404


def test_manual_balance_refresh_uses_trongrid_and_updates_only_successful_wallets(tmp_path, monkeypatch):
    import json as json_module

    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return json_module.dumps({'result': {'result': True}, 'constant_result': ['989680']}).encode()

    monkeypatch.setattr(module.urllib.request, 'urlopen', lambda *args, **kwargs: FakeResponse())
    client = TestClient(module.app, base_url='http://127.0.0.1')
    response = client.post('/api/v1/admin/wallets/refresh-balances', headers={'X-Dev-User':'999'})
    assert response.status_code == 200
    assert response.json()['updated'] == 1
    assert response.json()['items'][0]['balance'] == '10'
    assert client.get('/api/v1/wallets', headers={'X-Dev-User':'999'}).json()[0]['blockchain_balance'] == '10'
    assert list((tmp_path / 'backups').glob('*.sqlite3'))

def test_read_only_database_preflight(tmp_path):
    import json
    import subprocess

    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    before = db_path.stat().st_size
    result = subprocess.run(
        [sys.executable, str(ROOT / 'deploy' / 'preflight.py'), '--db', str(db_path)],
        check=True, capture_output=True, text=True,
    )
    report = json.loads(result.stdout)
    assert report['status'] == 'pass'
    assert report['read_only'] is True
    assert report['integrity_check'] == 'ok'
    assert report['row_counts']['wallets'] == 1
    assert db_path.stat().st_size == before

    incomplete = tmp_path / 'incomplete.sqlite3'
    with sqlite3.connect(incomplete) as con:
        con.execute('CREATE TABLE wallets (id INTEGER PRIMARY KEY)')
    failed = subprocess.run(
        [sys.executable, str(ROOT / 'deploy' / 'preflight.py'), '--db', str(incomplete)],
        capture_output=True, text=True,
    )
    failed_report = json.loads(failed.stdout)
    assert failed.returncode == 2
    assert failed_report['status'] == 'fail'
    assert 'bot_groups' in failed_report['missing_tables']
    assert failed_report['missing_columns']['wallets']

def test_backup_first_sqlite_migration_without_starting_bot(tmp_path):
    import json
    import subprocess

    db_path = tmp_path / 'majestic_usdt.sqlite3'
    make_database(db_path)
    # Simulate a pre-existing table missing columns added by newer bot versions.
    with sqlite3.connect(db_path) as legacy:
        legacy.execute(
            "INSERT INTO expense_requests(group_id,requester_id,requester_name,amount,note,status,created_at) "
            "VALUES(-100123,1001,'Legacy member','1.5','Keep this request','pending',123)"
        )
        for column in ('admin_message_ids', 'screenshot_file_id', 'wallet_id'):
            legacy.execute(f'ALTER TABLE expense_requests DROP COLUMN {column}')
        legacy.execute(
            "CREATE TABLE transactions_legacy (id INTEGER PRIMARY KEY AUTOINCREMENT,wallet_id INTEGER NOT NULL,"
            "txid TEXT NOT NULL,from_address TEXT NOT NULL,to_address TEXT NOT NULL,amount TEXT NOT NULL,"
            "block_timestamp INTEGER NOT NULL,notified INTEGER NOT NULL DEFAULT 0)"
        )
        legacy.execute(
            "INSERT INTO transactions_legacy(id,wallet_id,txid,from_address,to_address,amount,block_timestamp,notified) "
            "SELECT id,wallet_id,txid,from_address,to_address,amount,block_timestamp,notified FROM transactions"
        )
        legacy.execute('DROP TABLE transactions')
        legacy.execute('ALTER TABLE transactions_legacy RENAME TO transactions')
    result = subprocess.run(
        [sys.executable, str(ROOT / 'deploy' / 'migrate_database.py'), '--db', str(db_path)],
        check=True, capture_output=True, text=True,
    )
    report = json.loads(result.stdout)
    assert report['status'] == 'pass'
    assert report['migration_applied'] is True
    backup = Path(report['migration_backup'])
    assert backup.is_file()
    with sqlite3.connect(db_path) as migrated, sqlite3.connect(backup) as saved:
        expense_columns = {row[1] for row in migrated.execute('PRAGMA table_info(expense_requests)')}
        assert {'admin_message_ids','screenshot_file_id','wallet_id'} <= expense_columns
        legacy_request = migrated.execute('SELECT requester_id,amount,note FROM expense_requests').fetchone()
        assert tuple(legacy_request) == (1001,'1.5','Keep this request')
        assert migrated.execute('SELECT COUNT(*) FROM wallets').fetchone()[0] == 1
        assert saved.execute('SELECT COUNT(*) FROM wallets').fetchone()[0] == 1
        assert migrated.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 1
        assert migrated.execute('SELECT event_key FROM transactions').fetchone()[0] == 'legacy:1'
        assert saved.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'

def test_read_only_database_uri_supports_paths_with_spaces(tmp_path, monkeypatch):
    folder = tmp_path / 'database folder with spaces'
    folder.mkdir()
    db_path = folder / 'majestic usdt.sqlite3'
    make_database(db_path)
    module = load_app(monkeypatch, db_path)
    client = TestClient(module.app, base_url='http://127.0.0.1')
    assert client.get('/health').json()['integrity_check'] == 'ok'
    created = client.post('/api/v1/admin/expenses', headers={'X-Dev-User':'999'}, json={
        'wallet_id': 1, 'amount': '1.25', 'note': 'Space path backup check'
    })
    assert created.status_code == 201
    assert list((folder / 'backups').glob('majestic usdt_*.sqlite3'))

def test_migration_refuses_empty_sqlite_database(tmp_path):
    import subprocess

    empty = tmp_path / 'empty.sqlite3'
    empty.touch()
    result = subprocess.run(
        [sys.executable, str(ROOT / 'deploy' / 'migrate_database.py'), '--db', str(empty)],
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert 'missing core tables' in result.stdout
    assert empty.stat().st_size == 0
    assert not list(tmp_path.glob('empty.before-migration-*.sqlite3'))

