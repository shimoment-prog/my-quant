"""Exercise private stream delivery through the execution coordinator, entirely offline."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live_user_feed import UserFeed
from app.paper_trading.tests import test_live as fixtures


class Reader:
    def __init__(self, client, on_data, on_status):
        client.reader = self
        self.send, self.status = on_data, on_status
        self.alive = False

    def start(self):
        self.alive = True

    def stop(self):
        self.alive = False

    def is_alive(self):
        return self.alive

    def join(self, timeout):
        pass


def order(stamp=100, symbol="ETHUSDT", status="FILLED"):
    return {"e": "ORDER_TRADE_UPDATE", "E": stamp, "o": {"s": symbol, "X": status}}


class UserFeedTests(unittest.TestCase):
    def test_only_current_environment_and_client_can_wake(self):
        wake = threading.Event()
        demo = SimpleNamespace(environment="demo")
        other = SimpleNamespace(environment="production")
        feed = UserFeed("production", lambda: 999, wake, Reader)
        self.addCleanup(feed.stop)
        with self.assertRaises(ValueError):
            feed.sync(demo)
        feed.sync(other)
        old = other.reader
        feed.sync(other)
        self.assertIs(old, other.reader)
        old.status(True)
        self.assertTrue(feed.drain()[1].full)
        wake.clear()
        newer = SimpleNamespace(environment="production")
        feed.sync(newer)
        self.assertFalse(old.alive)
        old.status(True)
        old.send(order())
        self.assertFalse(wake.is_set())
        self.assertEqual(feed.status(), {"state": "connecting", "last_event_ms": None})
        newer.reader.status(True)
        self.assertTrue(wake.is_set())
        feed.sync(None)
        self.assertFalse(newer.reader.alive)
        self.assertEqual(feed.status()["state"], "idle")
        feed.stop()
        feed.sync(other)
        self.assertFalse(other.reader.alive)

    def test_bursts_are_coalesced_and_exact_repeats_ignored_even_across_ticks(self):
        wake = threading.Event()
        client = SimpleNamespace(environment="production")
        feed = UserFeed("production", lambda: 999, wake, Reader)
        self.addCleanup(feed.stop)
        feed.sync(client)
        client.reader.status(True)
        feed.drain()
        client.reader.send(order())
        client.reader.send(order(symbol="BTCUSDT"))
        client.reader.send({"e": "ACCOUNT_UPDATE", "E": 99, "a": {"P": [{"s": "TRXUSDT"}]}})
        client.reader.send({"e": "TRADE_LITE", "E": 98, "s": "DOGEUSDT"})
        client.reader.send({"e": "CONDITIONAL_ORDER_TRIGGER_REJECT", "or": {"s": "XRPUSDT"}})
        live, changes = feed.drain()
        self.assertTrue(live and changes.balance and changes.income)
        self.assertFalse(changes.full)
        self.assertEqual(changes.symbols, {"ETHUSDT", "BTCUSDT", "TRXUSDT", "DOGEUSDT", "XRPUSDT"})
        wake.clear()
        client.reader.send(order())
        self.assertFalse(wake.is_set())
        self.assertFalse(feed.pending())
        client.reader.send({"e": "ORDER_TRADE_UPDATE", "o": None})
        self.assertTrue(feed.drain()[1].full)
        client.reader.send({"e": "MARGIN_CALL"})
        self.assertTrue(feed.drain()[1].full)
        client.reader.status(False)
        self.assertTrue(feed.drain()[1].full)
        client.reader.status(False)
        self.assertFalse(feed.pending())


class AccountEventTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.LiveExecutionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.live, self.market = case.service, case.market
        self.task = self.live.tasks[case.task_id]
        self.task["signal"] = None
        loader = patch.object(self.live, "_load_signals", return_value=True)
        loader.start()
        self.addCleanup(loader.stop)
        self.market.environment = "demo"
        feed = self.live.user_feed = UserFeed("demo", self.live.clock, self.live._wake, Reader)
        feed.sync(self.market)
        self.reader = self.market.reader
        self.reader.status(True)
        self.tick()
        self.market.reset_mock()
        self.live._wake.clear()

    def tick(self, advance=0):
        self.case.now += advance
        self.live.tick(scheduled=True)

    def test_quiet_stream_still_reconciles_and_reverts_to_faster_rest_on_disconnect(self):
        self.tick(59_999)
        self.market.account.assert_not_called()
        self.market.position.assert_not_called()
        self.tick(1)
        self.market.account.assert_called_once()
        self.market.position.assert_called_once()
        self.reader.status(False)
        self.assertTrue(self.live._wake.is_set())
        self.tick()
        self.assertEqual(self.market.position.call_count, 2)
        self.assertTrue(self.live.connected)
        self.assertEqual(self.live.snapshot()["account_stream"]["state"], "fallback")
        self.tick(29_999)
        self.assertEqual(self.market.position.call_count, 2)
        self.tick(1)
        self.assertEqual(self.market.position.call_count, 3)
        self.reader.status(True)
        self.tick()
        self.assertEqual(self.market.position.call_count, 4)
        self.assertEqual(self.market.position_mode.call_count, 2)
        self.assertEqual(self.live.snapshot()["account_stream"]["state"], "connected")

    def test_rest_is_authoritative_for_balance_funding_and_position(self):
        self.reader.send({"e": "ACCOUNT_UPDATE", "a": {"m": "FUNDING_FEE", "B": [{"wb": "7777777"}], "P": []}})
        self.assertTrue(self.live._wake.is_set())
        self.market.income.return_value = [{"incomeType": "FUNDING_FEE", "asset": "USDT", "income": "-3"}]
        self.tick(50)
        view = self.live.snapshot()
        self.assertEqual(view["account_stream"]["last_event_ms"], self.case.now - 50)
        self.assertEqual(view["account"]["equity"], 5000)
        self.assertEqual(view["account"]["daily_pnl"], -3)
        self.market.position.assert_not_called()
        self.reader.send(order())
        self.tick(50)
        self.market.position.assert_called_once()
        self.assertFalse(self.task.get("trade"))
        self.market.ioc.assert_not_called()
        self.market.protect.assert_not_called()

    def test_unrelated_order_updates_shared_balance_without_asking_for_other_positions(self):
        self.reader.send(order(symbol="BTCUSDT", status="CANCELED"))
        self.tick(50)
        self.market.account.assert_called_once()
        self.market.position.assert_not_called()
        self.market.income.assert_not_called()
        self.reader.send({"e": "ACCOUNT_CONFIG_UPDATE", "ac": {"s": fixtures.SYMBOL, "l": 2}})
        self.tick(50)
        self.market.invalidate_contract.assert_called_once_with(fixtures.SYMBOL)
        self.market.position_mode.assert_called_once()
        self.market.position.assert_called_once()

    def test_algo_cancellation_checks_protected_position_immediately_and_once(self):
        self.case.signal()
        self.case.open_protected_trade()
        self.market.reset_mock()
        self.tick(9999)
        self.market.position.assert_not_called()
        self.tick(1)
        self.market.position.assert_called_once()
        self.case.algos.pop(self.task["trade"]["stop_id"])
        event = {"e": "ALGO_UPDATE", "E": self.case.now, "o": {"s": fixtures.SYMBOL, "X": "CANCELED"}}
        self.reader.send(event)
        self.tick(50)
        self.assertEqual(self.task["control"], "blocked")
        self.assertFalse(self.task["position"]["protected"])
        self.assertEqual(self.market.position.call_count, 2)
        self.reader.send(event)
        self.tick(50)
        self.assertEqual(self.market.position.call_count, 2)
        self.market.protect.assert_not_called()
        self.market.ioc.assert_not_called()

    def test_ambiguous_ioc_fill_bypasses_one_second_timer_and_does_not_double_open(self):
        self.case.signal()
        self.market.ioc.side_effect = ExchangeError("请求返回中断", uncertain=True)
        self.tick(100)
        self.case.position_amount = "0.25"
        self.market.query_order.return_value = {"status": "FILLED", "executedQty": "0.25", "avgPrice": "99",
                                                "orderId": 44, "updateTime": self.case.now}
        self.reader.send(order())
        self.tick(50)
        self.reader.send(order(stamp=99))
        self.tick(50)
        self.market.ioc.assert_called_once()
        self.market.query_order.assert_called_once()
        self.assertTrue(self.task["trade"]["protection_pair_active"])
        self.assertEqual(self.market.protect.call_count, 2)

    def test_expired_ioc_event_cannot_trigger_an_immediate_retry_loop(self):
        self.case.signal()
        self.tick(100)
        self.market.ioc.assert_called_once()
        self.reader.send(order(status="EXPIRED"))
        self.tick(30)
        self.reader.send(order(stamp=101, status="NEW"))
        self.tick(30)
        self.market.ioc.assert_called_once()
        self.tick(3000)
        self.assertEqual(self.market.ioc.call_count, 2)

    def test_new_event_during_entry_risk_check_prevents_stale_submission(self):
        self.case.signal()
        def settings(symbol):
            self.reader.send(order(symbol="BTCUSDT"))
            return self.market.symbol_config.return_value
        self.market.symbol_config.side_effect = settings
        self.tick(100)
        self.market.ioc.assert_not_called()
        self.assertTrue(self.live.user_feed.pending())
        self.market.income.return_value = [{"incomeType": "REALIZED_PNL", "asset": "USDT", "income": "-501"}]
        self.tick(5)
        self.market.ioc.assert_not_called()
        self.assertIsNone(self.task["signal"])

    def test_event_follow_up_corrects_a_lagging_rest_read(self):
        self.case.signal()
        self.case.open_protected_trade()
        self.market.reset_mock()
        self.reader.send(order())
        self.tick(10)
        self.assertEqual(self.live._refresh.delay([self.task], self.case.now, True), 1)
        self.case.position_amount = "0"
        self.tick(1000)
        self.assertEqual(self.market.position.call_count, 2)
        self.market.cancel_algo.assert_not_called()
        self.tick(1000)
        self.assertIsNone(self.task["position"])
        self.assertEqual(self.market.cancel_algo.call_count, 2)

    def test_false_flat_after_open_keeps_the_protection_pair(self):
        self.case.signal()
        self.case.open_protected_trade()
        self.case.position_amount = "0"
        self.reader.send(order())
        self.tick(20)
        self.reader.send(order(stamp=102))
        self.tick(50)
        self.case.position_amount = "0.25"
        self.tick(950)
        self.market.cancel_algo.assert_not_called()
        self.assertTrue(self.task["position"]["protected"])
        self.assertEqual(self.task["status"], "running")

    def test_stale_ioc_in_order_list_waits_for_recheck(self):
        self.case.signal()
        self.market.ioc.side_effect = ExchangeError("响应中断", uncertain=True)
        self.tick(100)
        self.market.open_orders.return_value = [{"clientOrderId": self.task["order"]["id"]}]
        self.market.query_order.return_value = {"status": "EXPIRED", "executedQty": "0"}
        self.reader.send(order(status="EXPIRED"))
        self.tick(20)
        self.assertEqual(self.task["control"], "running")
        self.assertEqual(self.task["status"], "recovering")
        self.market.ioc.assert_called_once()

    def test_reconnect_requires_successful_rest_reconciliation_before_entry(self):
        self.case.signal()
        self.reader.status(False)
        self.reader.status(True)
        self.market.account.side_effect = ExchangeError("暂时离线")
        self.tick(100)
        self.assertFalse(self.live.connected)
        self.market.account.side_effect = None
        self.tick(100)
        self.assertFalse(self.live.connected)
        self.market.ioc.assert_not_called()
        self.tick(2900)
        self.market.ioc.assert_not_called()
        self.assertTrue(self.live.connected)
        self.tick(100)
        self.market.ioc.assert_called_once()
