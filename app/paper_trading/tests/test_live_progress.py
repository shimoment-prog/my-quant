"""Offline fault injection for the execution loop and its independent mark checks."""

from concurrent.futures import Future, ThreadPoolExecutor
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import Mock, patch

from app.paper_trading.backend import live_reads
from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live import ControlChanged
from app.paper_trading.backend.live_signals import LiveSignals
from app.paper_trading.backend.live_feed import LiveFeed
from app.paper_trading.tests import test_live as fixture
from app.paper_trading.tests.test_live_feed import Readers, SYMBOL, CLOSE
from app.paper_trading.tests.test_live_signals import CONFIG, HOUR, candle


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.LiveExecutionTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.live, self.market = self.case.service, self.case.market
        self.task = self.live.tasks[self.case.task_id]
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.entered = threading.Event()

    def hang(self, *args, **kwargs):
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("test failed to bound the wait")
        return None

    def test_stuck_account_does_not_stop_reconciliation_or_accept_late_result(self):
        self.market.account.side_effect = self.hang
        with patch.object(live_reads, "READ_SECONDS", .15):
            self.case.tick()
        self.assertTrue(self.entered.is_set())
        self.assertFalse(self.live.connected)
        self.assertFalse(self.live.reconciling.is_set())
        self.assertTrue(self.live._startup_reconciliation)
        self.market.account.side_effect = None
        self.case.tick()
        self.assertTrue(self.live.connected)
        self.market.ioc.assert_not_called()
        self.release.set()
        self.case.tick()
        self.market.ioc.assert_called_once()
        self.assertEqual(self.live.snapshot()["account"]["equity"], 5000)

    def test_stuck_position_keeps_protection_and_requires_recheck(self):
        self.case.open_protected_trade()
        previous = self.market.position.side_effect
        self.market.reset_mock()
        self.market.position.side_effect = self.hang
        with patch.object(live_reads, "READ_SECONDS", .15):
            self.case.tick()
        self.assertTrue(self.entered.is_set())
        self.assertFalse(self.live.connected)
        self.assertTrue(self.task["trade"]["protection_pair_active"])
        self.market.position.side_effect = previous
        self.case.tick()
        self.assertTrue(self.live.connected)
        for method in (self.market.protect, self.market.cancel_algo, self.market.reduce_market, self.market.ioc):
            method.assert_not_called()

    def test_repeated_protection_check_commits_only_fresh_position(self):
        self.case.open_protected_trade()
        self.case.now += 10_000
        with patch.object(self.live, "_save", wraps=self.live._save) as persist:
            self.case.tick()
            persist.assert_called_once_with(self.task)
        self.assertEqual(self.live.snapshot()["tasks"][0]["position"]["checked_ms"], self.case.now)
        self.case.algos.pop(self.task["trade"]["stop_id"])
        self.case.tick()
        self.assertFalse(self.task["trade"]["protection_pair_active"])
        self.assertFalse(self.live.snapshot()["tasks"][0]["position"]["protected"])
        self.assertEqual(self.task["status"], "blocked")
        self.assertEqual(self.market.protect.call_count, 2)

    def test_slow_restore_releases_lock_and_pause_discards_result(self):
        def restore():
            with self.live.lock:
                self.live._load_signals(self.task, {"PRICE_FILTER": {"tickSize": "0.01"}})

        with patch("app.paper_trading.backend.live.LiveSignals", side_effect=self.hang), \
                ThreadPoolExecutor(1) as pool:
            work = pool.submit(restore)
            try:
                self.assertTrue(self.entered.wait(2))
                self.assertTrue(self.live.lock.acquire(timeout=1))
                try:
                    self.live.task_action(self.task["id"], "pause")
                finally:
                    self.live.lock.release()
            finally:
                self.release.set()
            with self.assertRaises(ControlChanged):
                work.result(2)
        self.assertNotIn(self.task["id"], self.live.series)
        self.market.ioc.assert_not_called()

    def test_legacy_chart_migrates_atomically_and_only_new_bars_rewrite_it(self):
        engine = LiveSignals(CONFIG, .01)
        engine.bootstrap([candle(i) for i in range(200)], 200 * HOUR)
        original = engine.snapshot()
        self.task["checkpoint"] = original
        key = self.task["id"]
        with self.live.db:
            self.live.db.execute("UPDATE jobs SET body=? WHERE id=?", (json.dumps(self.task), key))
        self.case.close_service()
        self.case.open_service()
        live = self.case.service
        task = live.tasks[key]
        self.assertEqual(task["checkpoint"], original)
        self.assertEqual(len(live.detail(key)["bars"]), 200)
        live._save(task)
        self.assertEqual(len(live.detail(key)["bars"]), 200)
        before = live.db.total_changes
        live._save(task)
        self.assertEqual(live.db.total_changes - before, 1)
        engine.on_bar(candle(200), 201 * HOUR)
        task["checkpoint"] = engine.snapshot()
        with patch.object(live, "_journal", side_effect=sqlite3.OperationalError("rollback")):
            with self.assertRaises(sqlite3.OperationalError):
                live._save(task, ("example", "test"))
        self.assertEqual(len(live.detail(key)["bars"]), 200)
        live._save(task)
        self.case.close_service()
        self.case.open_service()
        self.assertEqual(self.case.service.tasks[key]["checkpoint"], engine.snapshot())
        self.assertEqual(len(self.case.service.detail(key)["bars"]), 201)

    def test_unconfirmed_ioc_is_queried_by_id_even_when_order_read_times_out(self):
        self.market.ioc.side_effect = ExchangeError("unknown", uncertain=True)
        self.case.tick()
        identifier = self.task["order"]["id"]
        self.market.query_order.side_effect = self.hang
        with patch.object(live_reads, "READ_SECONDS", .15):
            self.case.tick()
        self.assertEqual(identifier, self.task["order"]["id"])
        self.market.query_order.side_effect = None
        self.market.query_order.return_value = {"status": "CANCELED", "executedQty": "0"}
        self.case.tick()
        self.market.query_order.assert_called_with(SYMBOL, identifier)
        self.market.ioc.assert_called_once()

    def test_background_timeout_discards_whole_snapshot(self):
        self.task["signal"] = None
        self.case.tick()
        last = self.live.last_reconciled_ms
        never = Future()
        never.read_deadline = time.monotonic() - 1
        self.live._refresh.flat_reads["old"] = (False, (never,))
        self.case.now += 11000
        self.case.tick()
        self.assertTrue(never.cancelled())
        self.assertFalse(self.live.connected)
        self.assertEqual(self.live.last_reconciled_ms, last)
        self.assertTrue(self.live._startup_reconciliation)
        self.case.tick()
        self.assertEqual(self.live.last_reconciled_ms, self.case.now)

    def test_rest_candle_race_does_not_wait_forever(self):
        feed = LiveFeed("demo", lambda: CLOSE + 900, threading.Event(), Readers())
        with patch.object(live_reads, "READ_SECONDS", .05):
            for step in (3600000, 7200000):
                with self.assertRaises(live_reads.ReadTimeout):
                    feed.candles(SYMBOL, "1h", CLOSE - step, CLOSE, Future)

    def test_stall_blocks_entry_and_supervisor_cannot_fake_progress(self):
        self.live._last_progress = time.monotonic() - 45
        self.live.heartbeat_ms = 1234
        self.case.tick()
        self.market.ioc.assert_not_called()
        self.assertTrue(self.live.snapshot()["execution_health"]["stalled"])
        self.live._subscribe = True
        self.addCleanup(setattr, self.live, "_subscribe", False)
        with patch.object(self.live.draining, "wait", side_effect=[False, False, True]), \
                patch.object(self.live, "_log_stall") as log, \
                patch.object(self.live.feed, "validate_windows") as validate:
            self.live._supervise()
        self.assertEqual(validate.call_count, 2)
        log.assert_called_once()
        self.assertEqual(self.live.heartbeat_ms, 1234)

    def test_resuming_loop_reconciles_before_placing_any_order(self):
        self.live._last_progress = time.monotonic() - 45
        self.live._stalled.set()
        self.live.connected = True
        seen = []

        def next_round(_):
            seen.append((self.live._startup_reconciliation, self.market.ioc.call_count))
            if len(seen) == 3:
                self.live.draining.set()
            return 0

        with patch.object(self.live, "_next_delay", side_effect=next_round), \
                patch.object(self.live, "_load_signals", return_value=True):
            self.live._run()
        self.assertEqual(seen, [(True, 0), (False, 0), (False, 1)])
        self.assertFalse(self.live._execution_health()["stalled"])
        self.market.account.assert_called()
        self.market.position.assert_called()
        self.market.open_orders.assert_called()
        self.market.open_algos.assert_called()

    def test_scheduler_exception_does_not_terminate_executor(self):
        def fail(_):
            raise ValueError("simulated scheduler failure")

        with patch.object(self.live, "_next_delay", side_effect=fail), \
                patch.object(self.live, "tick", return_value=True) as tick, \
                patch.object(self.live.draining, "wait", side_effect=lambda _: self.live.draining.set()), \
                self.assertLogs("app.paper_trading.backend.live", level="ERROR"):
            self.live._run()
        tick.assert_called_once()
        self.assertTrue(self.live._startup_reconciliation)

    def test_read_timeout_does_not_detach_a_pending_write(self):
        def write(*args):
            self.hang()
            return {"status": "EXPIRED", "executedQty": "0"}
        self.market.ioc.side_effect = write
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(self.case.tick)
            try:
                self.assertTrue(self.entered.wait(2))
                self.case.tick()
                self.assertEqual(self.market.ioc.call_count, 1)
                self.assertTrue(self.live.reconciling.is_set())
                self.assertIsNotNone(self.task["order"])
            finally:
                self.release.set()
            work.result(2)
        self.market.ioc.assert_called_once()


class ReadPoolTests(unittest.TestCase):
    def test_expired_queue_does_not_dispatch_and_backlog_is_bounded(self):
        release = threading.Event()
        started = threading.Event()
        def blocked():
            started.set()
            release.wait(4)
        call = Mock()
        with live_reads.ReadPool(1, "test-read") as pool, patch.object(live_reads, "READ_SECONDS", .1):
            try:
                first = pool.submit(blocked)
                self.assertTrue(started.wait(1))
                queue = [pool.submit(call) for _ in range(15)]
                with self.assertRaises(live_reads.ReadTimeout):
                    pool.submit(call).result(.1)
                with self.assertRaises(live_reads.ReadTimeout):
                    live_reads.wait_reads(queue)
            finally:
                release.set()
            for f in [first] + queue:
                with self.assertRaises(live_reads.ReadTimeout):
                    f.result(1)
        call.assert_not_called()
