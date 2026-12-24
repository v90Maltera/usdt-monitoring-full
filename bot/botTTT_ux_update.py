import asyncio
import csv
import io
import json
import logging
import os
import re
import sqlite3
import time
from html import escape as esc
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.types import (Message, CallbackQuery, ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup,
                           KeyboardButton, ReplyKeyboardRemove, BufferedInputFile, WebAppInfo)
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TRONGRID_API_KEY = os.getenv("TRONGRID_API_KEY", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "majestic_usdt.sqlite3")
POLL_SECONDS = max(15, int(os.getenv("POLL_SECONDS", "30")))
TRONGRID_BASE = "https://api.trongrid.io"
USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
USDT_DECIMALS = 6
ADDRESS_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("majestic-usdt")



class PostgresFSMStorage(BaseStorage):
    """Persist aiogram FSM state in Supabase so serverless cold starts are safe."""

    @staticmethod
    def _key(key: StorageKey) -> str:
        fields = (
            getattr(key, "bot_id", 0), getattr(key, "chat_id", 0),
            getattr(key, "user_id", 0), getattr(key, "thread_id", 0) or 0,
            getattr(key, "business_connection_id", "") or "",
            getattr(key, "destiny", "default") or "default",
        )
        return ":".join(str(value) for value in fields)

    async def set_state(self, key: StorageKey, state=None) -> None:
        value = state.state if hasattr(state, "state") else state
        with db() as c:
            c.execute(
                """INSERT INTO bot_fsm_state(storage_key,state,data,updated_at)
                   VALUES(?,?, '{}', ?) ON CONFLICT(storage_key)
                   DO UPDATE SET state=excluded.state,updated_at=excluded.updated_at""",
                (self._key(key), value, int(time.time())),
            )

    async def get_state(self, key: StorageKey):
        with db() as c:
            row = c.execute("SELECT state FROM bot_fsm_state WHERE storage_key=?", (self._key(key),)).fetchone()
        return row["state"] if row else None

    async def set_data(self, key: StorageKey, data: dict) -> None:
        encoded = json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"))
        with db() as c:
            c.execute(
                """INSERT INTO bot_fsm_state(storage_key,state,data,updated_at)
                   VALUES(?,NULL,?,?) ON CONFLICT(storage_key)
                   DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at""",
                (self._key(key), encoded, int(time.time())),
            )

    async def get_data(self, key: StorageKey) -> dict:
        with db() as c:
            row = c.execute("SELECT data FROM bot_fsm_state WHERE storage_key=?", (self._key(key),)).fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row["data"] or "{}")
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}

    async def close(self) -> None:
        return None


class ClientPayoutFlow(StatesGroup):
    wallet_address = State()
    amount = State()


class ClientExpenseFlow(StatesGroup):
    amount_note = State()
    photo = State()


class AdminFlow(StatesGroup):
    add_wallet_name = State()
    add_wallet_address = State()
    delete_wallet_identifier = State()
    expense_wallet = State()
    expense_amount = State()
    expense_note = State()

def db():
    # Vercel/serverless mode uses shared Supabase Postgres; local development
    # retains the original SQLite implementation without changing its behavior.
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        from app.db_compat import connect_postgres
        return connect_postgres(database_url)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS wallets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT NOT NULL UNIQUE,
            added_at INTEGER NOT NULL,
            group_id INTEGER,
            blockchain_balance TEXT NOT NULL DEFAULT '0',
            balance_updated_at INTEGER
        )""")
        # Миграции для существующей базы.
        wallet_columns = {row[1] for row in c.execute("PRAGMA table_info(wallets)").fetchall()}
        if "group_id" not in wallet_columns:
            c.execute("ALTER TABLE wallets ADD COLUMN group_id INTEGER")
        if "blockchain_balance" not in wallet_columns:
            c.execute("ALTER TABLE wallets ADD COLUMN blockchain_balance TEXT NOT NULL DEFAULT '0'")
        if "balance_updated_at" not in wallet_columns:
            c.execute("ALTER TABLE wallets ADD COLUMN balance_updated_at INTEGER")
        c.execute("""CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wallet_id INTEGER,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USDT',
            category TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            created_by INTEGER,
            created_by_name TEXT,
            FOREIGN KEY(wallet_id) REFERENCES wallets(id)
        )""")
        expense_columns = {row[1] for row in c.execute("PRAGMA table_info(expenses)").fetchall()}
        if "wallet_id" not in expense_columns:
            c.execute("ALTER TABLE expenses ADD COLUMN wallet_id INTEGER")
        if "group_id" not in expense_columns:
            c.execute("ALTER TABLE expenses ADD COLUMN group_id INTEGER")
        # Старые расходы привязываем к группе через кошелёк, если он был указан.
        c.execute("UPDATE expenses SET group_id=(SELECT group_id FROM wallets WHERE wallets.id=expenses.wallet_id) "
                  "WHERE group_id IS NULL AND wallet_id IS NOT NULL")
        c.execute("""CREATE TABLE IF NOT EXISTS expense_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            requester_id INTEGER NOT NULL,
            requester_name TEXT NOT NULL,
            amount TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            wallet_id INTEGER,
            screenshot_file_id TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            decided_at INTEGER,
            decided_by INTEGER,
            expense_id INTEGER,
            admin_message_ids TEXT NOT NULL DEFAULT ''
        )""")
        request_columns = {row[1] for row in c.execute("PRAGMA table_info(expense_requests)").fetchall()}
        request_migrations = {
            "group_id": "INTEGER",
            "requester_id": "INTEGER",
            "requester_name": "TEXT NOT NULL DEFAULT ''",
            "amount": "TEXT NOT NULL DEFAULT '0'",
            "note": "TEXT NOT NULL DEFAULT ''",
            "wallet_id": "INTEGER",
            "screenshot_file_id": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "created_at": "INTEGER NOT NULL DEFAULT 0",
            "decided_at": "INTEGER",
            "decided_by": "INTEGER",
            "expense_id": "INTEGER",
            "admin_message_ids": "TEXT NOT NULL DEFAULT ''",
        }
        for column, definition in request_migrations.items():
            if column not in request_columns:
                c.execute(f"ALTER TABLE expense_requests ADD COLUMN {column} {definition}")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expense_requests_group_user ON expense_requests(group_id, requester_id, id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_group_created ON expenses(group_id, created_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS payout_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_chat_id INTEGER NOT NULL,
            source_chat_title TEXT NOT NULL,
            requester_id INTEGER,
            requester_name TEXT NOT NULL,
            requester_username TEXT,
            wallet_address TEXT NOT NULL,
            amount TEXT NOT NULL,
            purpose TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            paid_at INTEGER,
            screenshot_file_id TEXT,
            tx_hash TEXT,
            admin_message_id INTEGER,
            admin_id INTEGER,
            confirmation_admin_id INTEGER,
            confirmation_started_at INTEGER
        )""")
        # Миграции для уже существующей таблицы заявок.
        payout_columns = {row[1] for row in c.execute("PRAGMA table_info(payout_requests)").fetchall()}
        # Добавляем все поля, которые использует актуальный код, в том числе
        # поля для заявок, созданных в старой версии бота. Не удаляем старые данные.
        payout_migrations = {
            "source_chat_id": "INTEGER",
            "source_chat_title": "TEXT NOT NULL DEFAULT ''",
            "requester_id": "INTEGER",
            "requester_name": "TEXT NOT NULL DEFAULT ''",
            "requester_username": "TEXT",
            "wallet_address": "TEXT NOT NULL DEFAULT ''",
            "amount": "TEXT NOT NULL DEFAULT '0'",
            "purpose": "TEXT NOT NULL DEFAULT ''",
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "created_at": "INTEGER NOT NULL DEFAULT 0",
            "paid_at": "INTEGER",
            "screenshot_file_id": "TEXT",
            "tx_hash": "TEXT",
            "admin_message_id": "INTEGER",
            "admin_id": "INTEGER",
            "confirmation_admin_id": "INTEGER",
            "confirmation_started_at": "INTEGER",
        }
        for column, definition in payout_migrations.items():
            if column not in payout_columns:
                c.execute(f"ALTER TABLE payout_requests ADD COLUMN {column} {definition}")
        c.execute("""CREATE TABLE IF NOT EXISTS payout_admin_sessions (
            admin_id INTEGER PRIMARY KEY,
            request_id INTEGER NOT NULL,
            started_at INTEGER NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wallet_id INTEGER NOT NULL,
            txid TEXT NOT NULL,
            event_key TEXT NOT NULL UNIQUE,
            from_address TEXT NOT NULL,
            to_address TEXT NOT NULL,
            amount TEXT NOT NULL,
            block_timestamp INTEGER NOT NULL,
            notified INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(wallet_id) REFERENCES wallets(id)
        )""")
        transaction_columns = {row[1] for row in c.execute("PRAGMA table_info(transactions)").fetchall()}
        transaction_migrations = {
            "wallet_id": "INTEGER",
            "txid": "TEXT NOT NULL DEFAULT ''",
            "event_key": "TEXT",
            "from_address": "TEXT NOT NULL DEFAULT ''",
            "to_address": "TEXT NOT NULL DEFAULT ''",
            "amount": "TEXT NOT NULL DEFAULT '0'",
            "block_timestamp": "INTEGER NOT NULL DEFAULT 0",
            "notified": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, definition in transaction_migrations.items():
            if column not in transaction_columns:
                c.execute(f"ALTER TABLE transactions ADD COLUMN {column} {definition}")
        seen_event_keys = set()
        for tx in c.execute("SELECT id,event_key FROM transactions ORDER BY id").fetchall():
            event_key = str(tx["event_key"] or "")
            if not event_key or event_key in seen_event_keys:
                event_key = f"legacy:{int(tx['id'])}"
                while event_key in seen_event_keys:
                    event_key += ":duplicate"
                c.execute("UPDATE transactions SET event_key=? WHERE id=?", (event_key, int(tx["id"])))
            seen_event_keys.add(event_key)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_event_key ON transactions(event_key)")
        c.execute("""CREATE TABLE IF NOT EXISTS bot_groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            chat_type TEXT NOT NULL DEFAULT 'supergroup',
            bot_status TEXT NOT NULL DEFAULT 'member',
            added_by INTEGER,
            updated_at INTEGER NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS wallet_monitor_state (
            wallet_id INTEGER PRIMARY KEY,
            last_txid TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(wallet_id) REFERENCES wallets(id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS bot_fsm_state (
            storage_key TEXT PRIMARY KEY,
            state TEXT,
            data TEXT NOT NULL DEFAULT '{}',
            updated_at INTEGER NOT NULL
        )""")

def get_setting(key, default=None):
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default

def set_setting(key, value):
    with db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

def is_admin(message: Message) -> bool:
    # In groups, Telegram admins can configure wallets and the destination chat.
    # In private chats, the bot creator's Telegram numeric ID can be set in ADMIN_IDS.
    ids = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
    if message.from_user and str(message.from_user.id) in ids:
        return True
    if message.chat.type in ("group", "supergroup") and message.from_user:
        # Filled asynchronously by commands that need this check.
        return False
    return False

async def is_authorized_admin(message: Message, bot: Bot) -> bool:
    ids = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
    if message.from_user and str(message.from_user.id) in ids:
        return True
    if message.chat.type in ("group", "supergroup") and message.from_user:
        try:
            member = await bot.get_chat_member(message.chat.id, message.from_user.id)
            return member.status in ("administrator", "creator")
        except Exception:
            return False
    return False

def money(value: Decimal) -> str:
    return f"{value:,.6f}".rstrip("0").rstrip(".").replace(",", " ")


def admin_home_keyboard() -> InlineKeyboardMarkup:
    """Единая кнопка возврата в админ-панель для личных разделов."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")
    ]])


def panel_text(title: str, subtitle: str | None = None) -> str:
    """Единый заголовок для аккуратного оформления экранов бота."""
    result = [f"✨ <b>{esc(title.upper())}</b>", "━━━━━━━━━━━━━━━━━━"]
    if subtitle:
        result.extend([esc(subtitle), ""])
    return "\n".join(result)


async def safe_edit_or_answer(message: Message, text: str, reply_markup=None, *, edit: bool = False,
                              disable_web_page_preview: bool = False):
    """Редактирует текущую карточку, а если это невозможно — отправляет новую."""
    if edit:
        try:
            await message.edit_text(text, reply_markup=reply_markup,
                                    disable_web_page_preview=disable_web_page_preview)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
    await message.answer(text, reply_markup=reply_markup,
                         disable_web_page_preview=disable_web_page_preview)


async def temporary_notice(message: Message, text: str, seconds: int = 6):
    """Короткое уведомление, которое не засоряет чат."""
    try:
        notice = await message.answer(text)
        async def remove_later():
            await asyncio.sleep(seconds)
            try:
                await notice.delete()
            except Exception:
                pass
        asyncio.create_task(remove_later())
    except Exception:
        pass

def fmt_time(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "время неизвестно"

def explorer(txid):
    return f"https://tronscan.org/#/transaction/{txid}"

async def tron_get(session, path, params=None):
    headers = {}
    if TRONGRID_API_KEY:
        headers["TRON-PRO-API-KEY"] = TRONGRID_API_KEY
    async with session.get(TRONGRID_BASE + path, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
        resp.raise_for_status()
        return await resp.json()

def tron_base58_to_hex(address):
    """Decode a TRON Base58Check address to 21-byte hex (41... prefix)."""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    num = 0
    for char in address:
        num = num * 58 + alphabet.index(char)
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big")
    leading_zeros = len(address) - len(address.lstrip("1"))
    raw = b"\x00" * leading_zeros + raw
    if len(raw) != 25:
        raise ValueError("Некорректный TRON-адрес")
    payload, checksum = raw[:-4], raw[-4:]
    import hashlib
    expected = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if checksum != expected or len(payload) != 21 or payload[0] != 0x41:
        raise ValueError("Неверный формат или контрольная сумма TRON-адреса")
    return payload.hex()

def valid_tron_address(address):
    try:
        tron_base58_to_hex(str(address or '').strip())
        return True
    except Exception:
        return False

def tron_address_to_hex_any(address):
    raw = str(address or '').strip()
    if raw.lower().startswith('0x'):
        raw = raw[2:]
    if len(raw) == 42 and raw[:2].lower() == '41' and all(c in '0123456789abcdefABCDEF' for c in raw):
        return raw.lower()
    if len(raw) == 40 and all(c in '0123456789abcdefABCDEF' for c in raw):
        return ('41' + raw).lower()
    return tron_base58_to_hex(raw).lower()

async def verify_tron_payout(session, txid, recipient, amount):
    payload = await tron_get(session, f'/v1/transactions/{txid}/events', {'only_confirmed': 'true', 'limit': 200})
    target = tron_base58_to_hex(recipient).lower()
    contract = tron_base58_to_hex(USDT_CONTRACT).lower()
    expected = Decimal(str(amount))
    for event in payload.get('data') or []:
        if str(event.get('transaction_id') or '').lower() != txid.lower():
            continue
        if str(event.get('event_name') or '') != 'Transfer':
            continue
        try:
            if tron_address_to_hex_any(event.get('contract_address')) != contract:
                continue
            result = event.get('result') or {}
            if tron_address_to_hex_any(result.get('to')) != target:
                continue
            transferred = Decimal(str(result.get('value'))) / Decimal(10**6)
        except Exception:
            continue
        if transferred == expected:
            return True
    return False

async def get_usdt_balance(session, address):
    """Reads the actual USDT TRC20 balance by calling balanceOf on the official USDT contract."""
    owner_hex = tron_base58_to_hex(address)
    contract_hex = tron_base58_to_hex(USDT_CONTRACT)
    parameter = owner_hex[2:].lower().rjust(64, "0")
    headers = {"Content-Type": "application/json"}
    if TRONGRID_API_KEY:
        headers["TRON-PRO-API-KEY"] = TRONGRID_API_KEY
    payload = {
        "owner_address": owner_hex,
        "contract_address": contract_hex,
        "function_selector": "balanceOf(address)",
        "parameter": parameter,
        "visible": False,
    }
    async with session.post(
        TRONGRID_BASE + "/wallet/triggerconstantcontract",
        json=payload,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=20),
    ) as resp:
        body = await resp.text()
        if resp.status != 200:
            raise RuntimeError(f"TronGrid HTTP {resp.status}: {body[:400]}")
        try:
            result = __import__("json").loads(body)
        except Exception as exc:
            raise RuntimeError(f"TronGrid вернул некорректный JSON: {body[:200]}") from exc
    if result.get("result", {}).get("result") is False:
        raise RuntimeError(f"TRON balanceOf failed: {result.get('result')}")
    values = result.get("constant_result") or []
    if not values:
        raise RuntimeError(f"TronGrid не вернул constant_result: {str(result)[:300]}")
    try:
        raw_balance = int(values[0], 16)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Не удалось разобрать баланс USDT: {values[0]!r}") from exc
    return Decimal(raw_balance) / (Decimal(10) ** USDT_DECIMALS)

async def fetch_transfers(session, address):
    params = {
        "limit": 200,
        "only_confirmed": "true",
        "order_by": "block_timestamp,desc",
        "contract_address": USDT_CONTRACT,
    }
    return await tron_get(session, f"/v1/accounts/{address}/transactions/trc20", params=params)

def wallets():
    with db() as c:
        return c.execute("SELECT * FROM wallets ORDER BY id").fetchall()

def save_wallet_balance(wallet_id: int, balance: Decimal):
    """Сохраняет реальный USDT-баланс кошелька, полученный из TRON API."""
    with db() as c:
        c.execute(
            "UPDATE wallets SET blockchain_balance=?, balance_updated_at=? WHERE id=?",
            (str(balance), int(time.time()), wallet_id),
        )

def parse_expense(text):
    # Новый формат: /expense НАЗВАНИЕ_ИЛИ_ID СУММА куда-комментарий
    # Старый формат: /expense СУММА комментарий
    parts = text.strip().split(maxsplit=3)
    if len(parts) < 2:
        return None

    wallet_identifier = None
    amount_index = 1
    if len(parts) >= 3:
        candidate = parts[1].strip()
        with db() as c:
            exists = c.execute("SELECT 1 FROM wallets WHERE lower(name)=lower(?) LIMIT 1", (candidate,)).fetchone()
            if exists is None and candidate.isdigit():
                exists = c.execute("SELECT 1 FROM wallets WHERE id=? LIMIT 1", (int(candidate),)).fetchone()
        if exists:
            wallet_identifier = candidate
            amount_index = 2

    if len(parts) <= amount_index:
        return None
    try:
        amount = Decimal(parts[amount_index].replace(",", "."))
    except InvalidOperation:
        return None
    if amount <= 0:
        return None

    tail = parts[amount_index + 1].strip() if len(parts) > amount_index + 1 else ""
    if tail.upper().startswith("USDT "):
        tail = tail[5:].strip()
    elif tail.upper() == "USDT":
        tail = ""
    return wallet_identifier, amount, "прочее", tail

async def find_wallet(identifier):
    with db() as c:
        row = c.execute("SELECT * FROM wallets WHERE lower(name)=lower(?) LIMIT 1", (identifier,)).fetchone()
        if row is None and identifier.isdigit():
            row = c.execute("SELECT * FROM wallets WHERE id=? OR name=? LIMIT 1", (int(identifier), identifier)).fetchone()
    return row

def admin_reply_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="👛 Кошельки"), KeyboardButton(text="💰 Балансы")],
            [KeyboardButton(text="🧾 Переводы"), KeyboardButton(text="📊 Расходы")],
            [KeyboardButton(text="➕ Добавить кошелёк"), KeyboardButton(text="🗑 Удалить кошелёк")],
            [KeyboardButton(text="✍️ Добавить расход"), KeyboardButton(text="🗑 Удалить расход")],
            [KeyboardButton(text="📊 Расходы групп")],
            [KeyboardButton(text="🔄 Обновить балансы")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Панель администратора",
    )


def flow_cancel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="adminflow:cancel")],
        [InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminflow:home")],
    ])


async def admin_flow_callback(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if callback.message is None or callback.message.chat.type != "private":
        await callback.answer()
        return
    # В callback_query callback.message.from_user — это сам бот, поэтому
    # проверяем ID реального нажавшего пользователя из callback.from_user.
    admin_ids = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
    if not callback.from_user or str(callback.from_user.id) not in admin_ids:
        await callback.answer("Нет доступа", show_alert=True)
        return
    if callback.data in {"adminflow:cancel", "adminflow:home"}:
        go_home = callback.data == "adminflow:home"
        await state.clear()
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        if go_home:
            await render_admin_home(callback.message)
            await callback.answer()
        else:
            await callback.answer("Действие отменено")
            await callback.message.answer("❌ Действие отменено.", reply_markup=admin_reply_keyboard())


async def render_admin_home(message: Message, *, edit: bool = False):
    text = ("🛠 <b>АДМИНИСТРАТИВНАЯ ПАНЕЛЬ</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Выберите раздел в клавиатуре под строкой ввода.\n\n"
            "💡 Текущие разделы открываются отдельными карточками; кнопка возврата ведёт сюда.")
    await safe_edit_or_answer(message, text, admin_home_keyboard(), edit=edit)


async def admin_ui_callback(callback: CallbackQuery, bot: Bot):
    if (not callback.from_user or callback.from_user.id not in payout_admin_ids()
            or not callback.message or callback.message.chat.type != "private"):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    action = (callback.data or "").split(":", 1)[-1]
    if action == "home":
        await render_admin_home(callback.message, edit=True)
        await callback.answer()
        return
    if action == "balance":
        await callback.answer("⏳ Обновляю балансы…")
        await refresh_balance_card(callback.message, bot)
        return
    await callback.answer("Неизвестное действие.", show_alert=True)


def mini_app_keyboard():
    if not WEBAPP_URL.startswith('https://'):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚀 Открыть USDT MONITORING", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])

async def cmd_open_app(message: Message):
    if message.chat.type != "private":
        await message.answer("Открой личный чат с ботом и отправь /app.")
        return
    keyboard=mini_app_keyboard()
    if not keyboard:
        await message.answer("Mini App ещё не настроен. Администратору нужно указать публичный HTTPS WEBAPP_URL в .env.")
        return
    await message.answer("Открой веб-панель USDT MONITORING:", reply_markup=keyboard)

async def cmd_start(message: Message, bot: Bot):
    # Администраторы получают Telegram-панель; участники — кнопку запуска Mini App.
    if message.chat.type == "private":
        admin_ids = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
        if not message.from_user or str(message.from_user.id) not in admin_ids:
            keyboard=mini_app_keyboard()
            if keyboard:
                await message.answer("Добро пожаловать в USDT MONITORING. Открой приложение, чтобы увидеть свои рабочие группы и заявки.", reply_markup=keyboard)
            else:
                await message.answer("Mini App ещё не настроен. Попроси администратора указать WEBAPP_URL.", reply_markup=ReplyKeyboardRemove())
            return
    is_admin_user = await is_authorized_admin(message, bot)
    # Reply-клавиатура показывается только в личке: в группе Telegram отображает её всем участникам.
    markup = admin_reply_keyboard() if is_admin_user and message.chat.type == "private" else ReplyKeyboardRemove()
    extra = "\n\nАдмин-меню находится внизу клавиатуры." if is_admin_user and message.chat.type == "private" else ""
    welcome_text = (
        "<b>USDT MONITOR</b>\n"
        "<i>Мониторинг и учёт операций в сети TRC20</i>\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "💰 <b>Контроль баланса</b>\n"
        "Следите за балансами кошельков и поступлением средств.\n\n"
        "📊 <b>Прозрачный учёт</b>\n"
        "История переводов и ручные расходы ведутся отдельно.\n\n"
        "🔐 <b>Управление кошельками</b>\n"
        "Кошельки и их мониторинг доступны через меню бота.\n\n"
        "💸 <b>Запросы выплат</b>\n"
        "В группах можно отправлять запросы на выплату и прикладывать подтверждение операции.\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🤖 <b>Автоматический мониторинг</b>\n"
        "Бот отслеживает переводы USDT TRC20.\n"
        "Для пошаговых действий используйте кнопку «❌ Отмена», если передумали."
        + ("\n\n🛠 <b>Админ-меню находится внизу клавиатуры.</b>" if is_admin_user and message.chat.type == "private" else "")
    )
    await message.answer(welcome_text, reply_markup=markup)
    if is_admin_user and message.chat.type == "private":
        app_keyboard=mini_app_keyboard()
        if app_keyboard:
            await message.answer("Веб-панель доступна по кнопке:", reply_markup=app_keyboard)
        await render_admin_home(message)

async def admin_menu_handler(message: Message, bot: Bot, state: FSMContext):
    if message.chat.type != "private":
        return
    admin_ids = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
    menu_buttons = {
        "👛 Кошельки", "💰 Балансы", "🧾 Переводы", "📊 Расходы",
        "➕ Добавить кошелёк", "🗑 Удалить кошелёк",
        "✍️ Добавить расход", "🗑 Удалить расход", "📊 Расходы групп", "🔄 Обновить балансы",
    }
    if not message.from_user or str(message.from_user.id) not in admin_ids:
        if message.text in menu_buttons:
            await temporary_notice(message, "⛔ Нет доступа.")
            await message.answer("Используйте /start для доступного меню.", reply_markup=ReplyKeyboardRemove())
        return

    actions = {
        "👛 Кошельки": lambda: cmd_wallets(message),
        "💰 Балансы": lambda: cmd_balance(message, bot),
        "🧾 Переводы": lambda: cmd_transactions(message),
        "📊 Расходы": lambda: cmd_expenses(message, bot),
        "🔄 Обновить балансы": lambda: cmd_balance(message, bot),
        "🗑 Удалить расход": lambda: show_expenses_for_deletion(message),
        "📊 Расходы групп": lambda: show_admin_expense_groups(message, bot),
    }
    action = actions.get(message.text or "")
    if action:
        await action()
    elif message.text == "➕ Добавить кошелёк":
        await state.set_state(AdminFlow.add_wallet_name)
        await message.answer(panel_text("Добавление кошелька", "Шаг 1 из 2") + "\nВведите название кошелька:", reply_markup=flow_cancel_keyboard())
    elif message.text == "🗑 Удалить кошелёк":
        await state.set_state(AdminFlow.delete_wallet_identifier)
        await message.answer(panel_text("Удаление кошелька") + "\nВведите ID или название кошелька. Перед удалением будет показано подтверждение.", reply_markup=flow_cancel_keyboard())
    elif message.text == "✍️ Добавить расход":
        await state.set_state(AdminFlow.expense_wallet)
        await message.answer(panel_text("Добавление расхода", "Шаг 1 из 3") + "\nВведите ID или название кошелька.\nЕсли расход не привязан к кошельку, отправьте —", reply_markup=flow_cancel_keyboard())


async def admin_flow_handler(message: Message, bot: Bot, state: FSMContext):
    if message.chat.type != "private":
        await state.clear()
        return
    admin_ids = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
    if not message.from_user or str(message.from_user.id) not in admin_ids:
        await state.clear()
        await message.answer("⛔ Нет доступа.", reply_markup=ReplyKeyboardRemove())
        return
    text = (message.text or "").strip()
    current = await state.get_state()
    if text.lower() in {"отмена", "/cancel", "❌ отмена"}:
        await state.clear()
        await message.answer("Действие отменено.", reply_markup=admin_reply_keyboard())
        return

    if current == AdminFlow.add_wallet_name.state:
        if not text or text.startswith("/"):
            await message.answer("Введите нормальное название кошелька:", reply_markup=flow_cancel_keyboard())
            return
        await state.update_data(wallet_name=text)
        await state.set_state(AdminFlow.add_wallet_address)
        await message.answer("Шаг 2 из 2. Теперь введите адрес USDT TRC20 (начинается с T):", reply_markup=flow_cancel_keyboard())
        return

    if current == AdminFlow.add_wallet_address.state:
        if not valid_tron_address(text):
            await message.answer("❌ Адрес не похож на TRON-адрес. Проверьте его и отправьте ещё раз:", reply_markup=flow_cancel_keyboard())
            return
        data = await state.get_data()
        try:
            with db() as c:
                c.execute("INSERT INTO wallets(name,address,added_at) VALUES(?,?,?)", (data["wallet_name"], text, int(time.time())))
            await state.clear()
            await message.answer(f"✅ Кошелёк добавлен!\nНазвание: {esc(data['wallet_name'])}\nАдрес: <code>{esc(text)}</code>", reply_markup=admin_reply_keyboard())
        except sqlite3.IntegrityError:
            await message.answer("❌ Этот адрес уже добавлен. Введите другой адрес:", reply_markup=flow_cancel_keyboard())
        return

    if current == AdminFlow.delete_wallet_identifier.state:
        wallet = await find_wallet(text)
        if wallet is None:
            await message.answer("❌ Кошелёк не найден. Введите его ID или название ещё раз:", reply_markup=flow_cancel_keyboard())
            return
        await state.clear()
        await show_wallet_delete_confirmation(message, wallet)
        return

    if current == AdminFlow.expense_wallet.state:
        if text == "—":
            await state.update_data(wallet_identifier=None)
        else:
            wallet = await find_wallet(text)
            if wallet is None:
                await message.answer("❌ Кошелёк не найден. Введите ID/название ещё раз или отправьте —, чтобы пропустить привязку.", reply_markup=flow_cancel_keyboard())
                return
            await state.update_data(wallet_identifier=text)
        await state.set_state(AdminFlow.expense_amount)
        await message.answer("Шаг 2 из 3. Введите сумму расхода в USDT (например, 250 или 12.50):", reply_markup=flow_cancel_keyboard())
        return

    if current == AdminFlow.expense_amount.state:
        try:
            amount = Decimal(text.replace(",", "."))
            if not amount.is_finite() or amount <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            await message.answer("❌ Введите положительную сумму числом, например 250 или 12.50:", reply_markup=flow_cancel_keyboard())
            return
        await state.update_data(expense_amount=str(amount))
        await state.set_state(AdminFlow.expense_note)
        await message.answer("Шаг 3 из 3. Укажите назначение расхода:", reply_markup=flow_cancel_keyboard())
        return

    if current == AdminFlow.expense_note.state:
        data = await state.get_data()
        wallet = await find_wallet(data["wallet_identifier"]) if data.get("wallet_identifier") else None
        now = int(time.time())
        user = message.from_user
        note = text or "не указано"
        with db() as c:
            c.execute("INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)",
                      (wallet["id"] if wallet else None, data["expense_amount"], "USDT", "прочее", note, now, user.id if user else None, user.full_name if user else "unknown", wallet["group_id"] if wallet else None))
        wallet_label = wallet["name"] if wallet else "без привязки к кошельку"
        receipt = ("📤 <b>РУЧНОЙ РАСХОД</b>\n\n"
                   f"👛 Кошелёк: <b>{esc(str(wallet_label))}</b>\n"
                   f"💸 Сумма: <b>−{money(Decimal(data['expense_amount']))} USDT</b>\n"
                   f"📝 Назначение: {esc(note)}\n"
                   f"🕒 Время: {datetime.fromtimestamp(now).astimezone().strftime('%d.%m.%Y %H:%M:%S')}")
        if wallet and wallet["group_id"] is not None:
            try:
                await bot.send_message(int(wallet["group_id"]), receipt, disable_web_page_preview=True)
            except Exception:
                log.exception("Failed to notify group about manual expense")
        await state.clear()
        await message.answer("✅ Расход записан.\n\n" + receipt, reply_markup=admin_reply_keyboard())

async def cmd_expense(message: Message, bot: Bot):
    if not await is_authorized_admin(message, bot):
        await message.answer("Ручной учёт доступен только администраторам.")
        return
    parsed = parse_expense(message.text or "")
    if not parsed:
        await message.answer("Формат: /expense 7725 250 реклама Telegram")
        return
    wallet_identifier, amount, category, note = parsed
    wallet = await find_wallet(wallet_identifier) if wallet_identifier else None
    if wallet_identifier and wallet is None:
        await message.answer(f"❌ Кошелёк «{wallet_identifier}» не найден. Проверь /wallets.")
        return
    now = int(time.time())
    user = message.from_user
    with db() as c:
        c.execute(
            "INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (wallet["id"] if wallet else None, str(amount), "USDT", category, note, now,
             user.id if user else None, user.full_name if user else "unknown", wallet["group_id"] if wallet else None)
        )
    when = datetime.fromtimestamp(now).astimezone().strftime("%d.%m.%Y %H:%M:%S")
    wallet_label = wallet["name"] if wallet else "без привязки к кошельку"
    # Пользовательские данные экранируются, чтобы символы вроде < и & не ломали HTML.
    text = (
        "📤 <b>РУЧНОЙ РАСХОД</b>\n\n"
        f"👛 Кошелёк: <b>{esc(str(wallet_label))}</b>\n"
        f"💸 Сумма: <b>−{money(amount)} USDT</b>\n"
        f"📝 Назначение: {esc(note or 'не указано')}\n"
        f"🕒 Время: {when}"
    )
    if wallet and wallet["group_id"] is not None:
        try:
            await bot.send_message(int(wallet["group_id"]), text, disable_web_page_preview=True)
        except Exception as e:
            log.exception("Failed to notify manual expense to wallet group: %s", e)
            await message.answer("⚠️ Расход записан в базу, но сообщение в группу отправить не удалось.")
            return
    await message.answer("✅ Расход записан.\n\n" + text.replace("<b>", "").replace("</b>", ""))

EXPENSES_PER_PAGE = 10


def _dec(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def expense_period(period: str):
    """Возвращает (подпись, начало периода в unix-секундах) или None, если период некорректен.
    Периоды: "all" — всё время, число — количество последних дней (1 = 24 часа)."""
    if period == "all":
        return "всё время", 0
    if period.isdigit() and 1 <= int(period) <= 3650:
        days = int(period)
        return ("24 часа" if days == 1 else f"{days} дн."), int(time.time()) - days * 86400
    return None


async def can_view_expenses(bot: Bot, chat, user) -> bool:
    """Расходы — внутренние данные: доступ только у ADMIN_IDS и администраторов группы."""
    if user is None:
        return False
    if user.id in payout_admin_ids():
        return True
    if chat.type in ("group", "supergroup"):
        try:
            member = await bot.get_chat_member(chat.id, user.id)
            return member.status in ("administrator", "creator")
        except Exception:
            return False
    return False


def fetch_expenses(since_ts: int):
    with db() as c:
        return c.execute("""SELECT e.id,e.amount,e.currency,e.category,e.note,e.created_at,e.created_by_name,
                                   w.name AS wallet_name
                            FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id
                            WHERE e.created_at>=? ORDER BY e.created_at DESC, e.id DESC""", (since_ts,)).fetchall()


def expenses_keyboard(period: str, page: int, pages: int) -> InlineKeyboardMarkup:
    def mark(p: str, text: str) -> str:
        return f"• {text}" if p == period else text

    rows = [[
        InlineKeyboardButton(text=mark("1", "24 ч"), callback_data="exp:1:0"),
        InlineKeyboardButton(text=mark("7", "7 дн"), callback_data="exp:7:0"),
        InlineKeyboardButton(text=mark("30", "30 дн"), callback_data="exp:30:0"),
        InlineKeyboardButton(text=mark("all", "Всё"), callback_data="exp:all:0"),
    ]]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"exp:{period}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="exp:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"exp:{period}:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="📥 Скачать CSV", callback_data=f"expcsv:{period}")])
    rows.append([InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_expenses_view(period: str, page: int):
    """Текст и клавиатура страницы расходов за выбранный период."""
    info = expense_period(period)
    if info is None:
        period, info = "1", expense_period("1")
    label, since_ts = info
    rows = fetch_expenses(since_ts)
    if not rows:
        return (panel_text("Расходы", f"Период: {label}") +
                "\n🫧 <b>Пока нет расходов</b>\nЗа выбранный период записей не найдено.",
                expenses_keyboard(period, 0, 1))

    totals: dict[str, Decimal] = {}
    by_wallet: dict[tuple[str, str], Decimal] = {}
    for r in rows:
        cur = r["currency"] or "USDT"
        amount = _dec(r["amount"])
        totals[cur] = totals.get(cur, Decimal(0)) + amount
        key = (r["wallet_name"] or "без кошелька", cur)
        by_wallet[key] = by_wallet.get(key, Decimal(0)) + amount

    pages = max(1, (len(rows) + EXPENSES_PER_PAGE - 1) // EXPENSES_PER_PAGE)
    page = min(max(page, 0), pages - 1)
    first = page * EXPENSES_PER_PAGE
    chunk = rows[first:first + EXPENSES_PER_PAGE]

    lines = [panel_text("Расходы", f"Период: {label}"), "📌 <b>Сводка</b>"]
    for cur, total in totals.items():
        lines.append(f"💸 Итого: <b>−{money(total)} {esc(cur)}</b>")
    lines.append(f"🧾 Записей: {len(rows)}")
    if len(by_wallet) > 1:
        lines.append("\n👛 <b>По кошелькам:</b>")
        for (wallet_name, cur), total in sorted(by_wallet.items(), key=lambda kv: kv[1], reverse=True)[:10]:
            lines.append(f"• {esc(wallet_name)}: −{money(total)} {esc(cur)}")
    lines.append(f"\n<b>Записи {first + 1}–{first + len(chunk)} из {len(rows)}:</b>")
    for number, r in enumerate(chunk, first + 1):
        when = datetime.fromtimestamp(r["created_at"]).astimezone().strftime("%d.%m.%Y %H:%M")
        note = (r["note"] or r["category"] or "—")[:80]
        author = f" · {esc(r['created_by_name'])}" if r["created_by_name"] else ""
        lines.append(
            f"\n<b>{number}.</b> −{money(_dec(r['amount']))} {esc(r['currency'] or 'USDT')} · {esc(r['wallet_name'] or 'без кошелька')}\n"
            f"📝 {esc(note)}\n🕒 {when}{author}"
        )
    return "\n".join(lines), expenses_keyboard(period, page, pages)


def expenses_csv_bytes(rows) -> bytes:
    """CSV для Excel: разделитель «;», запятая в сумме, BOM для корректной кириллицы."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["ID", "Дата", "Кошелёк", "Сумма", "Валюта", "Назначение", "Категория", "Добавил"])
    for r in reversed(rows):  # от старых к новым
        writer.writerow([
            r["id"],
            datetime.fromtimestamp(r["created_at"]).astimezone().strftime("%d.%m.%Y %H:%M:%S"),
            r["wallet_name"] or "",
            str(_dec(r["amount"])).replace(".", ","),
            r["currency"] or "USDT",
            r["note"] or "",
            r["category"] or "",
            r["created_by_name"] or "",
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


async def cmd_expenses(message: Message, bot: Bot):
    """/expenses — расходы за 24 часа; /expenses 7 — за 7 дней; /expenses all — за всё время."""
    if not await can_view_expenses(bot, message.chat, message.from_user):
        await message.answer("Расходы доступны только администраторам.")
        return
    period = "1"
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[0].startswith("/"):
        arg = parts[1].strip().lower()
        if arg in ("all", "все", "всё"):
            period = "all"
        elif arg.isdigit() and expense_period(arg):
            period = arg
        else:
            await message.answer("Формат: /expenses — за 24 часа, /expenses 7 — за 7 дней, /expenses all — за всё время.")
            return
    text, keyboard = build_expenses_view(period, 0)
    await message.answer(text, reply_markup=keyboard)


async def expenses_callback(callback: CallbackQuery, bot: Bot):
    parts = (callback.data or "").split(":")
    if len(parts) >= 2 and parts[1] == "noop":
        await callback.answer()
        return
    if not callback.message or not await can_view_expenses(bot, callback.message.chat, callback.from_user):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    period = parts[1] if len(parts) > 1 else "1"
    page = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 0
    text, keyboard = build_expenses_view(period, page)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        pass  # например, «message is not modified» при повторном нажатии на ту же страницу
    await callback.answer()


async def expenses_csv_callback(callback: CallbackQuery, bot: Bot):
    if not callback.message or not await can_view_expenses(bot, callback.message.chat, callback.from_user):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    period = (callback.data or "").split(":", 1)[-1]
    info = expense_period(period)
    if info is None:
        await callback.answer("Некорректный период.", show_alert=True)
        return
    label, since_ts = info
    rows = fetch_expenses(since_ts)
    if not rows:
        await callback.answer("За выбранный период расходов нет.", show_alert=True)
        return
    filename = f"expenses_{period}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    await callback.message.answer_document(
        BufferedInputFile(expenses_csv_bytes(rows), filename=filename),
        caption=f"📥 Расходы · {label} · записей: {len(rows)}",
    )
    await callback.answer()


async def cmd_help(message: Message):
    if not message.from_user or message.from_user.id not in payout_admin_ids():
        await message.answer("Справка доступна только администраторам.")
        return
    await message.answer(
        "🛠 <b>КОМАНДЫ АДМИНИСТРАТОРА</b>\n\n"
        "/start — главное меню\n/help — эта справка\n"
        "/addwallet — добавить кошелёк\n/wallets — список кошельков\n"
        "/delwallet — удалить кошелёк\n/setgroup — привязать кошелёк к группе\n"
        "/pinwallet — закрепить кошелёк\n/balance — проверить баланс\n"
        "/transactions — история переводов\n/expense — вручную добавить расход\n"
        "/expenses — расходы за 24 часа\n/expenses 7 — за 7 дней\n/expenses all — за всё время\n"
        "/deleteexpense ID — удалить конкретный расход\n"
        "/request — управление заявками на выплаты\n/cancel — отменить текущий ввод\n\n"
        "Пользовательское меню: /menu в рабочей группе.",
        reply_markup=admin_home_keyboard())


async def show_expenses_for_deletion(message: Message, page: int = 0, edit: bool = False, requester_id: int | None = None):
    """Постраничный список отдельных расходов для точечного удаления администратором.

    При callback message.from_user — это бот, поэтому ID администратора передаётся
    отдельно из callback.from_user.id. Для первоначального вызова используется автор сообщения.
    """
    admin_id = requester_id if requester_id is not None else (message.from_user.id if message.from_user else None)
    if admin_id not in payout_admin_ids():
        await message.answer("⛔ Удалять расходы могут только администраторы.")
        return
    # В личном админ-меню показываем по 5 записей, чтобы список не превращался
    # в длинную простыню кнопок. Остальные записи доступны через пагинацию.
    per_page = 5
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM expenses").fetchone()[0]
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(page, pages - 1))
        rows = c.execute(
            """SELECT e.id, e.amount, e.currency, e.note, e.created_at,
                      w.name AS wallet_name
               FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id
               ORDER BY e.created_at DESC, e.id DESC LIMIT ? OFFSET ?""",
            (per_page, page * per_page),
        ).fetchall()
    if not rows:
        await message.answer(panel_text("Удаление расходов") + "\n🫧 В базе пока нет расходов для удаления.", reply_markup=admin_home_keyboard())
        return

    lines = [panel_text("Удаление расходов", f"Страница {page + 1}/{pages} · записей: {total}"),
             "Выберите запись. Перед удалением бот покажет подтверждение:"]
    buttons = []
    for row in rows:
        when = datetime.fromtimestamp(row["created_at"]).astimezone().strftime("%d.%m.%Y %H:%M")
        note = (row["note"] or "без описания").strip()
        lines.append(
            f"\n<b>#{row['id']}</b> · −{money(_dec(row['amount']))} {esc(row['currency'] or 'USDT')}"
            f"\n👛 {esc(row['wallet_name'] or 'без кошелька')} · {when}"
            f"\n📝 {esc(note[:90])}"
        )
        buttons.append([InlineKeyboardButton(
            text=f"Выбрать #{row['id']} · {money(_dec(row['amount']))} {row['currency'] or 'USDT'}",
            callback_data=f"expdel:select:{row['id']}:list:{page}",
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"expdel:page:{page - 1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"expdel:page:{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")])
    text = "\n".join(lines)
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
        except Exception:
            await message.answer(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)


async def cmd_delete_expense(message: Message):
    if not message.from_user or message.from_user.id not in payout_admin_ids():
        await message.answer("⛔ Команда доступна только администраторам.")
        return
    parts=(message.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit():
        await message.answer("Формат: /deleteexpense ID")
        return
    eid=int(parts[1])
    with db() as c:
        row=c.execute("SELECT id,amount,currency,note,created_at FROM expenses WHERE id=?",(eid,)).fetchone()
    if not row:
        await message.answer("Расход с таким ID не найден.")
        return
    kb=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Да, удалить",callback_data=f"expdel:yes:{eid}"),
        InlineKeyboardButton(text="Отмена",callback_data="expdel:no")],
        [InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")]])
    await message.answer(panel_text("Подтверждение удаления") + f"\nУдалить расход <b>#{eid}</b>?\n−{esc(str(row['amount']))} {esc(row['currency'] or 'USDT')}\n{esc(row['note'] or '—')}\n\nДействие необратимо.",reply_markup=kb)


async def expense_delete_callback(callback: CallbackQuery):
    if not callback.from_user or callback.from_user.id not in payout_admin_ids() or not callback.message:
        await callback.answer("Нет доступа.", show_alert=True)
        return

    parts = (callback.data or "").split(":")

    def restore_view(context_parts):
        """Returns (kind, args) for the screen that opened the delete action."""
        if len(context_parts) >= 2 and context_parts[0] == "list" and context_parts[1].isdigit():
            return "list", (int(context_parts[1]),)
        if (len(context_parts) >= 5 and context_parts[0] == "group"
                and context_parts[1].lstrip("-").isdigit() and context_parts[4].isdigit()):
            return "group", (int(context_parts[1]), context_parts[2], context_parts[3], int(context_parts[4]))
        return None, ()

    async def render_restored(context_parts):
        kind, args = restore_view(context_parts)
        if kind == "list":
            await show_expenses_for_deletion(callback.message, args[0], edit=True,
                                             requester_id=callback.from_user.id)
            return True
        if kind == "group":
            text, markup = build_admin_group_expenses_view(*args)
            await safe_edit_or_answer(callback.message, text, markup, edit=True)
            return True
        return False

    if len(parts) >= 2 and parts[1] == "no":
        restored = await render_restored(parts[2:])
        if not restored:
            await callback.message.edit_text("↩️ Удаление отменено.", reply_markup=admin_home_keyboard())
        await callback.answer("Отменено.")
        return

    if len(parts) == 3 and parts[1] == "page" and parts[2].isdigit():
        await show_expenses_for_deletion(callback.message, int(parts[2]), edit=True,
                                         requester_id=callback.from_user.id)
        await callback.answer()
        return

    if len(parts) >= 3 and parts[1] == "select" and parts[2].isdigit():
        eid = int(parts[2])
        context_parts = parts[3:]
        with db() as c:
            row = c.execute(
                """SELECT e.id,e.amount,e.currency,e.note,e.created_at,w.name AS wallet_name
                   FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id WHERE e.id=?""",
                (eid,),
            ).fetchone()
        if not row:
            await callback.answer("Этот расход уже отсутствует.", show_alert=True)
            return
        when = datetime.fromtimestamp(row["created_at"]).astimezone().strftime("%d.%m.%Y %H:%M:%S")
        context_suffix = ":" + ":".join(context_parts) if context_parts else ""
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"expdel:yes:{eid}{context_suffix}")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data=f"expdel:no{context_suffix}")],
        ])
        text = (panel_text("Подтверждение удаления") +
                f"\nРасход <b>#{eid}</b>\n"
                f"💸 Сумма: <b>−{money(_dec(row['amount']))} {esc(row['currency'] or 'USDT')}</b>\n"
                f"👛 Кошелёк: {esc(row['wallet_name'] or 'без кошелька')}\n"
                f"📝 Назначение: {esc(row['note'] or '—')}\n"
                f"🕒 Дата: {when}\n\nДействие необратимо. Подтвердите удаление:")
        await safe_edit_or_answer(callback.message, text, kb, edit=True)
        await callback.answer()
        return

    if len(parts) >= 3 and parts[1] == "yes" and parts[2].isdigit():
        eid = int(parts[2])
        context_parts = parts[3:]
        with db() as c:
            cur = c.execute("DELETE FROM expenses WHERE id=?", (eid,))
            deleted = cur.rowcount
        if context_parts:
            restored = await render_restored(context_parts)
            if restored:
                await callback.answer("Расход удалён." if deleted else "Запись уже отсутствует.")
                return
        await callback.message.edit_text(
            f"✅ Расход #{eid} удалён." if deleted else f"Расход #{eid} уже отсутствует.",
            reply_markup=admin_home_keyboard(),
        )
        await callback.answer("Удалено." if deleted else "Не найдено.")
        return

    await callback.answer("Некорректный запрос.", show_alert=True)


async def client_expense_input(message: Message, state: FSMContext, bot: Bot):
    """Заявка на расход: сумма+описание одним сообщением, затем скриншот."""
    if not message.from_user or message.chat.type not in ("group", "supergroup"):
        await state.clear()
        return
    value = (message.text or "").strip()
    current = await state.get_state()
    if value.lower() in {"/cancel", "отмена", "❌ отмена"}:
        await state.clear()
        await message.answer("❌ Создание заявки на расход отменено.")
        return
    if current == ClientExpenseFlow.amount_note.state:
        parts = value.split(maxsplit=1)
        if len(parts) < 2:
            await message.answer("Отправьте сумму и описание одним сообщением. Пример: <code>25 Покупка расходников</code>")
            return
        try:
            amount = Decimal(parts[0].replace(",", "."))
            if not amount.is_finite() or amount <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            await message.answer("❌ Сумма должна быть положительным числом. Пример: <code>25 Покупка расходников</code>")
            return
        await state.update_data(expense_amount=str(amount), expense_note=parts[1].strip(),
                                expense_group_id=message.chat.id,
                                expense_requester_id=message.from_user.id,
                                expense_requester_name=message.from_user.full_name,
                                expense_group_title=message.chat.title or str(message.chat.id))
        await state.set_state(ClientExpenseFlow.photo)
        await message.answer("📎 <b>Шаг 2 из 2.</b> Теперь отправьте скриншот, подтверждающий расход.")
        return


async def client_expense_photo(message: Message, state: FSMContext, bot: Bot):
    if not message.from_user or message.chat.type not in ("group", "supergroup"):
        await state.clear()
        return
    data = await state.get_data()
    if data.get("expense_group_id") != message.chat.id or data.get("expense_requester_id") != message.from_user.id:
        return
    if not message.photo:
        if (message.text or "").strip().lower() in {"/cancel", "отмена", "❌ отмена"}:
            await state.clear()
            await message.answer("❌ Создание заявки на расход отменено.")
        else:
            await message.answer("Нужен именно скриншот или фотография. Отправьте изображение либо /cancel для отмены.")
        return
    photo_id = message.photo[-1].file_id
    now = int(time.time())
    with db() as c:
        cur = c.execute(
            "INSERT INTO expense_requests(group_id,requester_id,requester_name,amount,note,screenshot_file_id,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (data["expense_group_id"], data["expense_requester_id"], data["expense_requester_name"],
             data["expense_amount"], data["expense_note"], photo_id, "pending", now),
        )
        request_id = cur.lastrowid
    caption = (
        f"🆕 <b>ЗАЯВКА НА РАСХОД #{request_id}</b>\n\n"
        f"👥 Группа: {esc(data.get('expense_group_title') or str(data['expense_group_id']))}\n"
        f"👤 Автор: {esc(data['expense_requester_name'])} · <code>{data['expense_requester_id']}</code>\n"
        f"💸 Сумма: <b>−{money(Decimal(data['expense_amount']))} USDT</b>\n"
        f"📝 Описание: {esc(data['expense_note'])}\n"
        f"🕒 {datetime.fromtimestamp(now).astimezone().strftime('%d.%m.%Y %H:%M:%S')}\n\n"
        "Выберите решение ниже. При подтверждении нужно будет указать кошелёк, к которому отнести расход."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"expreq:approve:{request_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"expreq:reject:{request_id}"),
    ]])
    delivered = []
    for admin_id in payout_admin_ids():
        try:
            sent = await bot.send_photo(admin_id, photo_id, caption=caption, reply_markup=kb)
            delivered.append(f"{admin_id}:{sent.message_id}")
        except Exception:
            log.warning("Cannot deliver expense request %s to admin %s", request_id, admin_id, exc_info=True)
    with db() as c:
        c.execute("UPDATE expense_requests SET admin_message_ids=? WHERE id=?", (",".join(delivered), request_id))
        if not delivered:
            c.execute("UPDATE expense_requests SET status='delivery_failed' WHERE id=?", (request_id,))
    await state.clear()
    if delivered:
        await message.answer(f"✅ Заявка #{request_id} отправлена администратору вместе со скриншотом. Ожидайте решения.")
    else:
        await message.answer("⚠️ Не удалось отправить заявку администраторам. Проверьте ADMIN_IDS и доступность личного чата с ботом.")


async def expense_request_callback(callback: CallbackQuery, bot: Bot):
    if not callback.from_user or callback.from_user.id not in payout_admin_ids() or callback.message is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not parts[2].isdigit():
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    action, rid = parts[1], int(parts[2])
    with db() as c:
        req = c.execute("SELECT * FROM expense_requests WHERE id=?", (rid,)).fetchone()
        if not req or req["status"] != "pending":
            await callback.answer("Заявка уже обработана или не найдена.", show_alert=True)
            return
        if action == "approve":
            wallets_rows = c.execute("SELECT id,name FROM wallets WHERE group_id=? ORDER BY id", (req["group_id"],)).fetchall()
            if not wallets_rows:
                await callback.answer("К группе не привязан ни один кошелёк.", show_alert=True)
                return
            if len(wallets_rows) > 1:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=f"👛 {w['name']}", callback_data=f"expreq:assign:{rid}:{w['id']}")]
                    for w in wallets_rows
                ] + [[InlineKeyboardButton(text="↩️ Назад", callback_data=f"expreq:back:{rid}")]])
                await callback.message.reply("К какому кошельку привязать подтверждённый расход?", reply_markup=kb)
                await callback.answer("Выберите кошелёк.")
                return
            wallet_id = int(wallets_rows[0]["id"])
        elif action == "assign":
            if len(parts) != 4 or not parts[3].isdigit():
                await callback.answer("Некорректный кошелёк.", show_alert=True)
                return
            wallet_id = int(parts[3])
            valid = c.execute("SELECT id FROM wallets WHERE id=? AND group_id=?", (wallet_id, req["group_id"])).fetchone()
            if not valid:
                await callback.answer("Этот кошелёк не привязан к группе.", show_alert=True)
                return
        elif action == "reject":
            now = int(time.time())
            c.execute("UPDATE expense_requests SET status='rejected',decided_at=?,decided_by=? WHERE id=? AND status='pending'",
                      (now, callback.from_user.id, rid))
            wallet_id = None
        elif action == "back":
            try:
                await callback.message.edit_text("Выбор кошелька отменён. Заявка остаётся ожидающей решения.", reply_markup=None)
            except Exception:
                pass
            await callback.answer("Отменено.")
            return
        else:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        if action in {"approve", "assign"}:
            now = int(time.time())
            c.execute("BEGIN IMMEDIATE")
            current = c.execute("SELECT * FROM expense_requests WHERE id=? AND status='pending'", (rid,)).fetchone()
            if not current:
                c.rollback()
                await callback.answer("Заявка уже обработана.", show_alert=True)
                return
            wallet = c.execute("SELECT id FROM wallets WHERE id=? AND group_id=?", (wallet_id, req["group_id"])).fetchone()
            if not wallet:
                c.rollback()
                await callback.answer("Кошелёк не найден.", show_alert=True)
                return
            cur = c.execute(
                "INSERT INTO expenses(wallet_id,amount,currency,category,note,created_at,created_by,created_by_name,group_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (wallet_id, req["amount"], "USDT", "расход группы", req["note"], now,
                 req["requester_id"], req["requester_name"], req["group_id"]),
            )
            expense_id = cur.lastrowid
            c.execute("UPDATE expense_requests SET status='approved',wallet_id=?,decided_at=?,decided_by=?,expense_id=? WHERE id=? AND status='pending'",
                      (wallet_id, now, callback.from_user.id, expense_id, rid))
        else:
            expense_id = None
    if action in {"approve", "assign", "reject"}:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        # Убираем кнопки и с исходного сообщения с фотографией у всех администраторов.
        if req["admin_message_ids"]:
            for pair in str(req["admin_message_ids"]).split(","):
                try:
                    admin_id_text, message_id_text = pair.split(":", 1)
                    await bot.edit_message_reply_markup(chat_id=int(admin_id_text), message_id=int(message_id_text), reply_markup=None)
                except Exception:
                    pass
        if action == "reject":
            await callback.message.answer(f"❌ Заявка #{rid} отклонена.")
        else:
            await callback.message.answer(f"✅ Заявка #{rid} подтверждена. Расход #{expense_id} привязан к кошельку.")
            try:
                await bot.send_message(req["group_id"],
                    f"📤 <b>ПОДТВЕРЖДЁННЫЙ РАСХОД</b>\n\n👤 {esc(req['requester_name'])}\n"
                    f"💸 −{money(Decimal(req['amount']))} USDT\n📝 {esc(req['note'] or '—')}\n🧾 Запись #{expense_id}")
            except Exception:
                log.warning("Failed to notify group for expense request %s", rid, exc_info=True)
        try:
            await bot.send_message(req["requester_id"],
                f"{'✅ Ваша заявка на расход подтверждена' if action != 'reject' else '❌ Ваша заявка на расход отклонена'} · #{rid}\n"
                f"Сумма: {money(Decimal(req['amount']))} USDT\nОписание: {esc(req['note'] or '—')}")
        except Exception:
            log.info("Could not DM requester %s about expense request %s", req["requester_id"], rid)
    await callback.answer("Решение сохранено.")


def group_wallets(group_id: int):
    with db() as c:
        return c.execute("SELECT id,name,address,blockchain_balance,balance_updated_at FROM wallets WHERE group_id=? ORDER BY id", (group_id,)).fetchall()


def group_wallet_picker(action: str, wallets_rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"👛 {w['name']}", callback_data=f"clientmenu:wallet_{action}:{w['id']}")]
        for w in wallets_rows
    ] + [[InlineKeyboardButton(text="↩️ В меню", callback_data="clientmenu:show_menu")]])


async def show_group_expenses(message: Message, page: int = 0, edit: bool = False):
    """Общий список подтверждённых расходов по всем кошелькам группы."""
    per_page = 8
    group_id = message.chat.id
    with db() as c:
        total = c.execute(
            "SELECT COUNT(*) FROM expenses e JOIN wallets w ON w.id=e.wallet_id WHERE w.group_id=?",
            (group_id,),
        ).fetchone()[0]
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(page, pages - 1))
        rows = c.execute(
            """SELECT e.id,e.amount,e.currency,e.note,e.created_at,e.created_by_name,w.name AS wallet_name
               FROM expenses e JOIN wallets w ON w.id=e.wallet_id
               WHERE w.group_id=? ORDER BY e.created_at DESC,e.id DESC LIMIT ? OFFSET ?""",
            (group_id, per_page, page * per_page),
        ).fetchall()
    lines = [f"📊 <b>РАСХОДЫ ГРУППЫ</b> · страница {page+1}/{pages}", f"Подтверждённых расходов: {total}"]
    for r in rows:
        dt = datetime.fromtimestamp(r['created_at']).astimezone().strftime('%d.%m.%Y %H:%M')
        lines.append(f"\n<b>Расход #{r['id']}</b> · −{money(_dec(r['amount']))} {esc(r['currency'] or 'USDT')}\n👛 {esc(r['wallet_name'])}\n📝 {esc(r['note'] or '—')}\n👤 {esc(r['created_by_name'] or '—')} · {dt}")
    if not rows:
        lines.append("\nПока нет подтверждённых расходов по кошелькам этой группы.")
    nav=[]
    if page>0: nav.append(InlineKeyboardButton(text="⬅️ Назад",callback_data=f"clientmenu:group_expenses:{page-1}"))
    if page+1<pages: nav.append(InlineKeyboardButton(text="Вперёд ➡️",callback_data=f"clientmenu:group_expenses:{page+1}"))
    rows_kb = [nav] if nav else []
    rows_kb.append([InlineKeyboardButton(text="↩️ В меню",callback_data="clientmenu:show_menu")])
    kb=InlineKeyboardMarkup(inline_keyboard=rows_kb)
    if edit:
        try: await message.edit_text("\n".join(lines),reply_markup=kb)
        except Exception: await message.answer("\n".join(lines),reply_markup=kb)
    else: await message.answer("\n".join(lines),reply_markup=kb)



# Администратор просматривает подтверждённые расходы групп из личного чата.
ADMIN_GROUP_EXPENSES_PER_PAGE = 5


async def show_admin_expense_groups(message: Message, bot: Bot, edit: bool = False, requester_id: int | None = None):
    admin_id = requester_id if requester_id is not None else (message.from_user.id if message.from_user else None)
    if message.chat.type != "private" or admin_id not in payout_admin_ids():
        await message.answer("⛔ Раздел доступен только администратору в личном чате с ботом.")
        return
    with db() as c:
        group_ids = [int(r["group_id"]) for r in c.execute(
            """SELECT DISTINCT group_id FROM wallets WHERE group_id IS NOT NULL
               UNION SELECT DISTINCT group_id FROM expenses WHERE group_id IS NOT NULL
               ORDER BY group_id"""
        ).fetchall()]
    if not group_ids:
        await safe_edit_or_answer(message, panel_text("Расходы групп") + "\n🫧 Пока нет групп с привязанными кошельками или расходами.", admin_home_keyboard(), edit=edit)
        return
    buttons = []
    lines = [panel_text("Расходы групп", f"Доступно групп: {len(group_ids)}"), "Выберите группу:"]
    last_group = get_setting(f"admin_last_expense_group:{admin_id}")
    if last_group and str(last_group) in {str(x) for x in group_ids}:
        buttons.append([InlineKeyboardButton(text="⏩ Продолжить последний просмотр", callback_data="admingroupexp:last")])
    for gid in group_ids:
        try:
            chat = await bot.get_chat(gid)
            title = chat.title or str(gid)
        except Exception:
            title = str(gid)
        with db() as c:
            total = c.execute(
                "SELECT COUNT(*) FROM expenses WHERE group_id=?", (gid,)
            ).fetchone()[0]
        lines.append(f"• {esc(title)} · записей: {total}")
        buttons.append([InlineKeyboardButton(
            text=f"👥 {title[:45]}",
            callback_data=f"admingroupexp:group:{gid}"
        )])
    buttons.append([InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if edit:
        try:
            await message.edit_text("\n".join(lines), reply_markup=markup)
        except Exception:
            await message.answer("\n".join(lines), reply_markup=markup)
    else:
        await message.answer("\n".join(lines), reply_markup=markup)


async def show_admin_group_wallets(message: Message, group_id: int, bot: Bot, edit: bool = False):
    if message.chat.type != "private":
        return
    with db() as c:
        group = c.execute("SELECT id,name FROM wallets WHERE group_id=? ORDER BY id", (group_id,)).fetchall()
    try:
        chat = await bot.get_chat(group_id)
        group_title = chat.title or str(group_id)
    except Exception:
        group_title = str(group_id)
    buttons = [[InlineKeyboardButton(
        text="👛 Все кошельки группы",
        callback_data=f"admingroupexp:wallet:{group_id}:all"
    )]]
    for wallet in group:
        buttons.append([InlineKeyboardButton(
            text=f"👛 {wallet['name'][:50]}",
            callback_data=f"admingroupexp:wallet:{group_id}:{wallet['id']}"
        )])
    buttons.append([InlineKeyboardButton(text="↩️ К списку групп", callback_data="admingroupexp:groups")])
    buttons.append([InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")])
    text = panel_text("Расходы группы", group_title) + "\nВыберите кошелёк:"
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
        except Exception:
            await message.answer(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)


async def show_admin_group_expense_periods(message: Message, group_id: int, wallet_filter: str,
                                           bot: Bot, edit: bool = False):
    """Выбор периода для расходов выбранной группы и кошелька."""
    if message.chat.type != "private":
        return
    if wallet_filter != "all":
        if not wallet_filter.isdigit():
            return
        with db() as c:
            valid = c.execute("SELECT 1 FROM wallets WHERE id=? AND group_id=?",
                              (int(wallet_filter), group_id)).fetchone()
        if not valid:
            return
    try:
        chat = await bot.get_chat(group_id)
        group_title = chat.title or str(group_id)
    except Exception:
        group_title = str(group_id)
    wallet_label = "все кошельки группы"
    if wallet_filter != "all":
        with db() as c:
            wallet = c.execute("SELECT name FROM wallets WHERE id=? AND group_id=?",
                               (int(wallet_filter), group_id)).fetchone()
        wallet_label = wallet["name"] if wallet else "выбранный кошелёк"
    periods = [
        ("1", "🕐 За последние 24 часа"),
        ("7", "📅 За неделю"),
        ("30", "🗓 За месяц"),
        ("all", "♾ За всё время"),
    ]
    buttons = [[InlineKeyboardButton(
        text=label,
        callback_data=f"admingroupexp:period:{group_id}:{wallet_filter}:{period}"
    )] for period, label in periods]
    buttons.append([InlineKeyboardButton(
        text="👛 Выбрать другой кошелёк", callback_data=f"admingroupexp:group:{group_id}"
    )])
    buttons.append([InlineKeyboardButton(text="↩️ К списку групп", callback_data="admingroupexp:groups")])
    buttons.append([InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")])
    text = (f"📊 <b>РАСХОДЫ ГРУППЫ</b>\n\n👥 {esc(group_title)}\n"
            f"👛 {esc(wallet_label)}\n\nВыберите период:")
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
        except Exception:
            await message.answer(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)


def build_admin_group_expenses_view(group_id: int, wallet_filter: str, period: str, page: int):
    per_page = ADMIN_GROUP_EXPENSES_PER_PAGE
    info = expense_period(period)
    if info is None:
        return "Некорректный период.", InlineKeyboardMarkup(inline_keyboard=[])
    period_label, since_ts = info
    params = [group_id]
    wallet_clause = ""
    if wallet_filter != "all":
        if not wallet_filter.isdigit():
            return "Некорректный кошелёк.", InlineKeyboardMarkup(inline_keyboard=[])
        wallet_clause = " AND e.wallet_id=?"
        params.append(int(wallet_filter))
    date_clause = " AND e.created_at>=?" if since_ts else ""
    if since_ts:
        params.append(since_ts)
    with db() as c:
        total = c.execute(
            f"SELECT COUNT(*) FROM expenses e WHERE e.group_id=?{wallet_clause}{date_clause}", params
        ).fetchone()[0]
        amount_rows = c.execute(
            f"SELECT amount FROM expenses e WHERE e.group_id=?{wallet_clause}{date_clause}", params
        ).fetchall()
        total_amount = sum((_dec(r["amount"]) for r in amount_rows), Decimal(0))
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(page, pages - 1))
        rows = c.execute(
            f"""SELECT e.id,e.amount,e.currency,e.category,e.note,e.created_at,e.created_by_name,
                       w.name AS wallet_name
                FROM expenses e LEFT JOIN wallets w ON w.id=e.wallet_id
                WHERE e.group_id=?{wallet_clause}{date_clause}
                ORDER BY e.created_at DESC,e.id DESC LIMIT ? OFFSET ?""",
            params + [per_page, page * per_page]
        ).fetchall()
    if wallet_filter == "all":
        wallet_label = "все кошельки"
    else:
        with db() as c:
            wallet = c.execute("SELECT name FROM wallets WHERE id=? AND group_id=?",
                               (int(wallet_filter), group_id)).fetchone()
        wallet_label = wallet["name"] if wallet else "выбранный кошелёк"
    lines = [
        f"💸 <b>Итого: −{money(total_amount)} USDT</b>",
        f"🧾 Записей: {total}",
        f"👛 Фильтр: {esc(wallet_label)}",
        f"📅 Период: {esc(period_label)}",
    ]
    first = page * per_page
    if rows:
        lines.append(f"\n<b>Записи {first + 1}–{first + len(rows)} из {total}:</b>")
        buttons = []
        for number, row in enumerate(rows, first + 1):
            when = datetime.fromtimestamp(row["created_at"]).astimezone().strftime("%d.%m.%Y %H:%M")
            note = (row["note"] or row["category"] or "—")[:100]
            author = f" · {esc(row['created_by_name'])}" if row["created_by_name"] else ""
            lines.append(
                f"\n<b>{number}.</b> −{money(_dec(row['amount']))} {esc(row['currency'] or 'USDT')} · "
                f"{esc(row['wallet_name'] or 'без кошелька')}\n"
                f"📝 {esc(note)}\n🕒 {when}{author}"
            )
            buttons.append([InlineKeyboardButton(
                text=f"🗑 Удалить расход #{row['id']}",
                callback_data=f"expdel:select:{row['id']}:group:{group_id}:{wallet_filter}:{period}:{page}"
            )])
    else:
        lines.append("\nПо выбранным условиям подтверждённых расходов нет.")
        buttons = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=f"admingroupexp:page:{group_id}:{wallet_filter}:{period}:{page - 1}"
        ))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(
            text="Вперёд ➡️",
            callback_data=f"admingroupexp:page:{group_id}:{wallet_filter}:{period}:{page + 1}"
        ))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(
        text="📅 Изменить период",
        callback_data=f"admingroupexp:wallet:{group_id}:{wallet_filter}"
    )])
    buttons.append([InlineKeyboardButton(
        text="👛 Выбрать другой кошелёк",
        callback_data=f"admingroupexp:group:{group_id}"
    )])
    buttons.append([InlineKeyboardButton(
        text="↩️ К списку групп",
        callback_data="admingroupexp:groups"
    )])
    buttons.append([InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")])
    return panel_text("Расходы группы", f"Период: {period_label}") + "\n" + "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def admin_group_expenses_callback(callback: CallbackQuery, bot: Bot):
    if (not callback.from_user or callback.from_user.id not in payout_admin_ids()
            or not callback.message or callback.message.chat.type != "private"):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "groups":
        await show_admin_expense_groups(callback.message, bot, edit=True, requester_id=callback.from_user.id)
    elif action == "last":
        gid = get_setting(f"admin_last_expense_group:{callback.from_user.id}")
        wallet_filter = get_setting(f"admin_last_expense_wallet:{callback.from_user.id}", "all") or "all"
        period = get_setting(f"admin_last_expense_period:{callback.from_user.id}", "7") or "7"
        if not gid:
            await callback.answer("Нет сохранённого просмотра.", show_alert=True)
            return
        text, markup = build_admin_group_expenses_view(int(gid), wallet_filter, period, 0)
        await safe_edit_or_answer(callback.message, text, markup, edit=True)
    elif action == "group" and len(parts) == 3 and parts[2].lstrip("-").isdigit():
        set_setting(f"admin_last_expense_group:{callback.from_user.id}", parts[2])
        set_setting(f"admin_last_expense_wallet:{callback.from_user.id}", "all")
        await show_admin_group_wallets(callback.message, int(parts[2]), bot, edit=True)
    elif action == "wallet" and len(parts) == 4 and parts[2].lstrip("-").isdigit():
        gid, wallet_filter = int(parts[2]), parts[3]
        if wallet_filter != "all" and not wallet_filter.isdigit():
            await callback.answer("Некорректный кошелёк.", show_alert=True)
            return
        if wallet_filter != "all":
            with db() as c:
                valid = c.execute("SELECT 1 FROM wallets WHERE id=? AND group_id=?",
                                  (int(wallet_filter), gid)).fetchone()
            if not valid:
                await callback.answer("Кошелёк не принадлежит этой группе.", show_alert=True)
                return
        set_setting(f"admin_last_expense_group:{callback.from_user.id}", str(gid))
        set_setting(f"admin_last_expense_wallet:{callback.from_user.id}", wallet_filter)
        await show_admin_group_expense_periods(callback.message, gid, wallet_filter, bot, edit=True)
    elif action == "period" and len(parts) == 5 and parts[2].lstrip("-").isdigit():
        gid, wallet_filter, period = int(parts[2]), parts[3], parts[4]
        if expense_period(period) is None:
            await callback.answer("Некорректный период.", show_alert=True)
            return
        if wallet_filter != "all":
            if not wallet_filter.isdigit():
                await callback.answer("Некорректный фильтр.", show_alert=True)
                return
            with db() as c:
                valid = c.execute("SELECT 1 FROM wallets WHERE id=? AND group_id=?",
                                  (int(wallet_filter), gid)).fetchone()
            if not valid:
                await callback.answer("Кошелёк не принадлежит этой группе.", show_alert=True)
                return
        set_setting(f"admin_last_expense_group:{callback.from_user.id}", str(gid))
        set_setting(f"admin_last_expense_wallet:{callback.from_user.id}", wallet_filter)
        set_setting(f"admin_last_expense_period:{callback.from_user.id}", period)
        text, markup = build_admin_group_expenses_view(gid, wallet_filter, period, 0)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            await callback.message.answer(text, reply_markup=markup)
    elif action == "page" and len(parts) == 6 and parts[2].lstrip("-").isdigit() and parts[5].isdigit():
        gid, wallet_filter, period, page = int(parts[2]), parts[3], parts[4], int(parts[5])
        if expense_period(period) is None:
            await callback.answer("Некорректный период.", show_alert=True)
            return
        if wallet_filter != "all":
            if not wallet_filter.isdigit():
                await callback.answer("Некорректный фильтр.", show_alert=True)
                return
            with db() as c:
                valid = c.execute("SELECT 1 FROM wallets WHERE id=? AND group_id=?",
                                  (int(wallet_filter), gid)).fetchone()
            if not valid:
                await callback.answer("Кошелёк не принадлежит этой группе.", show_alert=True)
                return
        text, markup = build_admin_group_expenses_view(gid, wallet_filter, period, page)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass
    else:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    await callback.answer()


async def show_group_expense_requests(message: Message, page: int = 0, edit: bool = False):
    """Общий список заявок на расходы группы, независимо от кошелька."""
    per_page=8
    group_id=message.chat.id
    with db() as c:
        total=c.execute("SELECT COUNT(*) FROM expense_requests WHERE group_id=?",(group_id,)).fetchone()[0]
        pages=max(1,(total+per_page-1)//per_page); page=max(0,min(page,pages-1))
        rows=c.execute("""SELECT er.id,er.amount,er.note,er.status,er.created_at,er.decided_at,er.requester_name,
                                er.wallet_id,w.name AS wallet_name
                         FROM expense_requests er LEFT JOIN wallets w ON w.id=er.wallet_id
                         WHERE er.group_id=? ORDER BY er.id DESC LIMIT ? OFFSET ?""",
                       (group_id,per_page,page*per_page)).fetchall()
    labels={"pending":"⏳ Ожидает решения","approved":"✅ Подтверждена","rejected":"❌ Отклонена","delivery_failed":"⚠️ Не доставлена администратору"}
    lines=[f"🗂 <b>ЗАЯВКИ ГРУППЫ</b> · страница {page+1}/{pages}",f"Всего заявок: {total}"]
    for r in rows:
        dt=datetime.fromtimestamp(r['created_at']).astimezone().strftime('%d.%m.%Y %H:%M')
        wallet_line = f"\n👛 {esc(r['wallet_name'])}" if r['wallet_id'] is not None and r['wallet_name'] else "\n👛 Не привязана к кошельку"
        lines.append(f"\n<b>Заявка #{r['id']}</b> · {money(_dec(r['amount']))} USDT\n👤 {esc(r['requester_name'] or '—')}{wallet_line}\n📝 {esc(r['note'] or '—')}\n{labels.get(r['status'],esc(r['status']))} · {dt}")
    if not rows: lines.append("\nПока нет заявок в этой группе.")
    nav=[]
    if page>0: nav.append(InlineKeyboardButton(text="⬅️ Назад",callback_data=f"clientmenu:group_requests:{page-1}"))
    if page+1<pages: nav.append(InlineKeyboardButton(text="Вперёд ➡️",callback_data=f"clientmenu:group_requests:{page+1}"))
    rows_kb=[nav] if nav else []
    rows_kb.append([InlineKeyboardButton(text="↩️ В меню",callback_data="clientmenu:show_menu")])
    kb=InlineKeyboardMarkup(inline_keyboard=rows_kb)
    if edit:
        try: await message.edit_text("\n".join(lines),reply_markup=kb)
        except Exception: await message.answer("\n".join(lines),reply_markup=kb)
    else: await message.answer("\n".join(lines),reply_markup=kb)


async def show_wallet_history(message: Message, wallet_id: int, edit: bool = False):
    with db() as c:
        wallet=c.execute("SELECT id,name,address FROM wallets WHERE id=? AND group_id=?",(wallet_id,message.chat.id)).fetchone()
        if not wallet:
            await message.answer("⚠️ Кошелёк не найден или не привязан к этой группе."); return
        rows=c.execute("""SELECT t.*,w.name,w.address AS wallet_address FROM transactions t
                          JOIN wallets w ON w.id=t.wallet_id WHERE t.wallet_id=?
                          ORDER BY t.block_timestamp DESC LIMIT 20""",(wallet_id,)).fetchall()
    if not rows:
        text=f"📊 <b>ИСТОРИЯ ПЕРЕВОДОВ · {esc(wallet['name'])}</b>\n\nПока переводов не обнаружено."
    else:
        lines=[f"📊 <b>ИСТОРИЯ ПЕРЕВОДОВ · {esc(wallet['name'])}</b>"]
        for tx in rows:
            incoming=str(tx["to_address"]).strip()==str(tx["wallet_address"]).strip()
            sign="+" if incoming else "−"; label="📥 Поступление" if incoming else "📤 Списание"
            lines.append(f"\n{label}: <b>{sign}{money(Decimal(str(tx['amount'])))} USDT</b>\n{fmt_time(tx['block_timestamp'])}\n🔗 {explorer(tx['txid'])}")
        text="\n".join(lines)
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👛 Другой кошелёк",callback_data="clientmenu:history"),InlineKeyboardButton(text="↩️ В меню",callback_data="clientmenu:show_menu")]
    ])
    if edit:
        try: await message.edit_text(text,reply_markup=kb,disable_web_page_preview=True)
        except Exception: await message.answer(text,reply_markup=kb,disable_web_page_preview=True)
    else: await message.answer(text,reply_markup=kb,disable_web_page_preview=True)


async def show_my_expenses(message: Message):
    user=message.from_user; group_id=message.chat.id
    with db() as c:
        rows=c.execute("SELECT id,amount,note,status,created_at,decided_at FROM expense_requests WHERE group_id=? AND requester_id=? ORDER BY id DESC LIMIT 20",(group_id,user.id)).fetchall()
    if not rows:
        await message.answer("🧾 У вас пока нет заявок на расходы в этой группе."); return
    labels={"pending":"⏳ Ожидает подтверждения","approved":"✅ Подтверждена","rejected":"❌ Отклонена","delivery_failed":"⚠️ Не доставлена администратору"}
    lines=["🧾 <b>МОИ РАСХОДЫ</b>"]
    for r in rows:
        lines.append(f"\n<b>Заявка #{r['id']}</b> · {money(Decimal(r['amount']))} USDT\n{esc(r['note'] or '—')}\n{labels.get(r['status'],esc(r['status']))} · {datetime.fromtimestamp(r['created_at']).astimezone().strftime('%d.%m.%Y %H:%M')}")
    await message.answer("\n".join(lines))


async def cmd_addwallet(message: Message, bot: Bot):
    if not await is_authorized_admin(message, bot):
        await message.answer("Добавлять кошельки могут только администраторы группы или ADMIN_IDS.")
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3:
        await message.answer("Формат: /addwallet Название TXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX")
        return
    name, address = parts[1].strip(), parts[2].strip()
    if not valid_tron_address(address):
        await message.answer("Адрес не похож на TRON-адрес Base58 (обычно начинается с T). Проверь адрес.")
        return
    try:
        with db() as c:
            c.execute("INSERT INTO wallets(name,address,added_at) VALUES(?,?,?)", (name, address, int(time.time())))
        await message.answer(f"✅ Кошелёк добавлен: {name}\nАдрес: {address}")
    except sqlite3.IntegrityError:
        await message.answer("Этот адрес уже добавлен.")

async def cmd_wallets(message: Message):
    rows = wallets()
    if not rows:
        await message.answer(panel_text("Кошельки") + "\n🫧 <b>Кошельков пока нет</b>\nДобавьте первый через «➕ Добавить кошелёк».", reply_markup=admin_home_keyboard())
        return
    lines = [panel_text("Кошельки", f"Всего отслеживается: {len(rows)}"), ""]
    for r in rows:
        lines.append(
            f"👛 <b>{esc(r['name'])}</b> · <code>#{r['id']}</code>\n"
            f"💰 {money(Decimal(r['blockchain_balance'] or '0'))} USDT\n"
            f"🕒 Проверен: {datetime.fromtimestamp(r['balance_updated_at']).astimezone().strftime('%d.%m.%Y %H:%M') if r['balance_updated_at'] else 'ещё не проверялся'}\n"
            f"🔗 <code>{esc(r['address'])}</code>\n"
            f"👥 Группа: <code>{r['group_id']}</code>" if r['group_id'] is not None else
            f"👛 <b>{esc(r['name'])}</b> · <code>#{r['id']}</code>\n"
            f"💰 {money(Decimal(r['blockchain_balance'] or '0'))} USDT\n"
            f"🕒 Проверен: {datetime.fromtimestamp(r['balance_updated_at']).astimezone().strftime('%d.%m.%Y %H:%M') if r['balance_updated_at'] else 'ещё не проверялся'}\n"
            f"🔗 <code>{esc(r['address'])}</code>\n👥 Группа: не привязана"
        )
    await message.answer("\n\n".join(lines), reply_markup=admin_home_keyboard(), disable_web_page_preview=True)

async def show_wallet_delete_confirmation(message: Message, wallet):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, удалить кошелёк", callback_data=f"adminwalletdel:yes:{wallet['id']}")],
        [InlineKeyboardButton(text="↩️ Отмена", callback_data="adminwalletdel:no")],
    ])
    await message.answer(
        panel_text("Подтверждение удаления кошелька") +
        f"\n👛 <b>{esc(wallet['name'])}</b> · <code>#{wallet['id']}</code>\n"
        f"🔗 <code>{esc(wallet['address'])}</code>\n\n"
        "⚠️ Расходы сохранятся, но потеряют привязку к кошельку. История блокчейн-переводов этого кошелька будет удалена.\n\nПодтвердите действие:",
        reply_markup=kb,
    )


async def admin_wallet_delete_callback(callback: CallbackQuery, bot: Bot):
    if not callback.from_user or not callback.message:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    authorized = callback.from_user.id in payout_admin_ids()
    if not authorized and callback.message.chat.type in ("group", "supergroup"):
        try:
            member = await bot.get_chat_member(callback.message.chat.id, callback.from_user.id)
            authorized = member.status in ("administrator", "creator")
        except Exception:
            authorized = False
    if not authorized:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    if len(parts) >= 2 and parts[1] == "no":
        home_markup = admin_home_keyboard() if callback.message.chat.type == "private" else None
        await callback.message.edit_text("↩️ Удаление кошелька отменено.", reply_markup=home_markup)
        await callback.answer("Отменено")
        return
    if len(parts) != 3 or parts[1] != "yes" or not parts[2].isdigit():
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    wallet_id = int(parts[2])
    try:
        with db() as c:
            wallet = c.execute("SELECT id,name,address FROM wallets WHERE id=?", (wallet_id,)).fetchone()
            if not wallet:
                await callback.answer("Кошелёк уже отсутствует.", show_alert=True)
                return
            c.execute("UPDATE expenses SET wallet_id=NULL WHERE wallet_id=?", (wallet_id,))
            c.execute("DELETE FROM transactions WHERE wallet_id=?", (wallet_id,))
            c.execute("DELETE FROM wallets WHERE id=?", (wallet_id,))
        home_markup = admin_home_keyboard() if callback.message.chat.type == "private" else None
        await callback.message.edit_text(
            f"✅ Кошелёк <b>{esc(wallet['name'])}</b> удалён.\n"
            "История расходов сохранена без привязки к кошельку; блокчейн-история этого кошелька удалена.",
            reply_markup=home_markup,
        )
        await callback.answer("Кошелёк удалён.")
    except sqlite3.Error:
        log.exception("Failed to delete wallet %s", wallet_id)
        await callback.answer("Не удалось удалить кошелёк.", show_alert=True)


async def cmd_delwallet(message: Message, bot: Bot):
    """Удаляет кошелёк из мониторинга, сохраняя историю расходов."""
    if not await is_authorized_admin(message, bot):
        await message.answer("Удалять кошельки могут только администраторы группы или ADMIN_IDS.")
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        await message.answer("Формат: /delwallet ID_ИЛИ_НАЗВАНИЕ\nПосмотреть ID можно командой /wallets.")
        return

    identifier = parts[1].strip()
    wallet = await find_wallet(identifier)
    if wallet is None:
        await message.answer(f"❌ Кошелёк «{identifier}» не найден. Проверь /wallets.")
        return

    await show_wallet_delete_confirmation(message, wallet)

async def refresh_balance_card(message: Message, bot: Bot, *, edit: bool = True):
    rows = wallets()
    if not rows:
        await safe_edit_or_answer(message, panel_text("Балансы") + "\nСначала добавьте кошелёк.", admin_home_keyboard(), edit=edit)
        return
    lines = [panel_text("Балансы USDT · TRC20", f"Кошельков: {len(rows)}"), ""]
    updated = 0
    async with aiohttp.ClientSession() as session:
        for row in rows:
            try:
                bal = await get_usdt_balance(session, row["address"])
                save_wallet_balance(row["id"], bal)
                updated += 1
                lines.append(f"🟢 <b>{esc(row['name'])}</b>\n💰 <b>{money(bal)} USDT</b>")
            except Exception as e:
                log.warning("Balance check failed for %s: %s", row["name"], e)
                lines.append(f"🔴 <b>{esc(row['name'])}</b>\n⚠️ Не удалось получить баланс; сохранено: {money(Decimal(str(row['blockchain_balance'] or '0')))} USDT")
    lines.extend(["", f"🕒 Обновлено: {datetime.now().astimezone().strftime('%d.%m.%Y %H:%M:%S')}", f"✅ Успешно: {updated}/{len(rows)}"])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="adminui:balance")],
        [InlineKeyboardButton(text="🏠 Админ-меню", callback_data="adminui:home")],
    ])
    await safe_edit_or_answer(message, "\n\n".join(lines), kb, edit=edit)


async def cmd_balance(message: Message, bot: Bot):
    rows = wallets()
    if not rows:
        await message.answer(panel_text("Балансы") + "\nСначала добавьте кошелёк командой /addwallet.", reply_markup=admin_home_keyboard())
        return
    placeholder = await message.answer("⏳ <b>Обновляю балансы кошельков…</b>")
    await refresh_balance_card(placeholder, bot, edit=True)

async def cmd_transactions(message: Message):
    with db() as c:
        rows = c.execute("""SELECT t.*,w.name FROM transactions t JOIN wallets w ON w.id=t.wallet_id
                            ORDER BY t.block_timestamp DESC LIMIT 15""").fetchall()
    if not rows:
        await message.answer(panel_text("Переводы") + "\n🫧 Сохранённых переводов пока нет. Проверка начнётся после добавления кошелька.", reply_markup=admin_home_keyboard())
        return
    lines = [panel_text("Последние переводы USDT", f"Показаны последние {len(rows)} операций"), ""]
    for r in rows:
        sign = "+" if r["to_address"].strip() == wallets_address(r["wallet_id"]).strip() else "−"
        lines.append(f"• {r['name']}: {sign}{r['amount']} USDT\n  {fmt_time(r['block_timestamp'])}\n  {explorer(r['txid'])}")
    await message.answer("\n".join(lines), reply_markup=admin_home_keyboard(), disable_web_page_preview=True)

def wallets_address(wallet_id):
    with db() as c:
        row = c.execute("SELECT address FROM wallets WHERE id=?", (wallet_id,)).fetchone()
    return row["address"] if row else ""

async def cmd_setgroup(message: Message, bot: Bot):
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Эту команду нужно выполнить внутри нужной Telegram-группы.\nПример: /setgroup 7725")
        return

    if not await is_authorized_admin(message, bot):
        await message.answer("Привязывать группы могут только администраторы этой группы или ADMIN_IDS.")
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        await message.answer("Укажи кошелёк, который нужно привязать к этой группе.\nПример: /setgroup 7725")
        return

    identifier = parts[1].strip()
    with db() as c:
        # Сначала ищем по имени, чтобы кошелёк с названием "7725" работал ожидаемо;
        # если имени нет, пробуем найти по внутреннему ID записи.
        wallet = c.execute(
            "SELECT * FROM wallets WHERE lower(name)=lower(?) LIMIT 1", (identifier,)
        ).fetchone()
        if wallet is None and identifier.isdigit():
            wallet = c.execute("SELECT * FROM wallets WHERE id=?", (int(identifier),)).fetchone()

        if wallet is None:
            await message.answer(f"❌ Кошелёк «{identifier}» не найден. Сначала добавь его командой /addwallet.")
            return

        c.execute("UPDATE wallets SET group_id=? WHERE id=?", (message.chat.id, wallet["id"]))

    try:
        await bot.send_message(
            message.chat.id,
            f"✅ Группа привязана к кошельку «{wallet['name']}».\n"
            f"Адрес: {wallet['address']}\n"
            f"ID группы: {message.chat.id}\n\n"
            "Автоматические уведомления о переводах этого кошелька будут приходить сюда."
        )
    except Exception as e:
        log.exception("Failed to send group binding confirmation: %s", e)

async def cmd_pinwallet(message: Message, bot: Bot):
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Команду /pinwallet нужно выполнить в группе, где нужно закрепить адрес.")
        return
    if not await is_authorized_admin(message, bot):
        await message.answer("Закреплять адреса могут только администраторы группы или ADMIN_IDS.")
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        await message.answer("Формат: /pinwallet 7725")
        return
    identifier = parts[1].strip()
    wallet = await find_wallet(identifier)
    if wallet is None:
        await message.answer(f"❌ Кошелёк «{identifier}» не найден. Проверь /wallets.")
        return
    card = await bot.send_message(
        message.chat.id,
        f"👛 <b>КОШЕЛЁК {wallet['name']}</b>\n\n"
        f"<code>{wallet['address']}</code>\n\n"
        "⚠️ Проверяйте адрес перед отправкой средств.",
        disable_web_page_preview=True,
    )
    try:
        await bot.pin_chat_message(message.chat.id, card.message_id, disable_notification=True)
        await message.answer(f"✅ Адрес кошелька {wallet['name']} опубликован и закреплён.")
    except Exception as e:
        log.exception("Failed to pin wallet card: %s", e)
        await message.answer("Сообщение отправлено, но закрепить его не удалось. Проверь права бота на закрепление сообщений.")


def payout_admin_ids():
    return {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}


def client_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Запросить выплату", callback_data="clientmenu:payout")],
        [InlineKeyboardButton(text="💰 Баланс кошелька", callback_data="clientmenu:balance"),
         InlineKeyboardButton(text="📊 История переводов", callback_data="clientmenu:history")],
        [InlineKeyboardButton(text="📋 Мои заявки", callback_data="clientmenu:requests")],
        [InlineKeyboardButton(text="➕ Внести расход", callback_data="clientmenu:add_expense")],
        [InlineKeyboardButton(text="📊 Расход группы", callback_data="clientmenu:group_expenses"),
         InlineKeyboardButton(text="🗂 Заявки группы", callback_data="clientmenu:group_requests")],
    ])


async def cmd_menu(message: Message):
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Меню пользователей доступно в рабочей группе.", reply_markup=ReplyKeyboardRemove())
        return
    await message.answer(
        "✨ <b>МЕНЮ ПОЛЬЗОВАТЕЛЯ</b>\n━━━━━━━━━━━━━━━━━━\nВыберите нужное действие:",
        reply_markup=client_menu_keyboard(),
    )


async def client_menu_callback(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type not in ("group", "supergroup"):
        await callback.answer("Меню доступно в рабочей группе.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    user = callback.from_user

    if action in {"balance", "history"}:
        wallets_rows = group_wallets(callback.message.chat.id)
        if not wallets_rows:
            await callback.message.answer("⚠️ К этой группе ещё не привязан ни один кошелёк. Администратор должен выполнить /setgroup в этой группе.")
        else:
            label = "баланса" if action == "balance" else "истории переводов"
            await safe_edit_or_answer(
                callback.message,
                f"👛 <b>Выберите кошелёк для просмотра {label}:</b>",
                group_wallet_picker(action, wallets_rows),
                edit=True,
            )
        await callback.answer()
        return
    if action in {"group_expenses", "group_requests"}:
        p = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if action == "group_expenses":
            await show_group_expenses(callback.message, p, edit=True)
        else:
            await show_group_expense_requests(callback.message, p, edit=True)
        await callback.answer()
        return
    if action.startswith("wallet_"):
        sub = action[7:]
        if len(parts) < 3 or not parts[2].isdigit():
            await callback.answer("Некорректный кошелёк.", show_alert=True); return
        wallet_id = int(parts[2])
        wallet = next((w for w in group_wallets(callback.message.chat.id) if int(w['id']) == wallet_id), None)
        if not wallet:
            await callback.answer("Кошелёк не привязан к этой группе.", show_alert=True); return
        if sub == "history":
            await show_wallet_history(callback.message, wallet_id, edit=True)
        elif sub in {"balance", "refresh"}:
            await callback.answer("⏳ Проверяю баланс кошелька…")
            try:
                async with aiohttp.ClientSession() as session:
                    bal = await get_usdt_balance(session, wallet['address'])
                save_wallet_balance(wallet_id, bal)
                balance_text = f"💰 <b>БАЛАНС КОШЕЛЬКА · {esc(wallet['name'])}</b>\n\n💵 Баланс: <b>{money(bal)} USDT</b>\n🕒 Проверено: {datetime.now().astimezone().strftime('%d.%m.%Y %H:%M:%S')}"
            except Exception as e:
                log.warning("Client balance check failed for wallet %s: %s", wallet['name'], e)
                balance_text = f"💰 <b>БАЛАНС КОШЕЛЬКА · {esc(wallet['name'])}</b>\n\n💵 Последний сохранённый баланс: <b>{money(Decimal(str(wallet['blockchain_balance'] or '0')))} USDT</b>\n⚠️ Сейчас не удалось обновить баланс."
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"clientmenu:wallet_refresh:{wallet_id}")],
                [InlineKeyboardButton(text="👛 Другой кошелёк", callback_data="clientmenu:balance"), InlineKeyboardButton(text="↩️ В меню", callback_data="clientmenu:show_menu")],
            ])
            await safe_edit_or_answer(callback.message, balance_text, kb, edit=True)
            return
        await callback.answer()
        return
    if action == "add_expense":
        await state.clear()
        await state.update_data(expense_group_id=callback.message.chat.id, expense_requester_id=user.id)
        await state.set_state(ClientExpenseFlow.amount_note)
        await safe_edit_or_answer(
            callback.message,
            panel_text("Заявка на расход", "Шаг 1 из 2") + "\nОтправьте сумму и описание одним сообщением.\nПример: <code>25 Покупка расходников</code>\n\nДля отмены нажмите кнопку ниже или отправьте /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="clientmenu:cancel")]]),
            edit=True,
        )
        await callback.answer()
        return
    if action == "show_menu":
        try:
            await callback.message.edit_text(
                "✨ <b>МЕНЮ ПОЛЬЗОВАТЕЛЯ</b>\n━━━━━━━━━━━━━━━━━━\nВыберите нужное действие:",
                reply_markup=client_menu_keyboard(),
            )
        except Exception:
            await callback.message.answer(
                "🧾 <b>МЕНЮ ПОЛЬЗОВАТЕЛЯ</b>\n\nВыберите нужное действие:",
                reply_markup=client_menu_keyboard(),
            )
        await callback.answer()
        return
    if action == "cancel":
        data = await state.get_data()
        owns_payout = data.get("payout_chat_id") == callback.message.chat.id and data.get("payout_user_id") == user.id
        owns_expense = data.get("expense_group_id") == callback.message.chat.id and data.get("expense_requester_id") == user.id
        if not (owns_payout or owns_expense):
            await callback.answer("Это не ваша заявка.", show_alert=True)
            return
        await state.clear()
        await safe_edit_or_answer(callback.message,
            "↩️ Создание заявки отменено.",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 В меню", callback_data="clientmenu:show_menu")]]),
            edit=True)
        await callback.answer("Отменено.")
        return
    if action == "payout":
        await state.clear()
        await state.update_data(payout_chat_id=callback.message.chat.id, payout_user_id=user.id,
                                payout_user_name=user.full_name, payout_username=user.username,
                                payout_chat_title=callback.message.chat.title or str(callback.message.chat.id))
        await state.set_state(ClientPayoutFlow.wallet_address)
        # Шаг 1 из 2: адрес кошелька. Шаг 2 (сумма и назначение) — в client_payout_amount.
        await safe_edit_or_answer(
            callback.message,
            panel_text("Заявка на выплату", "Шаг 1 из 2") +
            f"{esc(user.full_name)}, отправьте адрес кошелька получателя USDT TRC20:\n\n"
            "Пример: <code>TXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX</code>",
            client_payout_cancel_keyboard(),
            edit=True,
        )
    elif action == "requests":
        with db() as c:
            rows = c.execute(
                "SELECT id, wallet_address, amount, purpose, status, created_at FROM payout_requests WHERE source_chat_id=? AND requester_id=? ORDER BY id DESC LIMIT 10",
                (callback.message.chat.id, user.id),
            ).fetchall()
        if not rows:
            text = f"📋 <b>Мои заявки</b>\n\n{esc(user.full_name)}, у вас пока нет заявок в этой группе."
        else:
            labels = {
                "pending": "⏳ Ожидает оплаты",
                "awaiting_confirmation": "🟡 Проверяется подтверждение",
                "paid": "✅ Оплачена",
                "cancelled": "❌ Отменена",
                "delivery_failed": "⚠️ Не доставлена администратору",
            }
            lines = ["📋 <b>МОИ ПОСЛЕДНИЕ ЗАЯВКИ</b>"]
            for row in rows:
                date = datetime.fromtimestamp(row["created_at"]).astimezone().strftime("%d.%m.%Y %H:%M")
                lines.append(f"\n<b>#{row['id']}</b> · {money(Decimal(row['amount']))} USDT\n👛 <code>{esc(str(row['wallet_address']))}</code>\n📝 Назначение: {esc(str(row['purpose'] or '—'))}\n{labels.get(row['status'], esc(row['status']))} · {date}")
            text = "\n".join(lines)
        await safe_edit_or_answer(callback.message, text, InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ В меню", callback_data="clientmenu:show_menu")]
        ]), edit=True)
    elif action == "rules":
        await safe_edit_or_answer(
            callback.message,
            "📖 <b>ПРАВИЛА</b>\n━━━━━━━━━━━━━━━━━━\n\n"
            "• Перед созданием заявки проверьте адрес TRON (TRC20).\n"
            "• Указывайте корректную сумму выплаты.\n"
            "• Не отправляйте пароль, seed-фразу или приватный ключ.\n"
            "• Статус выплаты обновится после подтверждения администратором.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="↩️ В меню", callback_data="clientmenu:show_menu")]
            ]),
            edit=True,
        )
    else:
        await callback.answer("Неизвестное действие.", show_alert=True)
        return
    await callback.answer()


def client_payout_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="clientmenu:cancel")]
    ])


async def client_payout_cancel(message: Message, state: FSMContext):
    if message.chat.type not in ("group", "supergroup"):
        return
    data = await state.get_data()
    if data.get("payout_chat_id") != message.chat.id or data.get("payout_user_id") != (message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await message.answer("❌ Создание заявки отменено.")


async def client_payout_address(message: Message, state: FSMContext):
    """Шаг 1 из 2: адрес кошелька получателя."""
    if message.chat.type not in ("group", "supergroup") or not message.from_user:
        return
    data = await state.get_data()
    if data.get("payout_chat_id") != message.chat.id or data.get("payout_user_id") != message.from_user.id:
        return
    address = (message.text or "").strip()
    if not valid_tron_address(address):
        await message.answer(
            "❌ Адрес кошелька выглядит некорректно. Нужен адрес TRON (TRC20), начинающийся с T.\n"
            "Отправьте адрес ещё раз.",
            reply_markup=client_payout_cancel_keyboard(),
        )
        return
    await state.update_data(payout_wallet=address)
    await state.set_state(ClientPayoutFlow.amount)
    await message.answer(
        f"✅ Кошелёк принят:\n<code>{esc(address)}</code>\n\n"
        "<b>Шаг 2 из 2.</b> Отправьте <b>сумму и назначение</b> одним сообщением:\n"
        "<code>Сумма Назначение</code>\n\n"
        "Пример: <code>150 Оплата услуг</code>",
        reply_markup=client_payout_cancel_keyboard(),
    )


async def client_payout_amount(message: Message, state: FSMContext, bot: Bot):
    """Шаг 2 из 2: сумма и назначение, затем создание заявки."""
    if message.chat.type not in ("group", "supergroup") or not message.from_user:
        return
    data = await state.get_data()
    if data.get("payout_chat_id") != message.chat.id or data.get("payout_user_id") != message.from_user.id:
        return
    address = data.get("payout_wallet")
    if not address:
        await state.clear()
        await message.answer("⚠️ Данные заявки потеряны. Начните заново через /menu.")
        return
    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "❌ Нужно указать сумму и назначение одним сообщением:\n"
            "<code>Сумма Назначение</code>\nПример: <code>150 Оплата услуг</code>",
            reply_markup=client_payout_cancel_keyboard(),
        )
        return
    raw_amount, purpose = parts[0].replace(",", "."), parts[1].strip()
    try:
        amount = Decimal(raw_amount)
        if not amount.is_finite() or amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        await message.answer(
            "❌ Сумма должна быть положительным числом, например 25 или 125.50.",
            reply_markup=client_payout_cancel_keyboard(),
        )
        return
    admins = payout_admin_ids()
    if not admins:
        await state.clear()
        await message.answer("⚠️ Не настроен ADMIN_IDS в .env. Заявка не создана.")
        return
    user = message.from_user
    now = int(time.time())
    chat_title = data.get("payout_chat_title", message.chat.title or str(message.chat.id))
    with db() as c:
        cur = c.execute("""INSERT INTO payout_requests
            (source_chat_id, source_chat_title, requester_id, requester_name, requester_username, wallet_address, amount, purpose, created_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (message.chat.id, chat_title, user.id, user.full_name, user.username, address, str(amount), purpose, now))
        request_id = cur.lastrowid
    when = datetime.fromtimestamp(now).astimezone().strftime("%d.%m.%Y %H:%M:%S")
    user_label = esc(f"@{user.username}" if user.username else user.full_name)
    admin_text = (f"💸 <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id}</b>\n\n"
                  f"👤 Пользователь: {user_label}\n"
                  f"💰 Сумма: <b>{money(amount)} USDT</b>\n"
                  f"👛 Кошелёк получателя:\n<code>{esc(address)}</code>\n"
                  f"📝 Назначение: <b>{esc(purpose)}</b>\n"
                  f"💬 Группа: {esc(str(chat_title))}\n"
                  f"🕒 Создана: {when}\n\nСтатус: ⏳ Ожидает оплаты")
    sent = 0
    for admin_id in admins:
        try:
            sent_message = await bot.send_message(admin_id, admin_text, reply_markup=payout_keyboard(request_id), disable_web_page_preview=True)
            with db() as c:
                c.execute("UPDATE payout_requests SET admin_message_id=?, admin_id=? WHERE id=?", (sent_message.message_id, admin_id, request_id))
            sent += 1
        except Exception as e:
            log.warning("Cannot send payout request to admin %s: %s", admin_id, e)
    await state.clear()
    if sent:
        await message.answer(
            f"✅ <b>Заявка #{request_id} создана!</b>\n"
            f"💰 Сумма: {money(amount)} USDT\n"
            f"👛 Кошелёк: <code>{esc(address)}</code>\n"
            f"📝 Назначение: {esc(purpose)}\n"
            "Администратор получил заявку."
        )
    else:
        with db() as c:
            c.execute("UPDATE payout_requests SET status='delivery_failed' WHERE id=?", (request_id,))
        await message.answer("⚠️ Не удалось доставить заявку администраторам. Попросите их открыть личный чат с ботом и нажать /start.")


def payout_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Оплатить", callback_data=f"payout:pay:{request_id}"),
         InlineKeyboardButton(text="❌ Отмена", callback_data=f"payout:cancel:{request_id}")],
        [InlineKeyboardButton(text="🧾 История", callback_data=f"payout:history:{request_id}"),
         InlineKeyboardButton(text="💰 Баланс", callback_data=f"payout:balance:{request_id}")],
    ])


def payout_cancel_only_keyboard(request_id: int) -> InlineKeyboardMarkup:
    """Клавиатура карточки после нажатия «Оплатить»: админ всё ещё может отменить заявку."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена заявки", callback_data=f"payout:cancel:{request_id}")]
    ])


def card_with_status(message: Message, status: str) -> str:
    """Заменяет строку «Статус: ...» в карточке заявки, а не дописывает вторую."""
    text = message.html_text or message.text or ""
    base = re.split(r"\n\s*\nСтатус:", text)[0]
    return f"{base}\n\nСтатус: {status}"


async def cmd_request(message: Message, bot: Bot):
    """Создать заявку одной командой: /request АДРЕС СУММА НАЗНАЧЕНИЕ"""
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Заявку на выплату нужно создавать в клиентской группе.")
        return
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) < 4:
        await message.answer(
            "Формат одной строкой:\n<code>/request Кошелёк Сумма Назначение</code>\n"
            "Пример: <code>/request TXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX 150 Оплата услуг</code>"
        )
        return
    address, raw_amount, purpose = parts[1].strip(), parts[2].replace(',', '.'), parts[3].strip()
    if not valid_tron_address(address):
        await message.answer("❌ Адрес кошелька выглядит некорректно. Нужен адрес TRON (TRC20), начинающийся с T.")
        return
    try:
        amount = Decimal(raw_amount)
        if not amount.is_finite() or amount <= 0 or not purpose:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        await message.answer("❌ Проверьте сумму и назначение. Сумма должна быть больше нуля.")
        return
    user = message.from_user
    if not user:
        await message.answer("Не удалось определить пользователя.")
        return
    admins = payout_admin_ids()
    if not admins:
        await message.answer("⚠️ Не настроен ADMIN_IDS в .env. Заявка не создана.")
        return
    now = int(time.time())
    chat_title = message.chat.title or str(message.chat.id)
    with db() as c:
        cur = c.execute("""INSERT INTO payout_requests
            (source_chat_id, source_chat_title, requester_id, requester_name, requester_username, wallet_address, amount, purpose, created_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (message.chat.id, chat_title, user.id, user.full_name, user.username, address, str(amount), purpose, now))
        request_id = cur.lastrowid
    when = datetime.fromtimestamp(now).astimezone().strftime("%d.%m.%Y %H:%M:%S")
    user_label = esc(f"@{user.username}" if user.username else user.full_name)
    admin_text = (f"💸 <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id}</b>\n\n"
                  f"👤 Пользователь: {user_label}\n"
                  f"💰 Сумма: <b>{money(amount)} USDT</b>\n"
                  f"👛 Кошелёк получателя:\n<code>{esc(address)}</code>\n"
                  f"📝 Назначение: <b>{esc(purpose)}</b>\n"
                  f"💬 Группа: {esc(chat_title)}\n🕒 Создана: {when}\n\nСтатус: ⏳ Ожидает оплаты")
    sent = 0
    for admin_id in admins:
        try:
            sent_message = await bot.send_message(admin_id, admin_text, reply_markup=payout_keyboard(request_id), disable_web_page_preview=True)
            with db() as c:
                c.execute("UPDATE payout_requests SET admin_message_id=?, admin_id=? WHERE id=?", (sent_message.message_id, admin_id, request_id))
            sent += 1
        except Exception as e:
            log.warning("Cannot send payout request to admin %s: %s", admin_id, e)
    if sent:
        await message.reply(f"✅ <b>Заявка #{request_id} отправлена администратору.</b>\n💰 {money(amount)} USDT\n👛 <code>{esc(address)}</code>\n📝 {esc(purpose)}")
    else:
        with db() as c:
            c.execute("UPDATE payout_requests SET status='delivery_failed' WHERE id=?", (request_id,))
        await message.reply("⚠️ Не удалось доставить заявку администраторам. Проверь ADMIN_IDS и попроси администраторов открыть личный чат с ботом и нажать /start.")


async def payout_callback(callback: CallbackQuery, bot: Bot):
    if not callback.from_user or callback.from_user.id not in payout_admin_ids() or callback.message is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer("Некорректная команда.", show_alert=True)
        return
    action, request_id = parts[1], int(parts[2])
    if callback.message.chat.type != "private":
        await callback.answer("Откройте заявку в личном чате с ботом.", show_alert=True)
        return

    with db() as c:
        row = c.execute("SELECT * FROM payout_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            await callback.answer("Заявка не найдена.", show_alert=True)
            return
        if action == "history":
            tx_rows = c.execute("""SELECT t.*,w.name FROM transactions t JOIN wallets w ON w.id=t.wallet_id
                                   ORDER BY t.block_timestamp DESC LIMIT 15""").fetchall()
            if not tx_rows:
                history_text = "🧾 Сохранённых переводов пока нет."
            else:
                lines = ["🧾 <b>ПОСЛЕДНИЕ ПЕРЕВОДЫ USDT</b>"]
                for tx in tx_rows:
                    sign = "+" if tx["to_address"].strip() == wallets_address(tx["wallet_id"]).strip() else "−"
                    lines.append(f"• {esc(str(tx['name']))}: {sign}{tx['amount']} USDT\n  {fmt_time(tx['block_timestamp'])}\n  {explorer(tx['txid'])}")
                history_text = "\n".join(lines)
            await callback.message.answer(history_text, disable_web_page_preview=True)
            await callback.answer()
            return
        if action == "balance":
            wallet_rows = wallets()
            if not wallet_rows:
                balance_text = "Сначала добавьте кошелёк в мониторинг."
            else:
                balance_lines = ["💰 <b>ТЕКУЩИЕ БАЛАНСЫ USDT (TRC20)</b>"]
                async with aiohttp.ClientSession() as session:
                    for wallet_row in wallet_rows:
                        try:
                            bal = await get_usdt_balance(session, wallet_row["address"])
                            save_wallet_balance(wallet_row["id"], bal)
                            balance_lines.append(f"• {esc(str(wallet_row['name']))}: {money(bal)} USDT")
                        except Exception as e:
                            log.warning("Balance check failed for %s: %s", wallet_row["name"], e)
                            balance_lines.append(f"• {esc(str(wallet_row['name']))}: не удалось получить баланс")
                balance_text = "\n".join(balance_lines)
            await callback.message.answer(balance_text, disable_web_page_preview=True)
            await callback.answer()
            return
        if row["status"] in ("paid", "cancelled", "delivery_failed"):
            await callback.answer(f"Заявка уже закрыта: {row['status']}.", show_alert=True)
            return
        if action == "pay":
            active = c.execute("SELECT request_id FROM payout_admin_sessions WHERE admin_id=?", (callback.from_user.id,)).fetchone()
            if active and int(active["request_id"]) != request_id:
                await callback.answer(f"Сначала заверши подтверждение заявки #{active['request_id']}.", show_alert=True)
                return
            if row["status"] == "awaiting_confirmation" and row["confirmation_admin_id"] not in (None, callback.from_user.id):
                await callback.answer("Эту заявку уже подтверждает другой администратор.", show_alert=True)
                return
            c.execute("UPDATE payout_requests SET status='awaiting_confirmation', confirmation_admin_id=?, confirmation_started_at=? WHERE id=? AND status IN ('pending','awaiting_confirmation')",
                      (callback.from_user.id, int(time.time()), request_id))
            c.execute("INSERT INTO payout_admin_sessions(admin_id,request_id,started_at) VALUES(?,?,?) ON CONFLICT(admin_id) DO UPDATE SET request_id=excluded.request_id, started_at=excluded.started_at",
                      (callback.from_user.id, request_id, int(time.time())))
        elif action == "cancel":
            # Нельзя отменить заявку, которую сейчас подтверждает другой администратор.
            if row["status"] == "awaiting_confirmation" and row["confirmation_admin_id"] not in (None, callback.from_user.id):
                await callback.answer("Эту заявку сейчас подтверждает другой администратор.", show_alert=True)
                return
            c.execute("UPDATE payout_requests SET status='cancelled', confirmation_admin_id=NULL WHERE id=? AND status IN ('pending','awaiting_confirmation')", (request_id,))
            c.execute("DELETE FROM payout_admin_sessions WHERE request_id=?", (request_id,))
        else:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return

    if action == "pay":
        # Оставляем на карточке только кнопку отмены, чтобы заявку можно было отменить и на этом шаге.
        try:
            await callback.message.edit_text(
                card_with_status(callback.message, "🟡 Ожидает подтверждения"),
                reply_markup=payout_cancel_only_keyboard(request_id),
            )
        except Exception:
            pass
        await callback.message.answer(
            f"💸 Заявка #{request_id}\n\n"
            "Пришлите скриншот подтверждения перевода или хеш транзакции одним следующим сообщением.\n"
            "Статус пока остаётся «Ожидает подтверждения»; оплаченной заявка станет только после получения подтверждения.\n"
            "Если передумали — нажмите «❌ Отмена заявки» под карточкой заявки."
        )
        await callback.answer("Ожидаю скриншот или хеш транзакции.")
        return

    try:
        await callback.message.edit_text(card_with_status(callback.message, "❌ Отменена"), reply_markup=None)
    except Exception:
        pass
    try:
        await bot.send_message(row["source_chat_id"], f"❌ <b>ЗАЯВКА НА ВЫПЛАТУ #{request_id} ОТМЕНЕНА</b>\n\n"
                               f"👤 Пользователь: {row['requester_name']}\n"
                               f"💰 Сумма: {money(Decimal(row['amount']))} USD\n"
                               f"👛 Кошелёк: <code>{esc(str(row['wallet_address']))}</code>\n"
                               f"📝 Назначение: {esc(str(row['purpose'] or '—'))}")
    except Exception as e:
        log.exception("Failed to notify source group about cancelled payout %s: %s", request_id, e)
    await callback.answer("Заявка отменена.")


async def finish_payout_confirmation(message: Message, bot: Bot, *, photo_id: str | None = None, tx_hash: str | None = None):
    admin_id = message.from_user.id if message.from_user else None
    if message.chat.type != "private" or admin_id not in payout_admin_ids():
        return False
    with db() as c:
        session = c.execute("SELECT request_id FROM payout_admin_sessions WHERE admin_id=?", (admin_id,)).fetchone()
        if not session:
            return False
        request_id = int(session["request_id"])
        row = c.execute("SELECT * FROM payout_requests WHERE id=?", (request_id,)).fetchone()
        if not row or row["status"] != "awaiting_confirmation" or row["confirmation_admin_id"] != admin_id:
            c.execute("DELETE FROM payout_admin_sessions WHERE admin_id=?", (admin_id,))
            await message.answer("Эта заявка уже закрыта или больше не ожидает подтверждения. Нажмите «Оплатить» у нужной заявки.")
            return True
        if tx_hash:
            try:
                async with aiohttp.ClientSession() as session_http:
                    verified = await verify_tron_payout(session_http, tx_hash, row['wallet_address'], row['amount'])
            except Exception:
                await message.answer("⚠️ Не удалось проверить TXID через TRONGrid. Заявка остаётся ожидающей подтверждения; проверь сеть/API key и отправь TXID ещё раз.")
                return True
            if not verified:
                await message.answer("❌ В блокчейне не найден подтверждённый USDT TRC20 перевод на нужный адрес и точную сумму. Заявка не отмечена оплаченной.")
                return True
        now = int(time.time())
        c.execute("UPDATE payout_requests SET status='paid', paid_at=?, screenshot_file_id=?, tx_hash=?, admin_id=? WHERE id=? AND status='awaiting_confirmation'",
                  (now, photo_id, tx_hash, admin_id, request_id))
        c.execute("DELETE FROM payout_admin_sessions WHERE admin_id=?", (admin_id,))

    when = datetime.fromtimestamp(now).astimezone().strftime("%d.%m.%Y %H:%M:%S")
    caption = (f"✅ <b>ВЫПЛАТА ВЫПОЛНЕНА · #{request_id}</b>\n\n"
               f"💰 Сумма: <b>{money(Decimal(row['amount']))} USD</b>\n"
               f"👛 Кошелёк: <code>{esc(str(row['wallet_address']))}</code>\n"
               f"📝 Назначение: {esc(str(row['purpose'] or '—'))}\n"
               f"🕒 Оплачено: {when}\n")
    if tx_hash:
        caption += f"🔗 Хеш транзакции: <code>{tx_hash}</code>\nhttps://tronscan.org/#/transaction/{tx_hash}"
    else:
        caption += "📸 Подтверждение перевода приложено."

    try:
        if photo_id:
            await bot.send_photo(row["source_chat_id"], photo_id, caption=caption, disable_notification=False)
        else:
            await bot.send_message(row["source_chat_id"], caption, disable_web_page_preview=True)
        await message.answer(f"✅ Заявка #{request_id} отмечена оплаченной, подтверждение опубликовано в группе.")
    except Exception as e:
        log.exception("Could not post payout confirmation for request %s", request_id)
        await message.answer("⚠️ Выплата записана как оплаченная, но не удалось опубликовать подтверждение в группе. Проверь права бота.")
    return True


async def payout_photo_handler(message: Message, bot: Bot):
    if not message.photo:
        return
    handled = await finish_payout_confirmation(message, bot, photo_id=message.photo[-1].file_id)
    if not handled and message.chat.type == "private" and message.from_user and message.from_user.id in payout_admin_ids():
        # Фото не будет случайно привязано к чужой заявке.
        return


async def payout_hash_handler(message: Message, bot: Bot):
    if message.chat.type != "private" or not message.from_user or message.from_user.id not in payout_admin_ids():
        return
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    with db() as c:
        session = c.execute("SELECT request_id FROM payout_admin_sessions WHERE admin_id=?", (message.from_user.id,)).fetchone()
    if not session:
        return
    if not re.fullmatch(r"[a-fA-F0-9]{64}", text):
        await message.answer("❌ Это не похоже на хеш транзакции TRON. Пришлите 64 символа hexadecimal-хеша или фото подтверждения.")
        return
    await finish_payout_confirmation(message, bot, tx_hash=text.lower())

async def monitor_loop(bot: Bot):
    # При первом запуске для каждого кошелька фиксируем последнюю известную транзакцию,
    # но не импортируем и не рассылаем старую историю. Дальше обрабатываем только то,
    # что появилось выше сохранённой контрольной транзакции.
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS wallet_monitor_state (
            wallet_id INTEGER PRIMARY KEY,
            last_txid TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(wallet_id) REFERENCES wallets(id)
        )""")
    await asyncio.sleep(3)
    while True:
        rows = wallets()
        if rows:
            try:
                async with aiohttp.ClientSession() as session:
                    for wallet in rows:
                        try:
                            payload = await fetch_transfers(session, wallet["address"])
                            transfers = payload.get("data") or []
                            # API returns newest first. Keep only the configured USDT contract.
                            transfers = [item for item in transfers
                                         if (item.get("token_info") or {}).get("address", "").strip() == USDT_CONTRACT]
                            if not transfers:
                                balance = await get_usdt_balance(session, wallet["address"])
                                save_wallet_balance(wallet["id"], balance)
                                continue

                            with db() as c:
                                state = c.execute(
                                    "SELECT last_txid FROM wallet_monitor_state WHERE wallet_id=?",
                                    (wallet["id"],)
                                ).fetchone()

                            newest_txid = str(transfers[0].get("transaction_id", ""))
                            if state is None:
                                # Первый запуск/новый кошелёк: запоминаем текущую верхушку истории,
                                # не записывая старые переводы в историю бота и не отправляя уведомления.
                                with db() as c:
                                    c.execute(
                                        "INSERT OR REPLACE INTO wallet_monitor_state(wallet_id,last_txid) VALUES(?,?)",
                                        (wallet["id"], newest_txid)
                                    )
                            else:
                                last_txid = state["last_txid"]
                                new_transfers = []
                                found_cursor = False
                                for item in transfers:  # newest first
                                    if str(item.get("transaction_id", "")) == last_txid:
                                        found_cursor = True
                                        break
                                    new_transfers.append(item)

                                # Обрабатываем только новые события, от старых к новым.
                                for item in reversed(new_transfers):
                                    token = item.get("token_info") or {}
                                    txid = str(item.get("transaction_id", ""))
                                    from_addr = str(item.get("from", ""))
                                    to_addr = str(item.get("to", ""))
                                    raw = str(item.get("value", "0"))
                                    decimals = int(token.get("decimals", USDT_DECIMALS))
                                    amount = Decimal(raw) / (Decimal(10) ** decimals)
                                    ts = int(item.get("block_timestamp", 0))
                                    event_key = f"{txid}:{from_addr}:{to_addr}:{raw}:{ts}:{wallet['id']}"
                                    with db() as c:
                                        cur = c.execute(
                                            """INSERT OR IGNORE INTO transactions(wallet_id,txid,event_key,from_address,to_address,amount,block_timestamp,notified)
                                               VALUES(?,?,?,?,?,?,?,0)""",
                                            (wallet["id"], txid, event_key, from_addr, to_addr, str(amount), ts)
                                        )
                                        inserted = cur.rowcount == 1
                                        if not inserted:
                                            existing = c.execute(
                                                "SELECT notified FROM transactions WHERE event_key=?", (event_key,)
                                            ).fetchone()
                                            if existing is None or int(existing["notified"] or 0) == 1:
                                                continue

                                    incoming = to_addr.strip() == wallet["address"].strip()
                                    direction = "📥 ПОСТУПЛЕНИЕ USDT" if incoming else "📤 ИСХОДЯЩИЙ ПЕРЕВОД USDT"
                                    sign = "+" if incoming else "−"
                                    try:
                                        balance = await get_usdt_balance(session, wallet["address"])
                                        save_wallet_balance(wallet["id"], balance)
                                        balance_line = f"\n💰 Текущий баланс: {money(balance)} USDT"
                                    except Exception as e:
                                        log.warning("Balance refresh failed for %s: %s", wallet["name"], e)
                                        balance_line = "\n💰 Баланс: не удалось обновить, повторим проверку"

                                    text = (
                                        f"{direction} (TRC20)\n\n"
                                        f"👛 Кошелёк: {wallet['name']}\n"
                                        f"💵 Сумма: {sign}{money(amount)} USDT\n"
                                        f"🕒 Время: {fmt_time(ts)}\n"
                                        f"От: {from_addr}\nКому: {to_addr}\n"
                                        f"🔗 Транзакция: {explorer(txid)}"
                                        f"{balance_line}"
                                    )
                                    if wallet["group_id"] is not None:
                                        try:
                                            await bot.send_message(int(wallet["group_id"]), text, disable_web_page_preview=True)
                                            with db() as c:
                                                c.execute("UPDATE transactions SET notified=1 WHERE event_key=?", (event_key,))
                                        except Exception:
                                            log.exception("Failed to notify group for wallet %s: %s", wallet["name"], txid)
                                    else:
                                        with db() as c:
                                            c.execute("UPDATE transactions SET notified=1 WHERE event_key=?", (event_key,))

                                # Сдвигаем курсор на самую новую транзакцию после обработки.
                                # Если контрольная транзакция не попала в лимит API, всё равно
                                # двигаемся вперёд, чтобы дальнейшие циклы не дублировали уведомления.
                                with db() as c:
                                    c.execute(
                                        "INSERT INTO wallet_monitor_state(wallet_id,last_txid) VALUES(?,?) "
                                        "ON CONFLICT(wallet_id) DO UPDATE SET last_txid=excluded.last_txid",
                                        (wallet["id"], newest_txid)
                                    )

                            balance = await get_usdt_balance(session, wallet["address"])
                            save_wallet_balance(wallet["id"], balance)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            log.exception("Monitor failed for wallet %s: %s", wallet["name"], e)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("Monitor cycle failed: %s", e)
        await asyncio.sleep(POLL_SECONDS)

async def register_group_chat(chat_id: int, title: str, chat_type: str, bot_status: str, added_by: int | None = None):
    now = int(time.time())
    with db() as c:
        c.execute("""INSERT INTO bot_groups(chat_id,title,chat_type,bot_status,added_by,updated_at)
                     VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                     title=excluded.title,chat_type=excluded.chat_type,bot_status=excluded.bot_status,
                     added_by=COALESCE(excluded.added_by,bot_groups.added_by),updated_at=excluded.updated_at""",
                  (chat_id, title or str(chat_id), chat_type, bot_status, added_by, now))


async def bot_group_membership_changed(event: ChatMemberUpdated):
    chat = event.chat
    status = event.new_chat_member.status
    await register_group_chat(chat.id, chat.title or str(chat.id), chat.type,
                              status, event.from_user.id if event.from_user else None)
    log.info("Telegram group registry updated: %s (%s), bot status=%s", chat.title, chat.id, status)


async def cmd_register_group(message: Message, bot: Bot):
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Команду нужно вызвать в рабочей группе.")
        return
    bot_status = "member"
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(message.chat.id, me.id)
        bot_status = member.status
    except Exception:
        log.warning("Could not inspect bot status in group %s", message.chat.id, exc_info=True)
    await register_group_chat(message.chat.id, message.chat.title or str(message.chat.id),
                              message.chat.type, bot_status, message.from_user.id if message.from_user else None)
    await message.answer("✅ Группа зарегистрирована в USDT MONITORING. Теперь её можно выбрать в Mini App.")


def build_dispatcher(storage=None):
    dp = Dispatcher(storage=storage or MemoryStorage())
    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_open_app, Command("app"))
    dp.my_chat_member.register(bot_group_membership_changed)
    dp.message.register(cmd_register_group, Command("registergroup"))
    dp.message.register(admin_flow_handler, StateFilter(AdminFlow.add_wallet_name, AdminFlow.add_wallet_address, AdminFlow.delete_wallet_identifier, AdminFlow.expense_wallet, AdminFlow.expense_amount, AdminFlow.expense_note), F.text)
    dp.message.register(client_expense_input, StateFilter(ClientExpenseFlow.amount_note), F.text)
    dp.message.register(client_expense_photo, StateFilter(ClientExpenseFlow.photo), F.photo | F.text)
    dp.message.register(admin_menu_handler, F.text.in_({"👛 Кошельки", "💰 Балансы", "🧾 Переводы", "📊 Расходы", "➕ Добавить кошелёк", "🗑 Удалить кошелёк", "✍️ Добавить расход", "🗑 Удалить расход", "📊 Расходы групп", "🔄 Обновить балансы"}))
    dp.message.register(cmd_expense, Command("expense"))
    dp.message.register(cmd_expenses, Command("expenses"))
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_delete_expense, Command("deleteexpense"))
    dp.message.register(cmd_addwallet, Command("addwallet"))
    dp.message.register(cmd_wallets, Command("wallets"))
    dp.message.register(cmd_delwallet, Command("delwallet"))
    dp.message.register(cmd_balance, Command("balance"))
    dp.message.register(cmd_transactions, Command("transactions"))
    dp.message.register(cmd_setgroup, Command("setgroup"))
    dp.message.register(cmd_pinwallet, Command("pinwallet"))
    dp.message.register(cmd_menu, Command("menu"))
    dp.message.register(client_payout_cancel, Command("cancel"), StateFilter(ClientPayoutFlow.wallet_address, ClientPayoutFlow.amount))
    # Заявка на выплату в два шага: 1) адрес кошелька, 2) сумма и назначение.
    dp.message.register(client_payout_address, StateFilter(ClientPayoutFlow.wallet_address), F.text)
    dp.message.register(client_payout_amount, StateFilter(ClientPayoutFlow.amount), F.text)
    dp.message.register(cmd_request, Command("request"))
    dp.callback_query.register(admin_flow_callback, F.data.startswith("adminflow:"))
    dp.callback_query.register(admin_ui_callback, F.data.startswith("adminui:"))
    dp.callback_query.register(admin_wallet_delete_callback, F.data.startswith("adminwalletdel:"))
    dp.callback_query.register(client_menu_callback, F.data.startswith("clientmenu:"))
    dp.callback_query.register(payout_callback, F.data.startswith("payout:"))
    dp.callback_query.register(expenses_callback, F.data.startswith("exp:"))
    dp.callback_query.register(expenses_csv_callback, F.data.startswith("expcsv:"))
    dp.callback_query.register(expense_delete_callback, F.data.startswith("expdel:"))
    dp.callback_query.register(admin_group_expenses_callback, F.data.startswith("admingroupexp:"))
    dp.callback_query.register(expense_request_callback, F.data.startswith("expreq:"))
    dp.message.register(payout_photo_handler, F.photo)
    dp.message.register(payout_hash_handler, F.text, F.chat.type == "private")
    return dp


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан. Скопируйте .env.example в .env и укажите токен.")
    if not os.getenv("DATABASE_URL", "").strip() and not os.path.isfile(DB_PATH):
        raise RuntimeError(f"Существующая SQLite-база не найдена: {DB_PATH}. Бот отказывается создавать пустую БД. Проверь DB_PATH.")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher()
    monitor_task = asyncio.create_task(monitor_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        monitor_task.cancel()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
