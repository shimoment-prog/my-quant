"""Exercise live order recovery using a local exchange double."""

import json
import os
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.engine import KELTNER_STRATEGY_ID
from app.paper_trading.backend.live import LiveService
from app.paper_trading.backend.wecom import WeComError


SYMBOL = "ETHUSDT"
CONFIG = {"margin": 100, "leverage": 5, "slippage_bps": 20, "max_loss": 100, "signal_ttl_seconds": 360}
CONTRACT = {
    "status": "TRADING",
    "marginAsset": "USDT",
    "contractType": "PERPETUAL",
    "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
        {"filterType": "MIN_NOTIONAL", "notional": "5"},
    ],
}


def mark_history(symbol, start, end, high="100", low="100"):
    return [[stamp, "100", high, low, "100", "0", stamp + 59_999]
            for stamp in range(start // 60_000 * 60_000, end, 60_000)]


class LiveExecutionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Path(temporary.name)
        self.now = 1_800_000_001_000
        self.position_amount = "0"
        self.source_id = "paper-eth"
        self.market = Mock()
        self.market.filters.return_value = CONTRACT
        self.market.account.return_value = {
            "assets": [{"asset": "USDT", "availableBalance": "5000", "marginBalance": "5000"}],
            "positions": [],
        }
        self.market.income.return_value = []
        self.market.position.side_effect = lambda symbol: {
            "positionAmt": self.position_amount, "entryPrice": "99", "markPrice": "100",
            "liquidationPrice": "80", "unRealizedProfit": "0",
        }
        self.market.position_mode.return_value = False
        self.market.open_orders.return_value = []
        self.algos = {}
        self.market.open_algos.side_effect = lambda symbol: list(self.algos.values())
        self.market.query_algo.side_effect = lambda symbol, identifier: self.algos.get(identifier)
        self.market.protect.side_effect = self.remember_protection
        self.market.cancel_algo.side_effect = lambda symbol, identifier: self.algos.pop(identifier)
        self.market.mark_history.side_effect = mark_history
        self.market.mark.side_effect = lambda symbol: {"time": self.now, "markPrice": "100"}
        self.market.symbol_config.return_value = {
            "marginType": "ISOLATED", "isAutoAddMargin": False, "leverage": "5", "maxNotionalValue": "5000",
        }
        self.market.brackets.return_value = {"brackets": [{"notionalCap": "5000", "maintMarginRatio": "0.005"}]}
        self.market.query_order.return_value = None
        self.market.ioc.return_value = {"status": "EXPIRED", "executedQty": "0"}
        self.set_book("99.00")
        self.paper = Mock()
        self.paper._get.return_value = SimpleNamespace(
            lock=threading.RLock(),
            task={"name": "ETH", "symbol": SYMBOL, "interval": "1h", "status": "running",
                  "config": {"strategy": {"id": KELTNER_STRATEGY_ID}}},
        )
        environment = patch.dict(os.environ, {"QUANT_LIVE_ENV": "demo", "QUANT_LIVE_API_KEY": "",
                                              "QUANT_LIVE_API_SECRET": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.open_service()
        self.addCleanup(self.close_service)
        self.service.set_limits({"max_notional": 10_000, "daily_loss": 500})
        self.task_id = self.service.create({"source_task_id": self.source_id, **CONFIG})["id"]
        self.service.task_action(self.task_id, "start")
        self.signal()

    def open_service(self):
        self.service = LiveService(self.runtime, self.paper, exchange=self.market, clock=lambda: self.now)

    def close_service(self):
        if self.service:
            self.service.close()
            self.service = None

    def set_book(self, ask, bid="98.99"):
        self.market.book.side_effect = lambda symbol: {"T": self.now, "asks": [[ask, "10"]], "bids": [[bid, "10"]]}

    def signal(self, side="long"):
        task = self.service.tasks[self.task_id]
        stop, target = (95, 105) if side == "long" else (105, 95)
        task["signal"] = {
            "side": side, "close_ms": self.now - 1000, "reference": 100, "stop": stop, "target": target,
            "status": "waiting", "attempt": 0, "config": CONFIG.copy(), "expiry_ms": self.now + 350_000,
        }
        self.service._save(task)

    def tick(self):
        # Signal fixtures isolate execution and persistence from indicator warmup.
        with patch.object(self.service, "_load_signals", return_value=True):
            self.service.tick()

    def remember_protection(self, symbol, side, quantity, trigger, kind, identifier, *, working_type):
        record = {"clientAlgoId": identifier, "algoStatus": "NEW", "side": side, "orderType": kind,
                  "workingType": working_type, "closePosition": True, "triggerPrice": str(trigger)}
        self.algos[identifier] = record
        return record

    def connection_events(self):
        return self.service.db.execute(
            "SELECT message, delivery FROM events WHERE task_id IS NULL AND type LIKE 'connection%' ORDER BY id"
        ).fetchall()

    def connection_levels(self):
        return [json.loads(row[0])["severity"] for row in self.service.db.execute(
            "SELECT data FROM events WHERE type='connection' AND delivery='pending' ORDER BY id")]

    def open_protected_trade(self):
        def fill(*args):
            self.position_amount = "0.25"
            return {"status": "FILLED", "executedQty": "0.25", "avgPrice": "99.00",
                    "orderId": 44, "updateTime": self.now}

        self.market.ioc.side_effect = fill
        self.tick()
        self.market.account.return_value["positions"] = [{"symbol": SYMBOL, "notional": "25"}]
        self.tick()
        task = self.service.tasks[self.task_id]
        self.assertTrue(task["trade"]["protection_pair_active"])
        return task

    def test_protected_connection_thresholds_and_recovery_across_restart(self):
        self.open_protected_trade()
        diagnostics = {"environment": "demo", "method": "GET", "endpoint": "/fapi/v3/account",
                       "elapsed_ms": 556, "error_type": "connection_reset"}
        self.market.account.side_effect = ExchangeError("币安请求失败", diagnostics=diagnostics)
        start = self.now
        for offset, levels in [
            (0, []), (30_000, []), (60_000, []), (89_999, []), (90_000, ["warning"]), (119_999, ["warning"]),
            (120_000, ["warning", "critical"]), (240_000, ["warning", "critical"]),
        ]:
            self.now = start + offset
            self.tick()
            self.assertEqual(self.connection_levels(), levels)
        events = [event["data"] for event in self.service.detail(self.task_id)["events"]
                  if event["type"] == "connection"]
        self.assertEqual([event["elapsed_seconds"] for event in events], [120, 90, 0])
        self.assertTrue(all(event["diagnostics"] == diagnostics for event in events))
        self.assertTrue(all(event["started_ms"] == start for event in events))
        self.close_service()
        self.open_service()
        self.tick()
        self.market.account.side_effect = None
        self.now += 1000
        self.tick()
        self.tick()
        self.assertEqual(self.connection_levels(), ["warning", "critical", "recovered"])
        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.protect.call_count, 2)

    def test_brief_protected_outages_stay_local_and_reset_the_timer(self):
        self.open_protected_trade()
        for _ in range(2):
            self.market.open_algos.side_effect = ExchangeError("币安请求失败")
            self.tick()
            self.now += 25_000
            self.market.open_algos.side_effect = lambda symbol: list(self.algos.values())
            self.tick()
            self.now += 10_000
        self.assertEqual(len(self.connection_events()), 4)
        self.assertEqual(self.connection_levels(), [])

    def test_missing_target_escalates_immediately_even_if_stop_still_exists(self):
        task = self.open_protected_trade()
        self.market.account.side_effect = ExchangeError("币安请求失败")
        self.tick()
        self.now += 90_000
        self.tick()
        self.assertEqual(self.connection_levels(), ["warning"])
        self.algos.pop(task["trade"]["target_id"])
        self.market.query_algo.side_effect = ExchangeError("无法核对止盈")
        self.now += 1000
        self.tick()
        self.assertTrue(task["position"]["protected"])
        self.assertFalse(task["trade"]["protection_pair_active"])
        self.assertEqual(self.connection_levels(), ["warning", "critical"])
        self.now += 120_000
        self.tick()
        self.assertEqual(self.connection_levels(), ["warning", "critical"])

    def test_pending_close_and_unowned_exposure_override_protected_delay(self):
        task = self.open_protected_trade()
        trade = task["trade"]
        self.market.position.side_effect = ExchangeError("币安请求失败")
        trade["manual_close"] = {"id": "awaiting"}
        self.tick()
        self.assertEqual(self.connection_levels(), ["critical"])
        del trade["manual_close"]
        trade["emergency_id"] = "emergency"
        self.assertEqual(self.service._connection_alert_delay([task])[0], 0)
        del trade["emergency_id"]
        self.service.account_positions[(SYMBOL, "SHORT")] = Decimal(123)
        self.assertEqual(self.service._connection_alert_delay([task])[0], 0)
        self.service.account_positions.clear()
        self.service.last_open_order_margin = Decimal(1)
        self.assertEqual(self.service._connection_alert_delay([task])[0], 0)

    def test_recovery_replaces_failed_notification_retry_for_same_outage_only(self):
        self.service.tasks[self.task_id]["signal"] = None
        self.tick()
        self.service.wecom_webhook = "test"
        self.market.account.side_effect = ExchangeError("币安请求失败")
        self.tick()
        self.now += 90_000
        self.tick()
        self.now += 30_000
        self.tick()
        self.assertEqual(self.connection_levels(), ["warning", "critical"])
        self.market.account.side_effect = None
        self.tick()
        with patch("app.paper_trading.backend.live.send_message",
                   side_effect=[WeComError("fixture"), WeComError("fixture"), None]) as send, patch.object(
                self.service.draining, "wait", side_effect=lambda _: self.service.draining.set()):
            self.service._deliver()
        self.assertEqual([call.args[1][0] for call in send.call_args_list], ["🟠", "🔴", "🟢"])
        self.assertEqual([row["delivery"] for row in self.connection_events()],
                         [None, "superseded", "superseded", "sent"])

    def test_signed_account_read_updates_api_badge_and_short_flat_outage_stays_local(self):
        task = self.service.tasks[self.task_id]
        task["signal"] = None
        self.assertEqual(self.service.snapshot()["api_connection"]["status"], "unchecked")
        self.tick()
        state = self.service.snapshot()
        self.assertEqual(state["api_connection"]["status"], "available")
        self.assertEqual(state["api_connection"]["checked_ms"], self.now)
        self.assertEqual(state["last_reconciled_ms"], self.now)
        self.assertEqual(state["account"]["equity"], 5000)
        self.market.account.assert_called_once_with()

        self.now += 3000
        self.market.account.side_effect = ExchangeError("币安请求失败")
        self.tick()
        state = self.service.snapshot()
        self.assertFalse(state["connected"])
        self.assertEqual(state["message"], "币安请求失败")
        self.assertEqual(state["last_reconciled_ms"], self.now - 3000)
        self.assertEqual(state["account"]["equity"], 5000)
        self.assertEqual(state["tasks"][0]["status"], "recovering")
        self.assertTrue(self.connection_events())
        self.assertTrue(all(event["delivery"] is None for event in self.connection_events()))

        self.now += 80_000
        self.market.account.side_effect = None
        self.tick()
        self.assertTrue(self.service.snapshot()["connected"])
        self.assertEqual(task["status"], "running")
        self.assertTrue(all(event["delivery"] is None for event in self.connection_events()))

    def test_overview_and_detail_are_available_while_exchange_holds_execution_lock(self):
        self.service.tasks[self.task_id]["signal"] = None
        self.tick()
        previous_time = self.now
        self.now += 3000
        entered = threading.Event()
        release = threading.Event()
        read_finished = threading.Event()
        observed = []

        def slow_account():
            entered.set()
            release.wait(3)
            return self.market.account.return_value

        def read_views():
            try:
                observed.extend((self.service.snapshot(), self.service.detail(self.task_id)))
            finally:
                read_finished.set()

        self.market.account.side_effect = slow_account
        worker = threading.Thread(target=self.tick)
        reader = threading.Thread(target=read_views)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            reader.start()
            self.assertTrue(read_finished.wait(1), "page is waiting for Binance")
            overview, detail = observed
            self.assertTrue(overview["reconciling"])
            self.assertEqual(overview["last_reconciled_ms"], previous_time)
            self.assertEqual(overview["account"]["equity"], 5000)
            self.assertEqual(detail["task"]["id"], self.task_id)
        finally:
            release.set()
            worker.join(2)
            if reader.ident is not None:
                reader.join(2)
        self.assertEqual(self.service.snapshot()["last_reconciled_ms"], self.now)

    def test_shutdown_deadline_does_not_wait_for_exchange_lock_or_close_its_database(self):
        entered = threading.Event()
        release = threading.Event()

        def hold_execution_lock():
            with self.service.lock:
                entered.set()
                release.wait(3)

        worker = threading.Thread(target=hold_execution_lock)
        self.service.worker = worker
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertFalse(self.service.close(deadline=time.monotonic() + .05))
            self.assertTrue(self.service.snapshot()["shutting_down"])
            self.assertTrue(worker.is_alive())
            self.assertEqual(self.service.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        finally:
            release.set()
            worker.join(2)

    def test_restart_reconciles_before_entry_and_presend_cancel_leaves_no_order(self):
        self.close_service()
        self.open_service()
        self.tick()
        self.market.ioc.assert_not_called()
        self.market.ioc.side_effect = ExchangeRequestCancelled()
        self.set_book("99.00")
        self.tick()
        self.market.ioc.assert_called_once()
        detail = self.service.detail(self.task_id)
        self.assertFalse(detail["task"]["has_pending_order"])
        self.assertEqual(detail["task"]["signal"]["attempt"], 0)

    def test_sustained_flat_outage_queues_one_alert_and_one_recovery(self):
        self.service.tasks[self.task_id]["signal"] = None
        self.tick()
        self.now += 3000
        self.market.account.side_effect = ExchangeError("币安请求失败")
        self.tick()
        self.now += 89_999
        self.tick()
        self.assertTrue(all(event["delivery"] is None for event in self.connection_events()))

        self.now += 1
        self.tick()
        self.now += 3000
        self.tick()
        pending = [event["message"] for event in self.connection_events() if event["delivery"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertIn("连接异常", pending[0])

        self.now += 3000
        self.market.account.side_effect = None
        self.tick()
        pending = [event["message"] for event in self.connection_events() if event["delivery"] == "pending"]
        self.assertEqual(len(pending), 2)
        self.assertIn("连接已恢复", pending[-1])

    def test_connection_outage_with_managed_order_is_reported_immediately(self):
        self.service.tasks[self.task_id]["signal"] = None
        self.tick()
        task = self.service.tasks[self.task_id]
        task["order"] = {"id": "qe-pending"}
        self.now += 3000
        self.market.position.side_effect = ExchangeError("币安请求失败")
        self.tick()

        pending = [event["message"] for event in self.connection_events() if event["delivery"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertIn("连接异常", pending[0])
        self.assertFalse(self.service.snapshot()["connected"])
        self.assertEqual(task["status"], "recovering")

    def test_recovery_invalidates_signal_that_reached_original_exit(self):
        for high, low in [("105", "99"), ("101", "95")]:
            with self.subTest(high=high, low=low):
                self.signal()
                self.close_service()
                self.open_service()
                self.now += 30_000
                self.market.mark_history.side_effect = lambda *args: mark_history(*args, high=high, low=low)
                self.tick()
                detail = self.service.detail(self.task_id)
                self.assertIsNone(detail["task"]["signal"])
                self.assertEqual(detail["events"][0]["type"], "signal_closed")
        self.market.ioc.assert_not_called()

    def test_only_original_price_or_better_uses_ioc_for_either_side(self):
        cases = (
            ("long", ("100.01", "100.00"), ("99.95", "99.94"), "BUY", "100"),
            ("short", ("100.00", "99.99"), ("100.06", "100.05"), "SELL", "100"),
        )
        for side, worse, better, expected_side, expected_limit in cases:
            with self.subTest(side=side):
                self.signal(side)
                self.market.ioc.reset_mock()
                self.set_book(*worse)
                self.tick()
                self.assertEqual(self.service.detail(self.task_id)["task"]["status"], "waiting")
                self.market.ioc.assert_not_called()

                self.set_book(*better)
                self.tick()
                self.market.ioc.assert_called_once()
                symbol, actual_side, quantity, limit, identifier = self.market.ioc.call_args.args
                self.assertEqual((symbol, actual_side, limit), (SYMBOL, expected_side, Decimal(expected_limit)))
                self.assertGreater(quantity, 0)
                self.assertTrue(identifier.startswith("qe"))

    def test_entry_tolerance_and_book_slippage_use_the_stricter_limit(self):
        for side, bps, slip, ask, bid, expected in (
            ("long", 4, 1, "100.04", "100.03", "100.04"),
            ("short", 4, 1, "99.97", "99.96", "99.96"),
            ("long", 4, 1, "100.01", "100.00", "100.02"),
            ("short", 4, 1, "100.01", "100.00", "99.99"),
            ("long", 3.5, 20, "100.03", "100.02", "100.03"),
            ("short", 3.5, 20, "99.98", "99.97", "99.97"),
        ):
            with self.subTest(side=side, bps=bps, ask=ask):
                self.signal(side)
                self.market.ioc.reset_mock()
                signal = self.service.tasks[self.task_id]["signal"]
                signal["config"].update(entry_tolerance_bps=bps, slippage_bps=slip)
                self.set_book("100.05", "99.95")
                self.tick()
                self.market.ioc.assert_not_called()
                first = next(e["data"] for e in self.service.detail(self.task_id)["events"]
                             if e["type"] == "entry_quote")
                self.assertFalse(first["price_ok"])
                self.assertEqual(first["adverse_bps"], 5)
                self.set_book(ask, bid)
                self.tick()
                self.market.ioc.assert_called_once()
                self.assertEqual(self.market.ioc.call_args.args[3], Decimal(expected))
                submit = next(e["data"] for e in self.service.detail(self.task_id)["events"]
                              if e["type"] == "entry_submit")
                self.assertEqual(Decimal(submit["limit_price"]), Decimal(expected))
                self.assertEqual(submit["entry_tolerance_bps"], bps)
                self.assertEqual(signal["reference"], 100)

    def test_edit_and_restart_keep_legacy_waiting_signal_strict(self):
        self.set_book("100.01", "100.00")
        self.tick()
        self.service.configure(self.task_id, {"entry_tolerance_bps": 4})
        self.close_service()
        self.open_service()
        self.tick()
        self.tick()
        self.market.ioc.assert_not_called()
        task = self.service.detail(self.task_id)["task"]
        self.assertEqual(task["config"]["entry_tolerance_bps"], 4)
        self.assertEqual(task["signal"]["config"].get("entry_tolerance_bps", 0), 0)
        self.assertEqual(task["status"], "waiting")

    def test_tolerance_does_not_bypass_depth_or_loss_limits(self):
        signal = self.service.tasks[self.task_id]["signal"]
        signal["config"].update(entry_tolerance_bps=4, max_loss=1)
        self.market.book.side_effect = lambda symbol: {
            "T": self.now, "asks": [["100.04", "1"], ["100.05", "10"]]}
        self.tick()
        self.assertEqual(self.service.tasks[self.task_id]["status"], "waiting")
        self.set_book("100.04")
        self.tick()
        self.market.ioc.assert_not_called()
        self.assertIsNone(self.service.tasks[self.task_id]["signal"])
        self.assertIn("单笔计划亏损", self.service.detail(self.task_id)["events"][0]["message"])

    def test_ambiguous_entry_is_persisted_and_then_protected_once(self):
        def interrupted_submit(*args):
            self.position_amount = "0.25"
            raise ExchangeError("本地测试的响应丢失", uncertain=True)

        self.market.ioc.side_effect = interrupted_submit
        self.tick()
        entry_client_id = self.market.ioc.call_args.args[-1]
        self.assertEqual(self.service.tasks[self.task_id]["order"]["id"], entry_client_id)
        self.assertEqual(self.service.tasks[self.task_id]["order"]["target_working_type"], "CONTRACT_PRICE")
        self.close_service()
        self.open_service()

        self.market.query_order.return_value = {
            "status": "EXPIRED", "executedQty": "0.25", "avgPrice": "99.00",
            "orderId": 43, "updateTime": self.now,
        }
        self.tick()
        self.market.query_order.assert_called_once_with(SYMBOL, entry_client_id)
        self.market.ioc.assert_called_once()
        detail = self.service.detail(self.task_id)
        trade, = detail["trades"]
        self.assertEqual((trade["quantity"], trade["entry_fill"]), (0.25, 99))
        self.assertEqual((trade["stop"], trade["target"]), (95, 105))
        self.assertEqual(trade["target_working_type"], "CONTRACT_PRICE")
        self.assertEqual(self.algos[trade["target_id"]]["workingType"], "CONTRACT_PRICE")
        self.assertEqual(self.algos[trade["stop_id"]]["workingType"], "MARK_PRICE")
        self.assertEqual([call.args[4] for call in self.market.protect.call_args_list],
                         ["STOP_MARKET", "TAKE_PROFIT_MARKET"])

        self.tick()
        self.assertTrue(self.service.detail(self.task_id)["task"]["position"]["protected"])
        self.assertEqual(self.market.protect.call_count, 2)
        self.market.ioc.assert_called_once()

    def test_existing_mark_price_pair_is_not_replaced_on_restart(self):
        task = self.open_protected_trade()
        trade = task["trade"]
        trade.pop("target_working_type")
        self.algos[trade["target_id"]]["workingType"] = "MARK_PRICE"
        self.service._save(task)
        self.close_service()
        self.open_service()
        self.now += 90_000
        self.tick()
        detail = self.service.detail(self.task_id)
        self.assertTrue(detail["trades"][0]["protection_pair_active"])
        self.assertEqual(detail["task"]["position"]["target_working_type"], "MARK_PRICE")
        self.assertEqual(detail["task"]["status"], "running")
        self.assertEqual(self.market.protect.call_count, 2)
        self.market.cancel_algo.assert_not_called()
        self.market.reduce_market.assert_not_called()

    def test_legacy_pending_ioc_retains_mark_target_after_restart(self):
        self.market.ioc.side_effect = ExchangeError("响应丢失", uncertain=True)
        self.tick()
        task = self.service.tasks[self.task_id]
        task["order"].pop("target_working_type")
        self.service._save(task)
        self.close_service()
        self.open_service()
        self.position_amount = "0.25"
        self.market.query_order.return_value = {
            "status": "FILLED", "executedQty": "0.25", "avgPrice": "99", "orderId": 43, "updateTime": self.now,
        }
        self.tick()
        self.assertEqual([call.kwargs["working_type"] for call in self.market.protect.call_args_list],
                         ["MARK_PRICE", "MARK_PRICE"])
        self.assertTrue(self.service.tasks[self.task_id]["trade"]["protection_pair_active"])
        self.market.ioc.assert_called_once()

    def test_wrong_trigger_source_blocks_without_replacing_protection(self):
        trade = self.open_protected_trade()["trade"]
        target = self.algos[trade["target_id"]]
        stop = self.algos[trade["stop_id"]]
        self.assertFalse(self.service._matching_protection(
            {**stop, "workingType": "CONTRACT_PRICE"}, trade, "STOP_MARKET", trade["stop"]))
        self.assertFalse(self.service._matching_protection(
            {**target, "workingType": None}, trade, "TAKE_PROFIT_MARKET", trade["target"]))
        target["workingType"] = "MARK_PRICE"
        self.tick()
        detail = self.service.detail(self.task_id)
        self.assertEqual(detail["task"]["status"], "blocked")
        self.assertTrue(detail["task"]["position"]["protected"])
        self.assertFalse(detail["task"]["position"]["protection_pair_active"])
        self.assertEqual(self.market.protect.call_count, 2)
        self.market.cancel_algo.assert_not_called()

    def test_exit_reconciliation_clears_protection_and_books_once(self):
        def filled_entry(*args):
            self.position_amount = "0.25"
            return {"status": "EXPIRED", "executedQty": "0.25", "avgPrice": "99.00",
                    "orderId": 44, "updateTime": self.now}

        def protect_stop_only(symbol, side, quantity, trigger, kind, identifier, *, working_type):
            if kind == "TAKE_PROFIT_MARKET":
                raise ExchangeError("止盈提交失败")
            return self.remember_protection(symbol, side, quantity, trigger, kind, identifier, working_type=working_type)

        def pending_notifications():
            return [row["type"] for row in self.service.db.execute(
                "SELECT type FROM events WHERE task_id=? AND delivery='pending' ORDER BY id", (self.task_id,)
            )]

        self.market.ioc.side_effect = filled_entry
        self.market.protect.side_effect = protect_stop_only
        entry_time = self.now
        self.tick()
        self.assertEqual(pending_notifications(), ["entry_filled", "protection_failed"])

        self.service.configure(self.task_id, {"margin": 150})
        self.market.protect.side_effect = self.remember_protection
        self.tick()
        self.close_service()
        self.open_service()
        self.tick()
        confirmed_notifications = ["entry_filled", "protection_failed", "protection_confirmed"]
        self.assertEqual(pending_notifications(), confirmed_notifications)

        _, target = self.algos
        self.algos.pop(target)
        self.position_amount = "0"
        self.now += 60_000
        self.market.trades.return_value = []
        self.tick()
        self.tick()
        self.assertEqual(pending_notifications(), confirmed_notifications)

        self.market.trades.return_value = [
            {"orderId": 44, "time": entry_time, "side": "BUY", "qty": "0.25",
             "price": "99", "realizedPnl": "0", "commission": "0.10", "commissionAsset": "USDT"},
            {"orderId": 45, "time": self.now, "side": "SELL", "qty": "0.25",
             "price": "105", "realizedPnl": "1.50", "commission": "0.10", "commissionAsset": "USDT"},
        ]
        self.market.income.return_value = [
            {"symbol": SYMBOL, "time": entry_time + 30_000, "incomeType": "FUNDING_FEE",
             "asset": "USDT", "income": "-0.02"},
        ]
        self.close_service()
        self.open_service()
        self.tick()
        self.tick()
        self.tick()

        detail = self.service.detail(self.task_id)
        trade, = detail["trades"]
        self.assertEqual((trade["status"], trade["exit_fill"], trade["net_pnl"]), ("closed", 105, 1.28))
        self.assertIsNone(detail["task"]["position"])
        self.assertEqual(sum(event["type"] == "closed" for event in detail["events"]), 1)
        self.assertEqual(pending_notifications(), [*confirmed_notifications, "closed"])
        self.market.cancel_algo.assert_called_once()
        self.market.ioc.assert_called_once()

        self.service.wecom_webhook = "fixture-webhook"
        self.market.account.reset_mock()
        self.market.account.side_effect = [
            {"assets": [{"asset": "USDT", "marginBalance": "5432.10"}]},
            {"assets": [{"asset": "USDT", "marginBalance": "5432.10"}]},
            {"assets": [{"asset": "BTC", "marginBalance": "0.01"},
                        {"asset": "USDT", "marginBalance": "5432.10", "availableBalance": "3210"}]},
            {"assets": [{"asset": "USDT", "marginBalance": "6789.10"}]},
        ]
        with patch(
            "app.paper_trading.backend.live.send_message",
            side_effect=[None, None, None, WeComError("fixture timeout"), None],
        ) as send, patch.object(
            self.service.draining, "wait", side_effect=lambda _: self.service.draining.set()
        ):
            self.service._deliver()
            self.assertEqual(pending_notifications(), ["closed"])
            self.service.draining.clear()
            self.now += 60_000
            self.service._deliver()
        self.assertEqual(self.market.account.call_count, 3)
        entry, alert, protection, first_close, second_close = [call.args[1] for call in send.call_args_list]
        self.assertEqual(entry.splitlines(), [
            "😊 实盘交易开仓提醒",
            "",
            "环境：币安合约测试环境",
            "任务：ETH",
            "方向：🟢 做多",
            "品种：ETHUSDT",
            "周期：1小时",
            "",
            "进场参考价：100.00",
            "实际成交均价：99.00",
            "成交数量：0.25 ETH",
            "止盈触发价：105.00 距离开仓 6.06% 预计盈利 1.50U",
            "止损触发价：95.00 距离开仓 4.04% 预计亏损 1.00U",
            "触发依据：止盈按最新成交价，止损按标记价",
            "保护单：🟡 待确认",
            "",
            "开仓保证金设置：100.00 USDT",
            "杠杆：5倍 · 逐仓",
            "开仓后账户资金总额：5,432.10 USDT",
            "成交时间：16:00:01",
        ])
        self.assertEqual(protection.splitlines(), [
            "保护单：✅ 已确认" if line == "保护单：🟡 待确认" else line for line in entry.splitlines()
        ])
        self.assertEqual(alert.splitlines()[:9], [
            "🔴 实盘交易告警 · 保护单异常",
            "",
            "环境：币安合约测试环境",
            "任务：ETH",
            "品种：ETHUSDT",
            "方向：🟢 多单",
            "",
            "情况：保护单等待币安确认",
            "处理建议：到币安核对仓位和止盈止损委托。",
        ])
        self.assertEqual(first_close, second_close)
        self.assertEqual(second_close.splitlines(), [
            "✅ 实盘交易平仓提醒",
            "",
            "环境：币安合约测试环境",
            "任务：ETH",
            "方向：🟢 多单",
            "品种：ETHUSDT",
            "",
            "开仓均价：99.00",
            "平仓均价：105.00",
            "平仓数量：0.25 ETH",
            "本单净盈亏：+1.28 USDT",
            "平仓后账户资金总额：5,432.10 USDT",
            "",
            "开仓时间：16:00:01",
            "平仓时间：16:01:01",
        ])
        self.assertEqual(pending_notifications(), [])

    def test_confirmed_notice_supersedes_only_its_undelivered_pending_notice(self):
        self.service.wecom_webhook = "fixture-webhook"
        with self.service.db:
            self.service._journal(self.task_id, "entry_filled", "开仓成交", {"trade_id": "earlier"}, True)
            self.service._journal(self.task_id, "entry_filled", "开仓成交", {"trade_id": "current"}, True)
            self.service._journal(self.task_id, "protection_confirmed", "保护单确认", {"trade_id": "current"}, True)

        with patch(
            "app.paper_trading.backend.live.send_message",
            side_effect=[WeComError("fixture timeout"), WeComError("fixture timeout"), None],
        ) as send, patch.object(self.service.draining, "wait", side_effect=lambda _: self.service.draining.set()):
            self.service._deliver()

        self.assertEqual(send.call_count, 3)
        self.assertIn("保护单：✅ 已确认", send.call_args.args[1])
        rows = self.service.db.execute("SELECT delivery FROM events WHERE delivery IS NOT NULL ORDER BY id")
        self.assertEqual([row["delivery"] for row in rows], ["pending", "superseded", "sent"])

    def test_closed_notice_still_sends_when_equity_lookup_fails(self):
        self.service.wecom_webhook = "fixture-webhook"
        self.market.account.side_effect = ExchangeError("币安请求失败")
        with self.service.db:
            self.service._journal(self.task_id, "closed", "平仓成交已核对", {
                "side": "short", "quantity": 0.25, "entry_fill": 99, "exit_fill": 100, "net_pnl": None,
                "exit_time_ms": self.now,
            }, True)

        with patch("app.paper_trading.backend.live.send_message") as send, patch.object(
            self.service.draining, "wait", side_effect=lambda _: self.service.draining.set()
        ):
            self.service._deliver()

        self.market.account.assert_called_once_with()
        send.assert_called_once()
        notice = send.call_args.args[1]
        self.assertIn("方向：🔴 空单", notice)
        self.assertIn("平仓后账户资金总额：暂不可用", notice)
        event = self.service.db.execute("SELECT delivery FROM events WHERE type='closed'").fetchone()
        self.assertEqual(event["delivery"], "sent")

    def test_missing_average_in_order_result_uses_query_before_protecting(self):
        def filled_entry(*args):
            self.position_amount = "0.25"
            return {"status": "FILLED", "executedQty": "0.25", "orderId": 44}

        self.market.ioc.side_effect = filled_entry
        self.market.query_order.return_value = {
            "status": "FILLED", "executedQty": "0.25", "cumQuote": "24.75",
            "orderId": 44, "updateTime": self.now,
        }
        self.tick()
        entry_id = self.market.ioc.call_args.args[-1]
        self.market.query_order.assert_called_once_with(SYMBOL, entry_id)
        trade, = self.service.detail(self.task_id)["trades"]
        self.assertEqual((trade["quantity"], trade["entry_fill"]), (0.25, 99))
        self.assertEqual([call.args[4] for call in self.market.protect.call_args_list],
                         ["STOP_MARKET", "TAKE_PROFIT_MARKET"])

    def test_stop_confirmation_deadline_attempts_reduction_once(self):
        def filled_entry(*args):
            self.position_amount = "0.25"
            return {"status": "FILLED", "executedQty": "0.25", "avgPrice": "99.00",
                    "orderId": 44, "updateTime": self.now}

        self.market.ioc.side_effect = filled_entry
        self.market.protect.side_effect = ExchangeError("止损提交失败")
        self.tick()
        self.market.reduce_market.assert_not_called()
        self.assertEqual(self.service.detail(self.task_id)["task"]["status"], "protecting")

        self.now += 8500
        self.tick()
        self.market.reduce_market.assert_called_once()
        symbol, side, quantity, identifier = self.market.reduce_market.call_args.args
        self.assertEqual((symbol, side, quantity), (SYMBOL, "SELL", Decimal("0.25")))
        self.assertTrue(identifier.startswith("qx"))
        self.assertEqual(self.service.detail(self.task_id)["task"]["status"], "blocked")

        self.tick()
        self.market.reduce_market.assert_called_once()
        self.market.ioc.assert_called_once()


if __name__ == "__main__":
    unittest.main()
