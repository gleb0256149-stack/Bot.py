"""
Telegram-бот: пополнение баланса + автоотправка Telegram Stars через Fragment API
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import sys
import uuid
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

import httpx
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import KeyboardButton, InlineKeyboardButton
from aiogram.utils.keyboard import ReplyKeyboardBuilder, InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()

# ─── Конфигурация ────────────────────────────────────────────────────────────

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "0").split(",") if x.strip()]
TON_PRICE_RUB = float(os.getenv("TON_PRICE_RUB", "200"))
STARS_PRICE_RUB = float(os.getenv("STARS_PRICE_RUB", "2.5"))
USDT_PRICE_RUB = float(os.getenv("USDT_PRICE_RUB", "95"))
TON_WALLET = os.getenv("TON_WALLET", "")
TONCENTER_API_KEY = os.getenv("TONCENTER_API_KEY", "")
SEED_PHRASE = os.getenv("SEED_PHRASE", "")
TONCONSOLE_API_KEY = os.getenv("TONCONSOLE_API_KEY", "")

CRYPTO_BOT_TOKEN = os.getenv("CRYPTO_BOT_TOKEN", "")
CRYPTO_BOT_API = "https://pay.crypt.bot/api"

YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
YOOKASSA_API_URL = "https://api.yookassa.ru/v3"

LAVA_SHOP_ID = os.getenv("LAVA_SHOP_ID", "")
LAVA_SECRET_KEY = os.getenv("LAVA_SECRET_KEY", "")
LAVA_API_URL = "https://api.lava.top/business"

PAYMENT_METHODS = {
    "ton": os.getenv("TON_ENABLED", "true").lower() == "true",
    "cryptobot": os.getenv("CRYPTOBOT_ENABLED", "false").lower() == "true",
    "yookassa": os.getenv("YOOKASSA_ENABLED", "false").lower() == "true",
    "lava": os.getenv("LAVA_ENABLED", "false").lower() == "true",
}

CONFIG_DIR = Path("config")
CONFIG_DIR.mkdir(exist_ok=True)
USERS_FILE = CONFIG_DIR / "users.json"
PENDING_FILE = CONFIG_DIR / "pending_payments.json"

# ─── Логирование ─────────────────────────────────────────────────────────────

os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler("logs/bot.log", maxBytes=5*1024*1024, backupCount=5, encoding="utf-8"),
    ],
)
logger = logging.getLogger("bot")

# ─── FSM ─────────────────────────────────────────────────────────────────────

class SendStarsStates(StatesGroup):
    waiting_recipient = State()
    waiting_amount = State()

class TopUpStates(StatesGroup):
    waiting_amount_rub = State()

router = Router()

# ─── Хранилище ───────────────────────────────────────────────────────────────

class Storage:
    def __init__(self, path: Path):
        self.path = path
        self._lock = asyncio.Lock()
        self.data = {}
        self.load()

    def load(self):
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text("utf-8"))
            except Exception:
                self.data = {}

    async def save(self):
        async with self._lock:
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), "utf-8")

class UserStore:
    def __init__(self):
        self.s = Storage(USERS_FILE)

    def bal(self, uid: int) -> float:
        return float(self.s.data.get(str(uid), {}).get("bal", 0))

    async def add(self, uid: int, amt: float):
        uid = str(uid)
        if uid not in self.s.data:
            self.s.data[uid] = {"bal": 0, "hist": []}
        self.s.data[uid]["bal"] = self.bal(int(uid)) + amt
        self.s.data[uid]["hist"].append({"t": "in", "a": amt, "ts": datetime.utcnow().isoformat()})
        await self.s.save()

    async def spend(self, uid: int, amt: float, desc: str):
        uid = str(uid)
        self.s.data[uid]["bal"] = self.bal(int(uid)) - amt
        self.s.data[uid]["hist"].append({"t": "out", "a": amt, "d": desc, "ts": datetime.utcnow().isoformat()})
        await self.s.save()

    def hist(self, uid: int) -> list:
        return self.s.data.get(str(uid), {}).get("hist", [])

users = UserStore()

class PendingStore:
    def __init__(self):
        self.s = Storage(PENDING_FILE)

    async def add(self, pid: str, uid: int, amt: float, method: str = "unknown"):
        self.s.data[pid] = {"uid": uid, "amt": amt, "method": method, "ts": datetime.utcnow().isoformat(), "st": "pending"}
        await self.s.save()

    async def paid(self, pid: str):
        if pid in self.s.data:
            self.s.data[pid]["st"] = "paid"
            await self.s.save()

    def is_paid(self, pid: str) -> bool:
        p = self.s.data.get(pid)
        return p is not None and p.get("st") == "paid"

    def get_pending(self) -> list:
        return [{"pid": pid, **data} for pid, data in self.s.data.items() if data.get("st") == "pending"]

pending = PendingStore()

# ─── Платёжки ────────────────────────────────────────────────────────────────

class CryptoBot:
    def __init__(self):
        self.tk = CRYPTO_BOT_TOKEN
        self.enabled = PAYMENT_METHODS["cryptobot"] and bool(CRYPTO_BOT_TOKEN)

    async def create_invoice(self, amt_rub: float, uid: int) -> dict:
        headers = {"Crypto-Pay-API-Token": self.tk}
        usdt_amount = round(amt_rub / USDT_PRICE_RUB, 2)
        if usdt_amount < 0.5:
            raise Exception("Мин. 0.5 USDT")
        data = {"asset": "USDT", "amount": str(usdt_amount), "description": f"Пополнение #{uid}", "hidden_message": str(uid)}
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{CRYPTO_BOT_API}/createInvoice", json=data, headers=headers)
            result = r.json()
            if result.get("ok"):
                return {"url": result["result"]["pay_url"], "iid": result["result"]["invoice_id"], "amt_rub": amt_rub}
            raise Exception(f"CryptoBot error: {result}")

    async def check_invoice(self, invoice_id: int) -> bool:
        headers = {"Crypto-Pay-API-Token": self.tk}
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(f"{CRYPTO_BOT_API}/getInvoices", params={"invoice_ids": str(invoice_id)}, headers=headers)
            result = r.json()
            if result.get("ok"):
                items = result["result"]["items"]
                return items[0]["status"] == "paid" if items else False
            return False

cb = CryptoBot()

class YooKassa:
    def __init__(self):
        self.shop_id = YOOKASSA_SHOP_ID
        self.secret_key = YOOKASSA_SECRET_KEY
        self.enabled = PAYMENT_METHODS["yookassa"] and bool(YOOKASSA_SHOP_ID)

    async def create_payment(self, amt_rub: float, uid: int) -> dict:
        if amt_rub < 1:
            raise Exception("Мин. 1₽")
        auth = httpx.BasicAuth(self.shop_id, self.secret_key)
        data = {"amount": {"value": f"{amt_rub:.2f}", "currency": "RUB"}, "confirmation": {"type": "redirect", "return_url": "https://t.me/your_bot"}, "description": f"Пополнение #{uid}", "metadata": {"user_id": str(uid)}, "capture": True}
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{YOOKASSA_API_URL}/payments", json=data, headers={"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"}, auth=auth)
            result = r.json()
            if result.get("id"):
                return {"url": result["confirmation"]["confirmation_url"], "pid": result["id"], "amt_rub": amt_rub}
            raise Exception(f"YooKassa error: {result}")

    async def check_payment(self, payment_id: str) -> bool:
        auth = httpx.BasicAuth(self.shop_id, self.secret_key)
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(f"{YOOKASSA_API_URL}/payments/{payment_id}", auth=auth)
            result = r.json()
            return result.get("status") == "succeeded" if result.get("id") else False

yk = YooKassa()

class LavaPay:
    def __init__(self):
        self.shop_id = LAVA_SHOP_ID
        self.secret_key = LAVA_SECRET_KEY
        self.enabled = PAYMENT_METHODS["lava"] and bool(LAVA_SHOP_ID)

    def _sign(self, data: dict) -> str:
        return hmac.new(self.secret_key.encode(), "&".join(f"{k}={data[k]}" for k in sorted(data.keys())).encode(), hashlib.sha256).hexdigest()

    async def create_invoice(self, amt_rub: float, uid: int) -> dict:
        if amt_rub < 50:
            raise Exception("Мин. 50₽")
        order_id = f"topup_{uid}_{int(time.time())}"
        data = {"shopId": self.shop_id, "orderId": order_id, "sum": f"{amt_rub:.2f}", "comment": f"Пополнение #{uid}"}
        data["sign"] = self._sign(data)
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{LAVA_API_URL}/invoice/create", json=data, headers={"Content-Type": "application/json"})
            result = r.json()
            if result.get("data") and result["data"].get("url"):
                return {"url": result["data"]["url"], "pid": order_id, "amt_rub": amt_rub}
            raise Exception(f"Lava error: {result}")

    async def check_invoice(self, order_id: str) -> bool:
        data = {"shopId": self.shop_id, "orderId": order_id}
        data["sign"] = self._sign(data)
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{LAVA_API_URL}/invoice/status", json=data, headers={"Content-Type": "application/json"})
            result = r.json()
            return result.get("data", {}).get("status", "").lower() in ["success", "paid", "completed"] if result.get("data") else False

lava = LavaPay()

# ─── TON проверка ────────────────────────────────────────────────────────────

class TonPaymentChecker:
    def __init__(self):
        headers = {}
        if TONCENTER_API_KEY:
            headers["X-API-Key"] = TONCENTER_API_KEY
        self.client = httpx.AsyncClient(base_url="https://toncenter.com/api/v2", timeout=30, headers=headers)
        self.enabled = PAYMENT_METHODS["ton"]

    async def get_transactions(self, limit: int = 50) -> list:
        try:
            r = await self.client.get("/getTransactions", params={"address": TON_WALLET, "limit": limit, "archival": True})
            data = r.json()
            return data.get("result", []) if data.get("ok") else []
        except Exception as e:
            logger.error(f"Failed to fetch transactions: {e}")
            return []

    async def find_payment_by_amount(self, expected_amount_ton: float, since_minutes: int = 60) -> Optional[dict]:
        transactions = await self.get_transactions(limit=50)
        cutoff_time = datetime.utcnow() - timedelta(minutes=since_minutes)
        for tx in transactions:
            tx_time = datetime.utcfromtimestamp(tx.get("utime", 0))
            if tx_time < cutoff_time:
                continue
            in_msg = tx.get("in_msg", {})
            value_ton = int(in_msg.get("value", 0)) / 1e9
            if value_ton <= 0:
                continue
            if round(value_ton, 2) == expected_amount_ton:
                return {"found": True, "tx_hash": tx.get("transaction_id", {}).get("hash", ""), "amount_ton": value_ton}
        return None

    async def close(self):
        await self.client.aclose()

ton_checker = TonPaymentChecker()

# ─── Stars (Fragment API) ────────────────────────────────────────────────────

async def send_stars(recipient: str, amount: int) -> dict:
    logger.info(f"send_stars: @{recipient}, {amount} stars")
    clean = recipient.lstrip("@").strip()

    try:
        from FragmentAPI import FragmentClient

        api_key = TONCONSOLE_API_KEY
        seed = SEED_PHRASE
        cookies = {
            "stel_ssid": os.getenv("FRAGMENT_STEL_SSID", ""),
            "stel_token": os.getenv("FRAGMENT_STEL_TOKEN", ""),
            "stel_dt": os.getenv("FRAGMENT_STEL_DT", ""),
            "stel_ton_token": os.getenv("FRAGMENT_STEL_TON_TOKEN", ""),
        }

        if not api_key:
            return {"success": False, "message": "❌ TONCONSOLE_API_KEY не задан"}
        if not seed:
            return {"success": False, "message": "❌ SEED_PHRASE не задан"}

        async with FragmentClient(seed=seed, api_key=api_key, cookies=cookies, wallet_version="V4R2") as client:
            result = await client.purchase_stars(clean, amount)
            tx_id = result.transaction_id if hasattr(result, 'transaction_id') else str(result)
            return {
                "success": True,
                "message": f"✅ Отправлено {amount} Stars для @{clean}\n🔗 TX: {tx_id}"
            }

    except ImportError:
        return {"success": False, "message": "❌ pip install fragment-api-py"}
    except Exception as e:
        logger.error(f"send_stars error: {e}")
        return {"success": False, "message": f"❌ {e}"}

# ─── Кнопки ──────────────────────────────────────────────────────────────────

def main_keyboard():
    builder = ReplyKeyboardBuilder()
    builder.add(KeyboardButton(text="⭐️ Отправить Stars"), KeyboardButton(text="💰 Баланс"))
    builder.add(KeyboardButton(text="💳 Пополнить баланс"), KeyboardButton(text="📊 История"))
    builder.adjust(2)
    return builder.as_markup(resize_keyboard=True)

def cancel_button():
    builder = InlineKeyboardBuilder()
    builder.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
    return builder.as_markup()

def get_active_methods() -> list:
    m = []
    if ton_checker.enabled: m.append("ton")
    if cb.enabled: m.append("cryptobot")
    if yk.enabled: m.append("yookassa")
    if lava.enabled: m.append("lava")
    return m

def get_method_name(method: str) -> str:
    return {"ton": "💎 TON", "cryptobot": "💎 CryptoBot", "yookassa": "💳 ЮKassa", "lava": "🔥 Lava"}.get(method, method)

# ─── Команды ─────────────────────────────────────────────────────────────────

@router.message(CommandStart())
async def cmd_start(message: types.Message):
    methods = get_active_methods()
    mt = " | ".join(get_method_name(x) for x in methods) if methods else "нет"
    await message.answer(
        f"👋 Бот для отправки Telegram Stars\n\n"
        f"Способы оплаты: {mt}\n"
        f"💎 1 TON ≈ {TON_PRICE_RUB:.0f}₽\n"
        f"💵 1 USDT ≈ {USDT_PRICE_RUB:.0f}₽\n"
        f"⭐️ 1 Star ≈ {STARS_PRICE_RUB:.2f}₽",
        reply_markup=main_keyboard()
    )

@router.message(Command("balance"))
@router.message(F.text == "💰 Баланс")
async def cmd_balance(message: types.Message):
    b = users.bal(message.from_user.id)
    s = int(b / STARS_PRICE_RUB) if STARS_PRICE_RUB > 0 else 0
    await message.answer(f"💰 Баланс: <b>{b:.2f}₽</b>\n⭐️ ~{s} Stars", parse_mode="HTML")

@router.message(Command("topup"))
@router.message(F.text == "💳 Пополнить баланс")
async def cmd_topup(message: types.Message, state: FSMContext):
    if not get_active_methods():
        return await message.answer("❌ Нет доступных способов оплаты.")
    await state.set_state(TopUpStates.waiting_amount_rub)
    await message.answer("💰 Сумма пополнения (мин. 100₽):", reply_markup=cancel_button())

@router.message(TopUpStates.waiting_amount_rub)
async def process_topup_amount(message: types.Message, state: FSMContext):
    try:
        amount = float(message.text.strip())
        if amount < 100:
            return await message.answer("⚠️ Минимум 100₽")
    except ValueError:
        return await message.answer("⚠️ Введите число:")
    await state.clear()

    builder = InlineKeyboardBuilder()
    methods = get_active_methods()
    if "cryptobot" in methods:
        builder.add(InlineKeyboardButton(text=f"💎 CryptoBot (~{amount/USDT_PRICE_RUB:.2f} USDT)", callback_data=f"pay_cb_{amount}"))
    if "yookassa" in methods:
        builder.add(InlineKeyboardButton(text=f"💳 ЮKassa ({amount:.0f}₽)", callback_data=f"pay_yk_{amount}"))
    if "lava" in methods:
        builder.add(InlineKeyboardButton(text=f"🔥 Lava ({amount:.0f}₽)", callback_data=f"pay_lava_{amount}"))
    if "ton" in methods:
        builder.add(InlineKeyboardButton(text=f"💎 TON (~{amount/TON_PRICE_RUB:.4f} TON)", callback_data=f"pay_ton_{amount}"))
    builder.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
    builder.adjust(1)
    await message.answer(f"💳 Пополнение на <b>{amount:.0f}₽</b>\nВыберите способ:", reply_markup=builder.as_markup(), parse_mode="HTML")

# ─── Колбэки ─────────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("pay_cb_"))
async def pay_cb(callback: types.CallbackQuery):
    await callback.answer()
    amount = float(callback.data.split("_")[2])
    try:
        inv = await cb.create_invoice(amount, callback.from_user.id)
        await pending.add(str(inv["iid"]), callback.from_user.id, amount, "cryptobot")
        builder = InlineKeyboardBuilder()
        builder.add(InlineKeyboardButton(text="💎 Оплатить", url=inv["url"]))
        builder.add(InlineKeyboardButton(text="🔄 Проверить", callback_data=f"check_cb_{inv['iid']}_{amount}"))
        builder.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
        builder.adjust(1)
        await callback.message.edit_text(f"💎 Счёт: <b>{amount:.0f}₽</b>", reply_markup=builder.as_markup(), parse_mode="HTML")
    except Exception as e:
        await callback.message.edit_text(f"❌ {e}")

@router.callback_query(F.data.startswith("check_cb_"))
async def check_cb(callback: types.CallbackQuery):
    await callback.answer("🔄 Проверяю...")
    _, _, iid, amount = callback.data.split("_")
    if pending.is_paid(iid):
        return await callback.message.edit_text(f"✅ <b>{float(amount):.0f}₽</b>", parse_mode="HTML")
    try:
        if await cb.check_invoice(int(iid)):
            await pending.paid(iid)
            await users.add(callback.from_user.id, float(amount))
            await callback.message.edit_text(f"✅ +<b>{float(amount):.0f}₽</b>", parse_mode="HTML")
        else:
            builder = InlineKeyboardBuilder()
            builder.add(InlineKeyboardButton(text="🔄 Ещё раз", callback_data=f"check_cb_{iid}_{amount}"))
            await callback.message.edit_text("⏳ Ждём...", reply_markup=builder.as_markup())
    except Exception as e:
        await callback.message.edit_text(f"❌ {e}")

@router.callback_query(F.data.startswith("pay_ton_"))
async def pay_ton(callback: types.CallbackQuery):
    await callback.answer()
    amount_rub = float(callback.data.split("_")[2])
    base = int(amount_rub / TON_PRICE_RUB * 100) / 100
    code = random.randint(1, 99) / 10000
    amount_ton = round(base + code, 4)
    pid = f"{amount_ton:.2f}"
    await pending.add(pid, callback.from_user.id, amount_rub, "ton")
    builder = InlineKeyboardBuilder()
    builder.add(InlineKeyboardButton(text="🔄 Проверить", callback_data=f"check_ton_{pid}_{callback.from_user.id}_{amount_rub}"))
    builder.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
    builder.adjust(1)
    await callback.message.edit_text(
        f"💎 Отправьте <b>{amount_ton:.4f} TON</b>\n\n<code>{TON_WALLET}</code>\n\n⚠️ Без комментария! Бот найдёт по сумме",
        parse_mode="HTML", reply_markup=builder.as_markup()
    )

@router.callback_query(F.data.startswith("check_ton_"))
async def check_ton(callback: types.CallbackQuery):
    await callback.answer("🔍 Ищу...")
    parts = callback.data.split("_")
    if parts[2] == "topup":
        return await callback.message.edit_text("❌ Устарело. Новый /topup")
    uid, amount_rub, amount_ton_str = parts[-2], parts[-1], parts[2]
    amount_ton = float(amount_ton_str)
    try:
        if pending.is_paid(amount_ton_str):
            return await callback.message.edit_text(f"✅ <b>{float(amount_rub):.0f}₽</b>", parse_mode="HTML")
        r = await ton_checker.find_payment_by_amount(amount_ton)
        if r:
            await pending.paid(amount_ton_str)
            await users.add(int(uid), float(amount_rub))
            await callback.message.edit_text(f"✅ +<b>{float(amount_rub):.0f}₽</b>", parse_mode="HTML")
        else:
            builder = InlineKeyboardBuilder()
            builder.add(InlineKeyboardButton(text="🔄 Ещё раз", callback_data=f"check_ton_{amount_ton_str}_{uid}_{amount_rub}"))
            await callback.message.edit_text(f"❌ Не найден: <b>{amount_ton:.2f} TON</b>", reply_markup=builder.as_markup(), parse_mode="HTML")
    except Exception as e:
        logger.error(f"TON check: {e}")

@router.callback_query(F.data == "cancel")
async def cancel(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer("Отменено")
    await state.clear()
    try:
        await callback.message.delete()
    except:
        await callback.message.edit_text("❌ Отменено")

# ─── Stars handlers ──────────────────────────────────────────────────────────

@router.message(Command("send"))
@router.message(F.text == "⭐️ Отправить Stars")
async def start_send(message: types.Message, state: FSMContext):
    await state.clear()
    await state.set_state(SendStarsStates.waiting_recipient)
    await message.answer("👤 Username получателя:", reply_markup=cancel_button())

@router.message(SendStarsStates.waiting_recipient)
async def get_recipient(message: types.Message, state: FSMContext):
    r = message.text.strip()
    if not r:
        return await message.answer("⚠️ Введи username:")
    await state.update_data(recipient=r)
    await state.set_state(SendStarsStates.waiting_amount)
    await message.answer(f"⭐️ Сколько Stars для {r}?\nМин. 50 | 1 Star = {STARS_PRICE_RUB:.2f}₽", reply_markup=cancel_button())

@router.message(SendStarsStates.waiting_amount)
async def get_amount(message: types.Message, state: FSMContext):
    data = await state.get_data()
    recipient = data.get("recipient", "")
    try:
        amount = int(message.text.strip())
    except ValueError:
        return await message.answer("⚠️ Число:")
    if amount < 50:
        return await message.answer("⚠️ Мин. 50:")

    cost = amount * STARS_PRICE_RUB
    bal = users.bal(message.from_user.id)
    if bal < cost:
        await state.clear()
        return await message.answer(f"❌ Не хватает!\nНужно: <b>{cost:.0f}₽</b>\nБаланс: <b>{bal:.0f}₽</b>", parse_mode="HTML", reply_markup=main_keyboard())

    await state.clear()
    await users.spend(message.from_user.id, cost, f"Stars @{recipient}")
    msg = await message.answer("⏳ Отправляю Stars...")
    res = await send_stars(recipient, amount)
    if res["success"]:
        await msg.edit_text(res["message"], parse_mode="HTML")
    else:
        await users.add(message.from_user.id, cost)
        await msg.edit_text(f"❌ Возврат средств\n{res['message']}")

# ─── История ─────────────────────────────────────────────────────────────────

@router.message(Command("history"))
@router.message(F.text == "📊 История")
async def cmd_history(message: types.Message):
    h = users.hist(message.from_user.id)
    if not h:
        return await message.answer("📊 Пусто")
    text = "📊 <b>Последние операции:</b>\n\n"
    for item in h[-10:]:
        e = "✅" if item["t"] == "in" else "❌"
        d = item.get("d", "Пополнение" if item["t"] == "in" else "Списание")
        text += f"{e} {item['a']:.0f}₽ — {d}\n"
    text += f"\n💰 <b>{users.bal(message.from_user.id):.2f}₽</b>"
    await message.answer(text, parse_mode="HTML")

# ─── Админка ─────────────────────────────────────────────────────────────────

@router.message(Command("admin"))
async def admin(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    ms = "\n".join(f"{'✅' if v else '❌'} {get_method_name(k)}" for k, v in PAYMENT_METHODS.items())
    builder = InlineKeyboardBuilder()
    builder.add(InlineKeyboardButton(text="⚙️ Методы", callback_data="admin_methods"))
    builder.add(InlineKeyboardButton(text="🔄 Проверить pending", callback_data="admin_pending"))
    builder.adjust(1)
    await message.answer(
        f"👑 <b>Админ</b>\n👥 {len(users.s.data)} | 💰 {sum(float(d.get('bal',0)) for d in users.s.data.values()):.2f}₽ | ⏳ {len(pending.get_pending())}\n\n{ms}",
        parse_mode="HTML", reply_markup=builder.as_markup()
    )

# ─── Запуск ──────────────────────────────────────────────────────────────────

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан")
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    logger.info("Бот запущен")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
