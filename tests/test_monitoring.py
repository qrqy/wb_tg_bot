import asyncio
import os
import sys
import tempfile
import types
import unittest

if sys.platform == "win32":
    # The desktop sandbox blocks socketpair; these tests use only in-memory async fakes.
    class _NoSocket:
        def close(self):
            pass

    class _LocalTestLoop(asyncio.SelectorEventLoop):
        def __init__(self):
            super().__init__()
            self._selector.select = lambda timeout=None: []

        def _make_self_pipe(self):
            self._ssock = self._csock = _NoSocket()

        def _close_self_pipe(self):
            pass

        def _write_to_self(self):
            pass

    class _LocalTestPolicy(asyncio.DefaultEventLoopPolicy):
        _loop_factory = _LocalTestLoop

    asyncio.set_event_loop_policy(_LocalTestPolicy())
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "wb_tg_bot"
sys.path.insert(0, str(PACKAGE))
config = types.ModuleType("config")
config.API_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
config.WB_API = "test-wb-key"
config.interval = 60
sys.modules["config"] = config
_temp = tempfile.TemporaryDirectory()
os.environ["WB_BOT_DB"] = str(Path(_temp.name) / "bot.sqlite3")
import wb_tg_bot as app
import atexit

def _close_global_store():
    app.store.db.close()
    _temp.cleanup()

atexit.register(_close_global_store)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = app.Store(str(Path(self.temp.name) / "test.sqlite3"))

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def order(self, oid):
        return {"id": oid, "article": "SKU-1", "createdAt": "2026-11-25T10:00:00Z"}

    def test_first_seen_order_queues_once_and_survives_reopen(self):
        order = self.order(123)
        self.assertEqual(self.store.record_new_orders([order]), 1)
        self.assertEqual(self.store.record_new_orders([order]), 0)
        self.assertEqual(len(self.store.pending_events()), 1)
        self.assertIn("Новый заказ", self.store.pending_events()[0]["message"])
        path = self.store.db.execute("PRAGMA database_list").fetchone()[2]
        self.store.db.close()
        reopened = app.Store(path)
        self.assertEqual(reopened.tracked_ids(), [123])
        self.assertEqual(len(reopened.pending_events()), 1)
        self.assertEqual(reopened.record_new_orders([self.order(456)]), 1)
        self.assertEqual(len(reopened.pending_events()), 2)
        reopened.db.close()

    def test_sold_status_notifies_once_after_unnotified_transition(self):
        self.store.record_new_orders([self.order(123)])
        self.store.update_status(123, {"supplierStatus": "new", "wbStatus": "waiting"})
        self.assertEqual(len(self.store.pending_events()), 1)  # only new-order event
        self.store.update_status(123, {"supplierStatus": "complete", "wbStatus": "waiting"})
        self.assertEqual(len(self.store.pending_events()), 1)  # delivery transition is stored, not notified
        self.store.update_status(123, {"supplierStatus": "complete", "wbStatus": "sold"})
        self.assertEqual(len(self.store.pending_events()), 2)
        self.assertIn("Вручен", self.store.pending_events()[-1]["message"])
        self.store.update_status(123, {"supplierStatus": "complete", "wbStatus": "sold"})
        self.assertEqual(len(self.store.pending_events()), 2)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM status_history").fetchone()[0], 2)

    def test_refusal_statuses_share_one_notification_category(self):
        self.store.record_new_orders([self.order(123)])
        self.store.update_status(123, {"supplierStatus": "new", "wbStatus": "waiting"})
        for refusal_status in ("declined_by_client", "canceled_by_client", "defect"):
            self.store.update_status(123, {"supplierStatus": "new", "wbStatus": refusal_status})
        notifications = self.store.pending_events()
        self.assertEqual(len(notifications), 4)  # new order plus three refusal/refund notices
        self.assertTrue(all("Отказ/Возврат" in row["message"] for row in notifications[1:]))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM status_history").fetchone()[0], 3)

    def test_unselected_statuses_are_saved_without_telegram_events(self):
        self.store.record_new_orders([self.order(123)])
        self.store.update_status(123, {"supplierStatus": "new", "wbStatus": "waiting"})
        self.store.update_status(123, {"supplierStatus": "confirm", "wbStatus": "sorted"})
        self.assertEqual(len(self.store.pending_events()), 1)  # new-order notice only
        row = self.store.db.execute("SELECT supplier_status,wb_status FROM orders WHERE id=123").fetchone()
        self.assertEqual(tuple(row), ("confirm", "sorted"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM status_history").fetchone()[0], 2)

    def test_missing_status_does_not_clear_known_status(self):
        self.store.record_new_orders([self.order(123)])
        self.store.update_status(123, {"supplierStatus": "new", "wbStatus": "waiting"})
        self.store.update_status(123, {})
        row = self.store.db.execute("SELECT supplier_status,wb_status FROM orders WHERE id=123").fetchone()
        self.assertEqual(tuple(row), ("new", "waiting"))

    def test_legacy_database_migration_preserves_existing_order_and_balance(self):
        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        legacy = app.sqlite3.connect(legacy_path)
        legacy.executescript("""
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY, article TEXT, data TEXT NOT NULL,
                supplier_status TEXT, wb_status TEXT, created_at TEXT,
                new_notified INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
            );
            CREATE TABLE events (
                order_id INTEGER NOT NULL, event_key TEXT NOT NULL, message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(order_id,event_key)
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE balance (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO orders VALUES (77,'KEEP','{"id":77}','confirm','waiting','2026-01-01',1,'2026-01-01');
            INSERT INTO balance VALUES ('current','123.45');
        """)
        legacy.close()
        migrated = app.Store(str(legacy_path))
        order = migrated.db.execute("SELECT id,article,supplier_status,status_initialized FROM orders").fetchone()
        self.assertEqual(tuple(order), (77, "KEEP", "confirm", 1))
        self.assertEqual(migrated.get_balance("current"), Decimal("123.45"))
        migrated.db.close()

    def test_outbox_event_remains_after_telegram_failure_then_delivers(self):
        self.store.record_new_orders([self.order(123)])
        async def scenario():
            attempts = []
            async def send(*args, **kwargs):
                attempts.append(args)
                if len(attempts) == 1:
                    raise RuntimeError("offline")
            with patch.object(app, "store", self.store), patch.object(app.bot, "send_message", new=send):
                await app.deliver_outbox(100)
                self.assertEqual(len(self.store.pending_events()), 1)
                await app.deliver_outbox(100)
                self.assertEqual(len(self.store.pending_events()), 0)
                self.assertEqual(len(attempts), 2)
        asyncio.run(scenario())

    def test_balance_delta_format_positive_and_negative(self):
        self.assertIsNone(self.store.get_balance("current"))  # first snapshot has no previous value to notify about
        self.store.set_balance("current", Decimal("10000.00"))
        self.assertEqual(self.store.get_balance("current"), Decimal("10000.00"))
        positive = app.balance_notification("current", Decimal("10000"), Decimal("11250"))
        negative = app.balance_notification("current", Decimal("11250"), Decimal("10900"))
        self.assertIn("+1 250,00 ₽", positive)
        self.assertIn("Баланс увеличился", positive)
        self.assertIn("−350,00 ₽", negative)
        self.assertIn("Баланс уменьшился", negative)
        self.assertIsNone(app.balance_notification("current", Decimal("1"), Decimal("1")))


class ApiTests(unittest.TestCase):
    def test_new_orders_uses_required_endpoint_and_handles_empty_response(self):
        async def scenario():
            calls = []
            async def fake_request(session, method, path, **kwargs):
                calls.append((method, path))
                return {"orders": []}
            with patch.object(app, "request", new=fake_request):
                self.assertEqual(await app.fetch_new_orders(object()), [])
            self.assertEqual(calls, [("GET", "/api/v3/orders/new")])
        asyncio.run(scenario())

    def test_api_failure_can_recover_on_later_poll(self):
        async def scenario():
            answers = [app.WildberriesApiError("timeout"), {"orders": [self_order()]}]
            async def fake_request(*args, **kwargs):
                answer = answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            with patch.object(app, "request", new=fake_request):
                with self.assertRaises(app.WildberriesApiError):
                    await app.fetch_new_orders(object())
                self.assertEqual(len(await app.fetch_new_orders(object())), 1)
        asyncio.run(scenario())


def self_order():
    return {"id": 321, "article": "SKU"}


if __name__ == "__main__":
    unittest.main()


