import asyncio
import html
import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

import aiohttp
from aiogram import Bot, Dispatcher, types
from aiogram.enums import ParseMode
from aiogram.filters import Command
from logger import log, describe_error
from helpers import log_task_end, log_token_expiry, send_fire_and_forget
from config import API_TOKEN, WB_API, interval

DB_PATH = os.getenv("WB_BOT_DB", "/data/wb_tg_bot.sqlite3")
try:
    POLL_SECONDS = max(5, int(interval or 60))
except (TypeError, ValueError):
    POLL_SECONDS = 60
BALANCE_POLL_SECONDS = 120
WB_BASE = "https://marketplace-api.wildberries.ru"
BALANCE_URL = "https://finance-api.wildberries.ru/api/v1/account/balance"


class WildberriesApiError(RuntimeError):
    """A transient or rejected response from a Wildberries API endpoint."""


EVENTS = {
    (None, "complete"): "Продавец передал заказ в доставку Wildberries",
    ("ready_for_pickup", None): "Заказ прибыл в пункт выдачи заказов (ПВЗ)",
    ("sold", None): "Покупатель забрал заказ",
    ("canceled_by_client", None): "Покупатель отказался от заказа при получении",
    ("declined_by_client", None): "Покупатель отменил заказ в первый час",
    ("defect", None): "Заказ отменён из-за брака",
    ("canceled_by_carrier", None): "Заказ отменён перевозчиком",
    (None, "cancel_carrier"): "Заказ отменён перевозчиком",
    ("canceled", None): "Заказ отменён продавцом",
    (None, "cancel"): "Заказ отменён продавцом",
}

STATUS_LABELS = {
    "new": "Новое сборочное задание",
    "confirm": "Заказ находится в сборке",
    "complete": "Продавец передал заказ в доставку Wildberries",
    "cancel": "Заказ отменён продавцом",
    "cancel_carrier": "Заказ отменён перевозчиком",
    "waiting": "Заказ подтверждён продавцом, Wildberries ещё не получил заказ",
    "sorted": "Заказ отсортирован Wildberries",
    "sold": "Покупатель забрал заказ",
    "canceled": "Заказ отменён продавцом",
    "canceled_by_client": "Покупатель отказался от заказа при получении",
    "declined_by_client": "Покупатель отменил заказ в первый час",
    "defect": "Заказ отмечен как брак",
    "ready_for_pickup": "Заказ прибыл в пункт выдачи заказов (ПВЗ)",
    "postponed_delivery": "Доставка заказа перенесена",
    "delivering_by_carrier": "Заказ передан перевозчику",
    "canceled_by_carrier": "Заказ отменён перевозчиком",
}

class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY, article TEXT, data TEXT NOT NULL,
                    supplier_status TEXT, wb_status TEXT, created_at TEXT,
                    new_notified INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    order_id INTEGER NOT NULL, event_key TEXT NOT NULL,
                    message TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(order_id, event_key)
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS balance (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS status_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
                    event_key TEXT NOT NULL, supplier_status TEXT, wb_status TEXT,
                    changed_at TEXT NOT NULL, UNIQUE(order_id,event_key)
                );
            """)
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(orders)")}
            if "status_initialized" not in columns:
                self.db.execute("ALTER TABLE orders ADD COLUMN status_initialized INTEGER NOT NULL DEFAULT 0")
                self.db.execute("UPDATE orders SET status_initialized=1 WHERE supplier_status IS NOT NULL OR wb_status IS NOT NULL")

    def initialized(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='initialized'").fetchone()
        return bool(row and row[0] == "1")

    def set_initialized(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('initialized','1')")

    def tracked_ids(self):
        return [r[0] for r in self.db.execute("SELECT id FROM orders")]

    def record_new_orders(self, orders):
        """Persist each first-seen /orders/new result and its outbox event atomically."""
        now = datetime.now(timezone.utc).isoformat()
        created = 0
        with self.db:
            for order in orders:
                if not isinstance(order, dict) or "id" not in order:
                    log.warning("Ignoring malformed item from /api/v3/orders/new: %r", order)
                    continue
                oid = int(order["id"])
                cursor = self.db.execute(
                    "INSERT OR IGNORE INTO orders(id,article,data,created_at,new_notified,updated_at,status_initialized) VALUES(?,?,?,?,1,?,0)",
                    (oid, str(order.get("article", "")), json.dumps(order, ensure_ascii=False), order.get("createdAt"), now),
                )
                if cursor.rowcount:
                    created += 1
                    message = format_order(order, "Новый FBS-заказ")
                    self.db.execute("INSERT OR IGNORE INTO events(order_id,event_key,message) VALUES(?,?,?)", (oid, "new", message))
                else:
                    self.db.execute("UPDATE orders SET article=?,data=?,updated_at=? WHERE id=?", (str(order.get("article", "")), json.dumps(order, ensure_ascii=False), now, oid))
        return created

    def update_status(self, order_id, state):
        supplier = state.get("supplierStatus")
        wb = state.get("wbStatus")
        now = datetime.now(timezone.utc).isoformat()
        with self.db:
            old = self.db.execute("SELECT * FROM orders WHERE id=?", (int(order_id),)).fetchone()
            if not old:
                return
            next_supplier = supplier if supplier is not None else old["supplier_status"]
            next_wb = wb if wb is not None else old["wb_status"]
            if not old["status_initialized"]:
                self.db.execute("UPDATE orders SET supplier_status=?,wb_status=?,status_initialized=1,updated_at=? WHERE id=?", (next_supplier, next_wb, now, int(order_id)))
                return
            if next_supplier == old["supplier_status"] and next_wb == old["wb_status"]:
                return
            changes = []
            if supplier is not None and supplier != old["supplier_status"]:
                changes.append(("supplier", old["supplier_status"], supplier))
            if wb is not None and wb != old["wb_status"]:
                changes.append(("wb", old["wb_status"], wb))
            row = self.db.execute("SELECT data FROM orders WHERE id=?", (int(order_id),)).fetchone()
            order = json.loads(row["data"])
            for field, previous, current in changes:
                event_key = f"status:{field}:{previous or 'none'}:{current}:{now}"
                label = STATUS_LABELS.get(current, f"Статус заказа изменён: {current}")
                self.db.execute("INSERT OR IGNORE INTO status_history(order_id,event_key,supplier_status,wb_status,changed_at) VALUES(?,?,?,?,?)", (int(order_id), event_key, next_supplier, next_wb, now))
                duplicate_wb_cancel = field == "wb" and (
                    (supplier == "cancel" and wb == "canceled")
                    or (supplier == "cancel_carrier" and wb == "canceled_by_carrier")
                )
                if not duplicate_wb_cancel:
                    message = format_order(order, label)
                    self.db.execute("INSERT OR IGNORE INTO events(order_id,event_key,message) VALUES(?,?,?)", (int(order_id), event_key, message))
            self.db.execute("UPDATE orders SET supplier_status=?,wb_status=?,updated_at=? WHERE id=?", (next_supplier, next_wb, now, int(order_id)))

    def upsert_order(self, order, supplier, wb, notify_new=False, initial=False):
        oid = int(order["id"])
        now = datetime.now(timezone.utc).isoformat()
        data = __import__("json").dumps(order, ensure_ascii=False)
        article = str(order.get("article", ""))
        with self.db:
            old = self.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            if old:
                supplier = supplier if supplier is not None else old["supplier_status"]
                wb = wb if wb is not None else old["wb_status"]
            self.db.execute("""INSERT INTO orders(id,article,data,supplier_status,wb_status,created_at,new_notified,updated_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET article=excluded.article,data=excluded.data,
                supplier_status=excluded.supplier_status,wb_status=excluded.wb_status,updated_at=excluded.updated_at""",
                (oid, article, data, supplier, wb, order.get("createdAt"), int(notify_new), now))
            if notify_new and (not old or not old["new_notified"]):
                text = format_order(order, "Новый FBS-заказ")
                self.db.execute("INSERT OR IGNORE INTO events(order_id,event_key,message) VALUES(?,?,?)", (oid, "new", text))
                self.db.execute("UPDATE orders SET new_notified=1 WHERE id=?", (oid,))
            if old and not initial:
                for status, key in ((wb, (wb, None)), (supplier, (None, supplier))):
                    previous = old["wb_status"] if key[0] else old["supplier_status"]
                    if status and status != previous and key in EVENTS:
                        self.db.execute("INSERT OR IGNORE INTO events(order_id,event_key,message) VALUES(?,?,?)", (oid, EVENTS[key], format_order(order, EVENTS[key])))

    def pending_events(self):
        return self.db.execute("SELECT order_id,event_key,message FROM events WHERE sent=0 ORDER BY rowid").fetchall()

    def mark_sent(self, oid, key):
        with self.db:
            self.db.execute("UPDATE events SET sent=1 WHERE order_id=? AND event_key=?", (oid, key))

    def get_balance(self, key):
        r = self.db.execute("SELECT value FROM balance WHERE key=?", (key,)).fetchone()
        try:
            return Decimal(r[0]) if r else None
        except InvalidOperation:
            return None

    def set_balance(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO balance VALUES(?,?)", (key, str(value)))

store = Store(DB_PATH)
bot = Bot(token=API_TOKEN)
dp = Dispatcher()
new_orders_task = None
status_task = None
balance_task = None
active_chat_id = None
outbox_lock = asyncio.Lock()


def key_name(key):
    return EVENTS[key]


def format_order(order, title):
    article = html.escape(str(order.get("article") or "?"))
    oid = int(order["id"])
    created = html.escape(str(order.get("createdAt") or "?"))
    price = order.get("salePrice", order.get("price"))
    amount = f"\nЦена: {int(price) / 100:.2f}" if isinstance(price, (int, float)) else ""
    return f"{title}\nАртикул: {article}\nID заказа: <code>{oid}</code>\nСоздан: {created}{amount}"


def format_money(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def balance_notification(key, previous, current):
    delta = current - previous
    if delta == 0:
        return None
    label = "Основной баланс" if key == "current" else "Доступно к выводу"
    sign = "+" if delta > 0 else "−"
    direction = "📈 Баланс увеличился." if delta > 0 else "📉 Баланс уменьшился."
    return (f"💰 Изменение баланса ({label})\nПредыдущий: {format_money(previous)} ₽\n"
            f"Текущий: {format_money(current)} ₽\nИзменение: {sign}{format_money(abs(delta))} ₽\n{direction}")


async def request(session, method, path, **kwargs):
    for attempt in range(3):
        try:
            async with session.request(method, WB_BASE + path, timeout=aiohttp.ClientTimeout(total=20), **kwargs) as resp:
                if resp.status == 429 or resp.status >= 500:
                    body = await resp.text()
                    if attempt < 2:
                        log.info("Retrying %s %s after HTTP %s (attempt %d/3)", method, path, resp.status, attempt + 1)
                        await asyncio.sleep(2 ** attempt)
                        continue
                    raise WildberriesApiError(f"WB API {resp.status}: {body[:500]}")
                if resp.status >= 400:
                    raise WildberriesApiError(f"WB API {resp.status}: {(await resp.text())[:500]}")
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if attempt == 2:
                raise WildberriesApiError(f"WB API connection failed: {exc}") from exc
            log.info("Retrying %s %s after %s (attempt %d/3)", method, path, describe_error(exc), attempt + 1)
            await asyncio.sleep(2 ** attempt)


async def fetch_new_orders(session):
    data = await request(session, "GET", "/api/v3/orders/new")
    if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
        raise WildberriesApiError("Unexpected response shape from /api/v3/orders/new")
    return data["orders"]


async def fetch_statuses(session, ids):
    result = {}
    for offset in range(0, len(ids), 1000):
        chunk = ids[offset:offset + 1000]
        if not chunk:
            continue
        data = await request(session, "POST", "/api/v3/orders/status", json={"orders": chunk})
        statuses = data if isinstance(data, list) else data.get("orders", [])
        result.update({int(item["id"]): item for item in statuses if "id" in item})
    return result


async def deliver_outbox(chat_id):
    async with outbox_lock:
        for row in store.pending_events():
            try:
                await bot.send_message(chat_id, row["message"], parse_mode=ParseMode.HTML)
            except Exception as exc:
                log.warning("Telegram delivery failed for order %s; event stays queued: %s", row["order_id"], describe_error(exc))
                break
            store.mark_sent(row["order_id"], row["event_key"])
            log.info("Order %s: event %r sent to chat %s", row["order_id"], row["event_key"], chat_id)


async def monitor_new_orders(chat_id):
    headers = {"Authorization": WB_API}
    async with aiohttp.ClientSession(headers=headers) as session:
        while True:
            try:
                orders = await fetch_new_orders(session)
                created = store.record_new_orders(orders)
                queued = len(store.pending_events())
                await deliver_outbox(chat_id)
                log.info("New-order poll ok: %d API orders, %d newly recorded, %d events queued", len(orders), created, queued)
            except asyncio.CancelledError:
                raise
            except WildberriesApiError as exc:
                log.warning("New-order API temporarily unavailable: %s", describe_error(exc))
            except Exception:
                log.exception("Unexpected new-order monitor error")
            await asyncio.sleep(POLL_SECONDS)


async def monitor_order_statuses(chat_id):
    async with aiohttp.ClientSession(headers={"Authorization": WB_API}) as session:
        while True:
            try:
                ids = store.tracked_ids()
                states = await fetch_statuses(session, ids) if ids else {}
                for oid, state in states.items():
                    store.update_status(oid, state)
                await deliver_outbox(chat_id)
                log.info("Status poll ok: %d tracked, %d returned", len(ids), len(states))
            except asyncio.CancelledError:
                raise
            except WildberriesApiError as exc:
                log.warning("Order-status API temporarily unavailable: %s", describe_error(exc))
            except Exception:
                log.exception("Unexpected order-status monitor error")
            await asyncio.sleep(POLL_SECONDS)


async def check_api():
    async with aiohttp.ClientSession(headers={"Authorization": WB_API}) as session:
        await request(session, "GET", "/ping")


async def monitor_balance(chat_id):
    headers = {"Authorization": WB_API}
    async with aiohttp.ClientSession(headers=headers) as session:
        while True:
            try:
                async with session.get(BALANCE_URL, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        for key in ("current", "for_withdraw"):
                            value = data.get(key)
                            try:
                                current = Decimal(str(value)) if value is not None else None
                            except (InvalidOperation, ValueError):
                                log.warning("Balance API returned invalid %s value: %r", key, value)
                                continue
                            old = store.get_balance(key)
                            if current is not None and old is not None and current != old:
                                try:
                                    await bot.send_message(chat_id, balance_notification(key, old, current))
                                except Exception as exc:
                                    log.warning("Could not send balance change notification: %s", describe_error(exc))
                                    continue
                            if current is not None:
                                store.set_balance(key, current)
                    else:
                        log.warning("Balance API returned %s: %s", resp.status, (await resp.text())[:500])
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                # Do not message the chat for an individual balance API timeout.
                log.warning("Balance API temporarily unavailable: %s", describe_error(exc))
            except Exception:
                log.exception("Balance monitor stopped after an unexpected error")
                raise
            await asyncio.sleep(BALANCE_POLL_SECONDS)


@dp.message(Command("start"))
async def start_handler(message: types.Message):
    global new_orders_task, status_task, balance_task, active_chat_id
    try:
        await check_api()
    except Exception as exc:
        log.error("/start in chat %s: WB API unavailable: %s", message.chat.id, describe_error(exc))
        await message.answer(f"WB API недоступен: {html.escape(str(exc))}")
        return
    active_chat_id = message.chat.id
    started = 0
    if new_orders_task is None or new_orders_task.done():
        new_orders_task = asyncio.create_task(monitor_new_orders(message.chat.id), name=f"New-order monitoring for chat {message.chat.id}")
        new_orders_task.add_done_callback(lambda task: log_task_end(task, bot, message.chat.id))
        started += 1
    if status_task is None or status_task.done():
        status_task = asyncio.create_task(monitor_order_statuses(message.chat.id), name=f"Order-status monitoring for chat {message.chat.id}")
        status_task.add_done_callback(lambda task: log_task_end(task, bot, message.chat.id))
        started += 1
    if balance_task is None or balance_task.done():
        balance_task = asyncio.create_task(monitor_balance(message.chat.id), name=f"Balance monitoring for chat {message.chat.id}")
        balance_task.add_done_callback(lambda task: log_task_end(task, bot, message.chat.id))
        started += 1
    if started:
        log.info("/start in chat %s: %d tasks started", message.chat.id, started)
    else:
        log.info("/start in chat %s: monitoring already running", message.chat.id)
    await message.answer("Мониторинг новых FBS-заказов, статусов и баланса запущен. Новые заказы определяются по /api/v3/orders/new.")


@dp.message(Command("stop"))
async def stop_handler(message: types.Message):
    global new_orders_task, status_task, balance_task, active_chat_id
    tasks = [t for t in (new_orders_task, status_task, balance_task) if t and not t.done()]
    for task in tasks:
        task.cancel(f"/stop in chat {message.chat.id}")
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    new_orders_task = status_task = balance_task = None
    active_chat_id = None
    log.info("/stop in chat %s: %d tasks cancelled", message.chat.id, len(tasks))
    await message.answer("Мониторинг остановлен." if tasks else "Мониторинг не был запущен.")


@dp.message(Command("status"))
async def status_handler(message: types.Message):
    states = [("Новые заказы", new_orders_task), ("Статусы заказов", status_task), ("Баланс", balance_task)]
    lines = [f"{name}: {'запущен' if task is not None and not task.done() else 'остановлен'}" for name, task in states]
    lines.append(f"Интервал опроса заказов: {POLL_SECONDS} сек.")
    await message.answer("\n".join(lines))


@dp.message(Command("check"))
async def check_handler(message: types.Message):
    try:
        await check_api()
        await message.answer("Подключение к WB API работает.")
    except Exception as exc:
        await message.answer(f"Ошибка WB API: {html.escape(str(exc))}")


@dp.message(Command("chatid"))
async def chatid_handler(message: types.Message):
    await message.answer(f"ID чата: <code>{message.chat.id}</code>", parse_mode=ParseMode.HTML)


@dp.message(Command("help"))
async def help_handler(message: types.Message):
    await message.answer("/start — запустить мониторинг\n/stop — остановить\n/status — показать состояние\n/check — проверить WB API\n/chatid — показать ID чата\n/help — справка")


async def main():
    log.info(
        "Config: db=%s, orders poll every %ds, balance poll every %ds; monitoring starts only after /start",
        DB_PATH, POLL_SECONDS, BALANCE_POLL_SECONDS,
    )
    log_token_expiry(WB_API)
    log.info("Store: initialized=%s, %d tracked orders, %d pending events", store.initialized(), len(store.tracked_ids()), len(store.pending_events()))
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, close_bot_session=False)
    except Exception:
        if active_chat_id is not None:
            await send_fire_and_forget(
                bot,
                active_chat_id,
                "‼️ Критическая ошибка: основной процесс бота завершается. Подробности будут в журнале.",
            )
        raise
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        log.exception("Bot crashed: %s", describe_error(exc))
        raise SystemExit(1)
