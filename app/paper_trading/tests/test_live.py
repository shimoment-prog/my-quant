"""Exercise live order recovery using a local exchange double."""

import os
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.engine import KELTNER_STRATEGY_ID
from app.paper_trading.backend.live import LiveService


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
        self.market.mark_history.return_value = [[0, "100", "100", "100"]]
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

    def remember_protection(self, symbol, side, quantity, trigger, kind, identifier):
        record = {"clientAlgoId": identifier, "algoStatus": "NEW", "side": side, "orderType": kind,
                  "workingType": "MARK_PRICE", "closePosition": True, "triggerPrice": str(trigger)}
        self.algos[identifier] = record
        return record

    def test_recovery_invalidates_signal_that_reached_original_exit(self):
        for high, low in [("105", "99"), ("101", "95")]:
            with self.subTest(high=high, low=low):
                self.signal()
                self.close_service()
                self.open_service()
                self.now += 30_000
                self.market.mark_history.return_value = [[0, "100", high, low]]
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

    def test_ambiguous_entry_is_persisted_and_then_protected_once(self):
        def interrupted_submit(*args):
            self.position_amount = "0.25"
            raise ExchangeError("本地测试的响应丢失", uncertain=True)

        self.market.ioc.side_effect = interrupted_submit
        self.tick()
        entry_client_id = self.market.ioc.call_args.args[-1]
        self.assertEqual(self.service.tasks[self.task_id]["order"]["id"], entry_client_id)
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
        self.assertEqual([call.args[4] for call in self.market.protect.call_args_list],
                         ["STOP_MARKET", "TAKE_PROFIT_MARKET"])

        self.tick()
        self.assertTrue(self.service.detail(self.task_id)["task"]["position"]["protected"])
        self.assertEqual(self.market.protect.call_count, 2)
        self.market.ioc.assert_called_once()

    def test_exit_reconciliation_clears_protection_and_books_once(self):
        def filled_entry(*args):
            self.position_amount = "0.25"
            return {"status": "EXPIRED", "executedQty": "0.25", "avgPrice": "99.00",
                    "orderId": 44, "updateTime": self.now}

        self.market.ioc.side_effect = filled_entry
        entry_time = self.now
        self.tick()
        _, target = self.algos
        self.algos.pop(target)
        self.position_amount = "0"
        self.now += 60_000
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
        self.market.cancel_algo.assert_called_once()
        self.market.ioc.assert_called_once()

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
