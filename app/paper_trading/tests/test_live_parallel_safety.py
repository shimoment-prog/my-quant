"""Offline regression checks for concurrent entry reads on one account."""

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.engine import KELTNER_STRATEGY_ID
from app.paper_trading.backend.live import LiveService
from app.paper_trading.tests.test_live import CONFIG, CONTRACT, SYMBOL, mark_history


class ParallelLiveSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {"QUANT_LIVE_ENV": "demo", "QUANT_LIVE_API_KEY": "",
                                      "QUANT_LIVE_API_SECRET": ""})
        env.start()
        self.addCleanup(env.stop)
        self.now = 1_800_000_001_000
        self.market = Mock()
        self.market.account.return_value = {
            "assets": [{"asset": "USDT", "availableBalance": "5000", "marginBalance": "5000"}],
            "positions": [],
        }
        self.market.income.return_value = []
        self.market.position_mode.return_value = False
        self.market.position.return_value = {"positionAmt": "0"}
        self.market.positions.return_value = {}
        self.market.open_orders.return_value = []
        self.market.open_algos.return_value = []
        self.market.filters.return_value = CONTRACT
        self.market.symbol_config.return_value = {
            "marginType": "ISOLATED", "isAutoAddMargin": False, "leverage": "5", "maxNotionalValue": "5000",
        }
        self.market.brackets.return_value = {"brackets": [{"notionalCap": "5000", "maintMarginRatio": "0.005"}]}
        self.market.mark_history.side_effect = mark_history
        self.market.mark.return_value = {"time": self.now, "markPrice": "100"}
        self.market.book.return_value = {"T": self.now, "asks": [["99.00", "10"]], "bids": [["98.99", "10"]]}
        self.market.query_order.return_value = None
        self.market.ioc.side_effect = ExchangeError("响应丢失", uncertain=True)
        self.paper = Mock()
        self.service = LiveService(Path(temporary.name), self.paper, exchange=self.market, clock=lambda: self.now,
                                   vault=Mock(supported=False))
        self.addCleanup(self.service.close)
        self.service.set_limits({"max_notional": 10_000, "daily_loss": 500})
        # Seed the same signals as the execution tests, bypassing indicator warmup only.
        signals = patch.object(self.service, "_load_signals", return_value=True)
        signals.start()
        self.addCleanup(signals.stop)

    def add_task(self, symbol=SYMBOL):
        name = f"{symbol}-{len(self.service.tasks)}"
        self.paper._get.return_value = SimpleNamespace(
            lock=threading.RLock(),
            task={"name": name, "symbol": symbol, "interval": "1h", "status": "running",
                  "config": {"strategy": {"id": KELTNER_STRATEGY_ID}}},
        )
        identifier = self.service.create({"source_task_id": name, **CONFIG})["id"]
        self.service.task_action(identifier, "start")
        task = self.service.tasks[identifier]
        task["signal"] = {
            "side": "long", "close_ms": self.now - 1000, "reference": 100, "stop": 95, "target": 105,
            "status": "waiting", "attempt": 0, "config": task["config"].copy(), "expiry_ms": self.now + 350_000,
        }
        self.service._save(task)
        return identifier

    @contextmanager
    def stalled_request(self, method="book", result=None):
        entered = threading.Event()
        release = threading.Event()

        def delayed(symbol, *args):
            if symbol == SYMBOL:
                entered.set()
                if not release.wait(5):
                    raise ExchangeError("模拟请求超时")
            if isinstance(result, Exception):
                raise result
            return result if result is not None else self.market.book.return_value

        getattr(self.market, method).side_effect = delayed
        with ThreadPoolExecutor(max_workers=2) as pool:
            tick = pool.submit(self.service.tick)
            try:
                self.assertTrue(entered.wait(2), f"{method} was never requested")
                yield pool
            finally:
                release.set()
                tick.result(timeout=3)

    def test_slow_first_symbol_does_not_delay_another_entry(self):
        self.add_task()
        self.add_task("BTCUSDT")
        submitted = threading.Event()

        def submit(symbol, *args):
            if symbol == "BTCUSDT":
                submitted.set()
            return {"status": "EXPIRED", "executedQty": "0"}

        self.market.ioc.side_effect = submit
        with self.stalled_request():
            self.assertTrue(submitted.wait(2), "BTC waited for the stalled ETH quote")
        self.assertCountEqual([call.args[0] for call in self.market.ioc.call_args_list], [SYMBOL, "BTCUSDT"])

    def test_concurrent_quotes_share_cap_even_when_fill_is_missing_from_account(self):
        self.add_task()
        self.add_task("BTCUSDT")
        self.service.set_limits({"max_notional": 500, "daily_loss": 500})
        ready = threading.Barrier(2)

        def simultaneous_book(symbol):
            ready.wait(timeout=2)
            return self.market.book.return_value

        self.market.book.side_effect = simultaneous_book
        self.market.ioc.side_effect = None
        self.market.ioc.return_value = {"status": "FILLED", "executedQty": "5", "avgPrice": "99",
                                        "orderId": 1, "updateTime": self.now}
        self.service.tick()
        self.assertFalse(ready.broken, "quotes did not overlap")
        self.market.ioc.assert_called_once()
        tasks = self.service.snapshot()["tasks"]
        self.assertEqual(sum(task["has_open_trade"] for task in tasks), 1)
        self.assertTrue(self.service.snapshot()["connected"])

    def test_unconfirmed_submission_keeps_reservation_across_ticks(self):
        self.service.set_limits({"max_notional": 500, "daily_loss": 500})
        owner = self.add_task()
        self.service.tick()
        self.market.ioc.assert_called_once()
        client_id = self.market.ioc.call_args.args[-1]
        self.assertTrue(self.service.detail(owner)["task"]["has_pending_order"])
        self.add_task("BTCUSDT")
        self.service.tick()
        self.market.query_order.assert_called_with(SYMBOL, client_id)
        self.market.ioc.assert_called_once()
        self.assertTrue(self.service.detail(owner)["task"]["has_pending_order"])

    def test_same_symbol_and_direction_only_has_one_unconfirmed_owner(self):
        self.market.position_mode.return_value = True
        first = self.add_task()
        second = self.add_task()
        self.service.tick()
        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.ioc.call_args.kwargs["position_side"], "LONG")
        self.assertTrue(self.service.detail(first)["task"]["has_pending_order"])
        self.assertFalse(self.service.detail(second)["task"]["has_pending_order"])

    def test_task_pause_while_waiting_for_quote_cancels_entry(self):
        identifier = self.add_task()
        with self.stalled_request() as pool:
            pool.submit(self.service.task_action, identifier, "pause").result(timeout=2)
        self.market.ioc.assert_not_called()
        task = self.service.detail(identifier)["task"]
        self.assertEqual(task["control"], "paused")
        self.assertIsNone(task["signal"])

    def test_account_pause_while_waiting_for_quote_cancels_entry(self):
        identifier = self.add_task()
        with self.stalled_request() as pool:
            pool.submit(self.service.account_action, "pause").result(timeout=2)
        self.market.ioc.assert_not_called()
        self.assertTrue(self.service.snapshot()["paused"])
        self.assertIsNone(self.service.detail(identifier)["task"]["signal"])

    def test_lowered_account_limit_applies_before_submission(self):
        self.add_task()
        with self.stalled_request() as pool:
            pool.submit(self.service.set_limits, {"max_notional": 499, "daily_loss": 500}).result(timeout=2)
        self.market.ioc.assert_not_called()

    def test_shutdown_while_waiting_for_quote_cancels_entry(self):
        self.add_task()
        with self.stalled_request() as pool:
            pool.submit(self.service.begin_shutdown).result(timeout=2)
        self.market.ioc.assert_not_called()

    def assert_entry_retired(self, identifier):
        task = self.service.detail(identifier)["task"]
        self.assertFalse(task["has_pending_order"])
        self.assertIsNone(task["signal"])
        self.service.tick()
        self.market.ioc.assert_called_once()
        self.market.protect.assert_not_called()

    def test_task_pause_and_resume_during_ioc_prevents_retry_of_expired_order(self):
        identifier = self.add_task()
        with self.stalled_request("ioc", {"status": "EXPIRED", "executedQty": "0"}) as pool:
            for action in ("pause", "resume"):
                pool.submit(self.service.task_action, identifier, action).result(timeout=2)
        self.assert_entry_retired(identifier)

    def test_account_pause_and_resume_during_cancelled_request_retires_signal(self):
        identifier = self.add_task()
        with self.stalled_request("ioc", ExchangeRequestCancelled()) as pool:
            for action in ("pause", "resume"):
                pool.submit(self.service.account_action, action).result(timeout=2)
        self.assert_entry_retired(identifier)

    def test_ambiguous_ioc_is_reconciled_but_not_retried_after_account_pause(self):
        identifier = self.add_task()
        with self.stalled_request("ioc", ExchangeError("响应丢失", uncertain=True)) as pool:
            for action in ("pause", "resume"):
                pool.submit(self.service.account_action, action).result(timeout=2)
        self.assertTrue(self.service.detail(identifier)["task"]["has_pending_order"])
        client_id = self.market.ioc.call_args.args[-1]
        self.market.query_order.return_value = {"status": "CANCELED", "executedQty": "0"}
        self.service.tick()
        self.market.query_order.assert_called_once_with(SYMBOL, client_id)
        self.assert_entry_retired(identifier)

    def test_pause_during_ioc_still_protects_partial_fill(self):
        identifier = self.add_task()
        self.market.query_algo.return_value = None

        def protect(symbol, side, quantity, trigger, kind, client_id, *, working_type):
            return {"clientAlgoId": client_id, "algoStatus": "NEW", "side": side, "orderType": kind,
                    "workingType": working_type, "closePosition": True, "triggerPrice": str(trigger)}

        self.market.protect.side_effect = protect
        partial = {"status": "EXPIRED", "executedQty": "0.25", "avgPrice": "99",
                   "orderId": 1, "updateTime": self.now}
        with self.stalled_request("ioc", partial) as pool:
            pool.submit(self.service.task_action, identifier, "pause").result(timeout=2)
            self.market.position.return_value = {"positionAmt": "0.25"}
        detail = self.service.detail(identifier)
        self.assertEqual(detail["task"]["control"], "paused")
        self.assertTrue(detail["trades"][0]["protection_pair_active"])
        self.assertEqual([(call.args[4], float(call.args[3])) for call in self.market.protect.call_args_list],
                         [("STOP_MARKET", 95), ("TAKE_PROFIT_MARKET", 105)])
        self.market.ioc.assert_called_once()

    def test_mark_gap_is_task_local_and_account_queries_are_shared(self):
        missing = self.add_task()
        self.add_task("BTCUSDT")
        self.market.mark_history.side_effect = lambda symbol, start, end: (
            [] if symbol == SYMBOL else mark_history(symbol, start, end))
        self.service.tick()
        self.market.account.assert_called_once()
        self.market.income.assert_called_once()
        self.market.position_mode.assert_called_once()
        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.ioc.call_args.args[0], "BTCUSDT")
        self.assertTrue(self.service.snapshot()["connected"])
        affected = self.service.detail(missing)["task"]
        self.assertIsNotNone(affected["signal"])
        self.assertEqual(affected["status"], "recovering")
        self.assertIn("标记价格", affected["message"])

    def test_two_prices_improve_in_same_round_and_share_only_new_account_reads(self):
        self.add_task()
        self.add_task("BTCUSDT")
        self.market.book.return_value["asks"][0][0] = "101"
        self.service.tick(scheduled=True)
        self.market.ioc.assert_not_called()
        self.market.reset_mock()
        self.now += 500
        self.market.book.return_value["asks"][0][0] = "99"
        self.service.tick(scheduled=True)
        self.market.account.assert_called_once()
        self.market.income.assert_called_once()
        self.market.position_mode.assert_called_once()
        for method in (self.market.position, self.market.open_orders, self.market.open_algos, self.market.ioc):
            self.assertCountEqual([call.args[0] for call in method.call_args_list], [SYMBOL, "BTCUSDT"])

    def test_failed_daily_pnl_blocks_all_new_orders(self):
        self.add_task()
        self.add_task("BTCUSDT")
        self.market.income.side_effect = ExchangeError("账户流水不可用")
        self.service.tick()
        self.market.ioc.assert_not_called()
        self.assertFalse(self.service.snapshot()["connected"])

    def test_stale_account_cannot_authorize_even_with_a_new_quote(self):
        self.add_task()
        with self.stalled_request():
            self.now += 5_001
            self.market.book.return_value["T"] = self.now
        self.market.ioc.assert_not_called()

    def test_available_balance_covers_reserved_fees_for_both_requests(self):
        self.add_task()
        self.add_task("BTCUSDT")
        self.market.account.return_value["assets"][0]["availableBalance"] = "200.75"
        self.service.tick()
        self.market.ioc.assert_called_once()

    def test_new_entry_limit_and_a_single_coordinator(self):
        for symbol in (SYMBOL, "BTCUSDT", "SOLUSDT", "XRPUSDT"):
            self.add_task(symbol)
        in_flight = threading.Barrier(4, timeout=3)
        release = threading.Event()

        def hold(*args):
            if not release.is_set():
                in_flight.wait()
                release.wait(3)
            return {"status": "EXPIRED", "executedQty": "0"}

        self.market.ioc.side_effect = hold
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.service.tick)
            try:
                in_flight.wait()
                self.service.tick()
                self.assertEqual(self.market.ioc.call_count, 3)
                self.market.account.assert_called_once()
            finally:
                release.set()
            first.result(timeout=3)
        self.assertEqual(self.market.ioc.call_count, 4)

    def test_simultaneous_cross_entries_cannot_spend_same_stress_buffer(self):
        for symbol in (SYMBOL, "BTCUSDT"):
            task = self.service.tasks[self.add_task(symbol)]
            task["config"]["margin_mode"] = "CROSSED"
            task["signal"]["config"]["margin_mode"] = "CROSSED"
        self.market.symbol_config.return_value["marginType"] = "CROSSED"
        self.market.account.return_value.update(availableBalance="5000", totalCrossWalletBalance="5050",
                                                totalCrossUnPnl="0", totalMaintMargin="5000")
        self.service.tick()
        self.market.ioc.assert_called_once()
        self.assertTrue(any(t.get("order", {}).get("cross_stress") for t in self.service.tasks.values()
                            if t.get("order")))
