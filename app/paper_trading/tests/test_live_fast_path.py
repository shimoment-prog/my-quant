"""Fast entry evidence, preheat and independent audits with a fake exchange clock."""
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from app.paper_trading.backend.live_feed import LiveFeed
from app.paper_trading.backend.binance_execution import BinanceExecution
from app.paper_trading.backend.live_trade_socket import TradeSocket
from app.paper_trading.backend.live_user_feed import Changes
from app.paper_trading.tests import test_live_schedule as fixture
from app.paper_trading.tests.test_live import SYMBOL, mark_history
from app.paper_trading.tests.test_live_feed import Readers, frame


class FastPathTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixture.ScheduleTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.live, self.market, self.task = case.service, case.exchange, case.task
        self.close = case.close
        case.prepare()
        self.market.reset_mock()
        readers = Readers()
        self.feed = self.live.feed = LiveFeed("demo", self.live.clock, self.live._wake, readers)
        self.feed.sync([(SYMBOL, "1h")])
        self.public, self.stream = readers.channel("public"), readers.channel("market")

    def tick(self):
        self.live.tick(scheduled=True)

    def mark(self, second, price="100"):
        self.case.now = self.close + second * 1000 + 300
        self.assertTrue(self.stream.push(frame("mark", self.case.now, price=price)))

    def bar(self):
        self.assertTrue(self.stream.push(frame("bar", self.case.now)))
        self.assertTrue(self.public.push(frame("book", self.case.now, price="99")))

    def warm(self, *, include_first=True):
        for second in range(-360, -49):
            self.mark(second)
        with ThreadPoolExecutor(1) as pool:
            self.feed.validate_windows(pool, self.market)
        self.market.mark_history.assert_called_once_with(SYMBOL, self.close - 360000, self.close - 60000)
        self.market.mark_history.reset_mock()
        for second in range(-49, 1 if include_first else 0):
            self.mark(second)

    def test_first_valid_mark_can_arrive_just_after_the_signal(self):
        self.warm(include_first=False)
        self.case.now = self.close + 50
        self.bar()
        waiting = threading.Event()
        wait_for = self.feed._changed.wait_for
        def observed(predicate, timeout=None):
            waiting.set()
            return wait_for(predicate, timeout=timeout)
        self.feed._changed.wait_for = observed
        with ThreadPoolExecutor(1) as pool:
            run = pool.submit(self.tick)
            self.assertTrue(waiting.wait(1))
            self.mark(0)
            run.result(timeout=2)
        self.market.mark_history.assert_not_called()
        self.market.ioc.assert_called_once()

    def test_new_signal_does_not_wait_on_unpublished_partial_minute(self):
        self.warm()
        self.market.mark_history.side_effect = AssertionError("should not read open minute")
        self.assertEqual(self.feed.status()["verified_marks"], 1)
        self.bar()
        self.tick()
        self.market.mark_history.assert_not_called()
        self.market.ioc.assert_called_once()
        events = self.live.detail(self.case.identifier)["events"]
        timing = next(e["data"]["timing"] for e in events if e["type"] == "entry_submit")
        self.assertEqual((timing["mark_source"], timing["book_source"], timing["transport"]), ("WS", "WS", "REST"))
        self.assertEqual(timing["submit_ms"], self.close + 300)
        self.assertLessEqual(timing["signal_ms"], timing["risk_checked_ms"])

    def test_early_touch_before_signal_registration_is_not_lost(self):
        self.warm()
        self.mark(1, "125")
        self.mark(2)
        self.bar()
        self.tick()
        self.market.ioc.assert_not_called()
        self.assertIsNone(self.task["signal"])
        self.assertTrue(any(e["type"] == "signal_closed" for e in self.live.detail(self.case.identifier)["events"]))

    def test_gap_while_private_checks_run_stops_current_entry(self):
        self.warm()
        self.bar()
        def gap(*args):
            self.stream.disconnect()
            self.mark(1)
            return self.market.symbol_config.return_value
        self.market.symbol_config.side_effect = gap
        self.tick()
        self.market.ioc.assert_not_called()
        self.assertIsNotNone(self.task["signal"])
        self.assertIsNone(self.feed.mark_window(SYMBOL))

    def test_one_mismatched_minute_requires_rest_and_incomplete_rest_forbids_entry(self):
        self.market.mark_history.side_effect = lambda *args: mark_history(*args, high="100.01")
        self.warm()
        self.assertIsNone(self.feed.mark_window(SYMBOL))
        self.market.mark_history.side_effect = lambda *args: []
        self.bar()
        self.tick()
        self.market.mark_history.assert_called_once_with(SYMBOL, self.close, self.case.now)
        self.market.ioc.assert_not_called()

    def test_gap_and_late_duplicate_invalidate_current_window(self):
        self.warm()
        self.mark(2)
        self.assertIsNone(self.feed.mark_window(SYMBOL))
        self.stream.disconnect()
        self.warm()
        self.mark(0)
        self.assertIsNone(self.feed.mark_window(SYMBOL))

    def test_old_comparison_response_after_disconnect_cannot_reestablish_trust(self):
        for second in range(-360, -49):
            self.mark(second)
        def interrupted(*args):
            self.stream.disconnect()
            return mark_history(*args)
        self.market.mark_history.side_effect = interrupted
        with ThreadPoolExecutor(1) as pool:
            self.feed.validate_windows(pool, self.market)
        self.mark(0)
        self.assertIsNone(self.feed.mark_window(SYMBOL))

    def prepare_risk(self):
        self.live.user_feed.drain = Mock(return_value=(True, Changes()))
        self.case.now = self.close - 900
        self.tick()
        self.assertIsNotNone(self.live._refresh.risk)
        self.market.reset_mock()
        self.mark(0)
        self.bar()

    def wire_order_client(self):
        # Real transport selection and signing with offline request handlers.
        self.warm()
        self.bar()
        self.live.set_entry_transport({"environment": "demo", "mode": "auto"})
        client = BinanceExecution("test-key", "test-secret", opener=Mock())
        for name in ("account", "income", "position_mode", "positions", "open_orders", "open_algos",
                     "filters", "brackets", "symbol_config", "position", "query_order", "query_algo", "protect"):
            setattr(client, name, getattr(self.market, name))
        self.live.exchange = client
        stream = client._trade_stream = TradeSocket("demo")
        stream._socket, stream._pong = Mock(), time.monotonic()
        self.market.position.return_value = {"positionAmt": "0.25"}
        self.market.query_algo.return_value = None
        def protect(symbol, side, quantity, trigger, kind, identifier, **kwargs):
            return {"clientAlgoId": identifier, "algoStatus": "NEW", "side": side, "orderType": kind,
                    "positionSide": kwargs["position_side"], "workingType": kwargs["working_type"],
                    "closePosition": True, "triggerPrice": str(trigger)}
        self.market.protect.side_effect = protect
        return client, stream

    def test_partial_fill_on_ws_is_protected_and_timed(self):
        client, stream = self.wire_order_client()
        def receive(frame):
            payload = json.loads(frame)
            params = payload["params"]
            self.case.now += 100
            stream._receive({"id": payload["id"], "status": 200, "result": {
                "symbol": SYMBOL, "orderId": 42, "clientOrderId": params["newClientOrderId"],
                "positionSide": "LONG", "side": "BUY", "executedQty": "0.25", "avgPrice": "99",
                "status": "EXPIRED", "updateTime": self.case.now}})
        stream._socket.send.side_effect = receive
        self.tick()
        client._opener.open.assert_not_called()
        stream._socket.send.assert_called_once()
        self.assertTrue(self.task["trade"]["protection_pair_active"])
        self.assertEqual([call.kwargs["working_type"] for call in self.market.protect.call_args_list],
                         ["MARK_PRICE", "CONTRACT_PRICE"])
        self.assertEqual([call.args[4] for call in self.market.protect.call_args_list],
                         ["STOP_MARKET", "TAKE_PROFIT_MARKET"])
        events = self.live.detail(self.case.identifier)["events"]
        timing = next(e["data"]["timing"] for e in events if e["type"] == "entry_filled")
        self.assertEqual(timing["transport"], "WS")
        self.assertEqual(timing["response_ms"] - timing["submit_ms"], 100)
        self.assertNotIn("test-key", json.dumps(events))

    def test_lost_response_then_switch_queries_original_and_protects(self):
        client, stream = self.wire_order_client()
        stream._socket.send.side_effect = OSError("reset")
        self.tick()
        identifier = self.task["order"]["id"]
        self.assertTrue(self.task["order"]["budget"])
        self.live.set_entry_transport({"environment": "demo", "mode": "rest"})
        client.trade_stream(False)
        self.case.now += 1000
        self.market.query_order.return_value = {"orderId": 42, "status": "FILLED", "executedQty": "0.25",
                                               "avgPrice": "99", "positionSide": "LONG"}
        self.tick()
        self.market.query_order.assert_called_once_with(SYMBOL, identifier)
        self.assertTrue(self.task["trade"]["protection_pair_active"])
        self.assertIsNone(self.task["order"])
        client._opener.open.assert_not_called()
        stream._socket.send.assert_called_once()

    def test_switch_before_final_admission_keeps_signal_and_sends_nothing(self):
        client, stream = self.wire_order_client()
        submit = stream.submit
        def change(*args):
            self.live.set_entry_transport({"environment": "demo", "mode": "rest"})
            return submit(*args)
        stream.submit = change
        self.tick()
        stream._socket.send.assert_not_called()
        client._opener.open.assert_not_called()
        self.assertIsNone(self.task["order"])
        self.assertEqual(self.task["signal"]["attempt"], 0)

    def test_memory_reuse_needs_fresh_complete_snapshot_and_private_feed(self):
        self.prepare_risk()
        last = self.live.last_reconciled_ms
        self.tick()
        self.market.account.assert_not_called()
        self.market.income.assert_not_called()
        self.market.position_mode.assert_not_called()
        for request in (self.market.positions, self.market.open_orders, self.market.open_algos,
                        self.market.symbol_config, self.market.ioc):
            request.assert_called_once()
        self.assertEqual(self.live.last_reconciled_ms, last)

    def test_expired_risk_is_not_extended_by_reuse(self):
        self.prepare_risk()
        self.mark(1)
        self.bar()
        self.tick()
        self.market.account.assert_called_once()
        self.market.income.assert_called_once()
        self.market.ioc.assert_called_once()

    def test_private_change_forces_fresh_balance_before_send(self):
        self.prepare_risk()
        self.live.user_feed.drain.return_value = True, Changes(balance=True)
        self.market.account.return_value["assets"][0]["availableBalance"] = "0"
        self.tick()
        self.market.account.assert_called_once()
        self.market.ioc.assert_not_called()

    def test_other_exposure_requires_fresh_signed_balance(self):
        self.prepare_risk()
        self.live.account_positions[("BTCUSDT", "LONG")] = 10
        self.tick()
        self.market.account.assert_called_once()
        self.market.income.assert_not_called()
        self.market.ioc.assert_called_once()

    def test_slow_routine_calls_never_hold_the_coordinator_over_the_close(self):
        self.live.started = True  # injected client prevents sockets and the worker is not started
        self.live._refresh.audited.clear()
        self.live._refresh.balance_ms = None
        self.case.now = self.close - 2000
        release, acct, audit = threading.Event(), threading.Event(), threading.Event()
        def slow(request, start):
            def respond(*args):
                if not start.is_set():
                    start.set()
                    if not release.wait(4):
                        raise TimeoutError("stuck background request")
                return request.return_value
            request.side_effect = respond
        slow(self.market.account, acct)
        slow(self.market.positions, audit)
        with ThreadPoolExecutor(1) as pool:
            try:
                pool.submit(self.tick).result(1)
                self.assertTrue(acct.wait(1) and audit.wait(1))
                self.mark(0)
                self.bar()
                pool.submit(self.tick).result(1)
                self.market.ioc.assert_called_once()
                self.assertEqual(self.market.account.call_count, 2)
                self.assertEqual(self.market.positions.call_count, 2)
            finally:
                release.set()
