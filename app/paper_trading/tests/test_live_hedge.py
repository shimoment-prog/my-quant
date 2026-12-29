"""Check live hedge ownership and accounting with a fake Binance connection."""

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
from app.paper_trading.tests.test_live import CONFIG, CONTRACT, SYMBOL, mark_history


class LiveHedgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Path(temporary.name)
        self.now = 1_800_000_001_000
        self.positions = {}
        self.algos = {}
        self.orders = {}
        self.executions = []
        self.income = []
        self.market = Mock()
        self.market.account.side_effect = self.account
        self.market.position_mode.return_value = True
        self.market.positions.side_effect = lambda symbol: self.positions.copy()
        self.market.position.side_effect = self.position
        self.market.income.side_effect = lambda start: list(self.income)
        self.market.open_orders.return_value = []
        self.market.open_algos.side_effect = lambda symbol: list(self.algos.values())
        self.market.query_algo.side_effect = lambda symbol, identifier: self.algos.get(identifier)
        self.market.cancel_algo.side_effect = lambda symbol, identifier: self.algos.pop(identifier)
        self.market.query_order.side_effect = lambda symbol, identifier: self.orders.get(identifier)
        self.market.trades.side_effect = lambda symbol, start: list(self.executions)
        self.market.ioc.side_effect = self.fill_entry
        self.market.protect.side_effect = self.save_protection
        self.market.filters.return_value = CONTRACT
        self.market.symbol_config.return_value = {
            "marginType": "ISOLATED", "isAutoAddMargin": False, "leverage": "5", "maxNotionalValue": "5000",
        }
        self.market.brackets.return_value = {"brackets": [{"notionalCap": "5000", "maintMarginRatio": "0.005"}]}
        self.market.mark_history.side_effect = mark_history
        self.market.mark.side_effect = lambda symbol: {"time": self.now, "markPrice": "100"}
        self.market.book.side_effect = lambda symbol: {
            "T": self.now, "asks": [["100.01", "10"]], "bids": [["99.99", "10"]],
        }
        self.paper = Mock()
        self.paper._get.side_effect = lambda identifier: SimpleNamespace(
            lock=threading.RLock(),
            task={"name": identifier, "symbol": SYMBOL, "interval": "1h", "status": "running",
                  "config": {"strategy": {"id": KELTNER_STRATEGY_ID}}},
        )
        environment = patch.dict(os.environ, {"QUANT_LIVE_ENV": "demo", "QUANT_LIVE_API_KEY": "",
                                              "QUANT_LIVE_API_SECRET": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.service = self.open_service()
        self.addCleanup(lambda: self.service.close())
        self.service.set_limits({"max_notional": 10_000, "daily_loss": 500})

    def open_service(self):
        vault = Mock(supported=False)
        return LiveService(self.runtime, self.paper, exchange=self.market, clock=lambda: self.now, vault=vault)

    def account(self):
        return {"assets": [{"asset": "USDT", "availableBalance": "5000", "marginBalance": "5000"}],
                "positions": list(self.positions.values())}

    def position(self, symbol, *, position_side=None):
        return self.positions.get(position_side, {"symbol": symbol, "positionSide": position_side or "BOTH",
                                                  "positionAmt": "0", "liquidationPrice": "0", "entryPrice": "0"})

    def fill_entry(self, symbol, side, qty, price, client_id, *, position_side):
        order_id = 100 + len(self.orders)
        amount = "0.25" if position_side == "LONG" else "-0.25"
        self.positions[position_side] = {
            "symbol": symbol, "positionSide": position_side, "positionAmt": amount,
            "entryPrice": "100", "markPrice": "100", "notional": "25" if position_side == "LONG" else "-25",
            "liquidationPrice": "80" if position_side == "LONG" else "120", "unRealizedProfit": "0",
        }
        order = {"symbol": symbol, "side": side, "positionSide": position_side, "clientOrderId": client_id,
                 "status": "FILLED", "orderId": order_id, "executedQty": "0.25",
                 "avgPrice": "100", "updateTime": self.now}
        self.orders[client_id] = order
        self.execution(order_id, side, position_side)
        return order

    def execution(self, order_id, side, position_side, *, price="100", pnl="0"):
        self.executions.append({"symbol": SYMBOL, "orderId": order_id, "time": self.now, "side": side,
                                "positionSide": position_side, "qty": "0.25", "price": price,
                                "realizedPnl": pnl, "commission": "0.10", "commissionAsset": "USDT"})

    def save_protection(self, symbol, side, quantity, trigger, kind, identifier, *, position_side, working_type):
        record = {"symbol": symbol, "clientAlgoId": identifier, "algoStatus": "NEW", "side": side,
                  "positionSide": position_side, "orderType": kind, "workingType": working_type,
                  "closePosition": True, "triggerPrice": str(trigger)}
        self.algos[identifier] = record
        return record

    def start_task(self, name, side):
        identifier = self.service.create({"source_task_id": name, **CONFIG})["id"]
        self.service.task_action(identifier, "start")
        task = self.service.tasks[identifier]
        stop, target = (95, 105) if side == "long" else (105, 95)
        task["signal"] = {
            "side": side, "close_ms": self.now - 1000, "reference": 101 if side == "long" else 99,
            "stop": stop, "target": target, "status": "waiting", "attempt": 0,
            "config": CONFIG.copy(), "expiry_ms": self.now + 350_000,
        }
        self.service._save(task)
        return identifier

    def tick(self):
        with patch.object(self.service, "_load_signals", return_value=True):
            self.service.tick()

    def test_opposite_positions_persist_and_only_the_closed_leg_is_reconciled(self):
        long_id = self.start_task("任务甲", "long")
        short_id = self.start_task("任务乙", "short")
        self.tick()
        self.tick()

        self.assertEqual([call.kwargs["position_side"] for call in self.market.ioc.call_args_list],
                         ["LONG", "SHORT"])
        self.assertEqual({(row["positionSide"], row["side"], row["orderType"]) for row in self.algos.values()}, {
            ("LONG", "SELL", "STOP_MARKET"), ("LONG", "SELL", "TAKE_PROFIT_MARKET"),
            ("SHORT", "BUY", "STOP_MARKET"), ("SHORT", "BUY", "TAKE_PROFIT_MARKET"),
        })
        long_open, = self.service.detail(long_id)["trades"]
        short_open, = self.service.detail(short_id)["trades"]
        for trade in (long_open, short_open):
            self.assertEqual(self.algos[trade["target_id"]]["workingType"], "CONTRACT_PRICE")
            self.assertEqual(self.algos[trade["stop_id"]]["workingType"], "MARK_PRICE")
        self.assertNotEqual(long_open["id"], short_open["id"])
        self.assertTrue(self.service.detail(long_id)["task"]["position"]["protected"])
        self.assertTrue(self.service.detail(short_id)["task"]["position"]["protected"])

        self.service.close()
        self.service = self.open_service()
        self.now += 30_000
        self.income.append({"symbol": SYMBOL, "incomeType": "FUNDING_FEE", "asset": "USDT",
                            "income": "0.50", "time": self.now})
        self.now += 30_000
        self.positions.pop("LONG")
        # Both fills have side SELL. The sibling fill cannot be booked as an exit of the long.
        self.execution(200, "SELL", "LONG", price="105", pnl="1.25")
        self.algos.pop(long_open["target_id"])
        self.tick()
        self.tick()
        self.tick()

        long_trade, = self.service.detail(long_id)["trades"]
        short_trade, = self.service.detail(short_id)["trades"]
        self.assertEqual((long_trade["status"], long_trade["exit_fill"], long_trade["gross_pnl"]),
                         ("closed", 105, 1.25))
        self.assertIsNone(long_trade["net_pnl"])
        self.assertIn(long_trade["funding"], (None, 0))
        self.assertEqual(short_trade["status"], "open")
        self.assertTrue(self.service.detail(short_id)["task"]["position"]["protected"])
        self.assertEqual(set(self.algos), {short_open["stop_id"], short_open["target_id"]})
        self.market.cancel_algo.assert_called_once_with(SYMBOL, long_open["stop_id"])
        self.assertEqual(self.market.ioc.call_count, 2)

    def test_same_leg_has_only_one_owner_across_restart(self):
        owner = self.start_task("任务一", "long")
        other = self.start_task("任务二", "long")
        self.tick()
        self.service.close()
        self.service = self.open_service()
        self.now += 5000
        self.tick()

        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.ioc.call_args.kwargs["position_side"], "LONG")
        self.assertTrue(self.service.detail(owner)["task"]["position"]["protected"])
        self.assertEqual(self.service.detail(other)["trades"], [])
        self.assertIsNone(self.service.detail(other)["task"]["position"])

    def test_stop_preserves_protection_until_natural_exit_and_archive_preserves_history(self):
        identifier = self.start_task("等待原退出的任务", "long")
        self.tick()
        self.tick()
        trade, = self.service.detail(identifier)["trades"]

        self.assertEqual(self.service.task_action(identifier, "stop")["control"], "stopping")
        self.tick()
        self.assertEqual(self.service.detail(identifier)["task"]["control"], "stopping")
        self.assertEqual(set(self.algos), {trade["stop_id"], trade["target_id"]})
        self.market.reduce_market.assert_not_called()

        self.positions.pop("LONG")
        self.algos.pop(trade["target_id"])
        self.execution(200, "SELL", "LONG", price="105", pnl="1.25")
        for _ in range(3):
            self.tick()

        stopped = self.service.detail(identifier)
        self.assertEqual(stopped["task"]["status"], "stopped")
        self.assertEqual(stopped["trades"][0]["status"], "closed")
        self.assertEqual(self.service.task_action(identifier, "archive")["status"], "archived")
        archived = self.service.detail(identifier)
        self.assertEqual(archived["trades"], stopped["trades"])
        self.assertEqual(self.service.task_action(identifier, "restore")["status"], "stopped")
        with self.assertRaises(ValueError):
            self.service.delete_task(identifier)
        self.market.reduce_market.assert_not_called()

    def test_uncertain_close_survives_restart_and_waits_for_full_exit_of_owned_leg(self):
        long_id = self.start_task("需要平多的任务", "long")
        short_id = self.start_task("同时持空的任务", "short")
        self.tick()
        self.tick()
        long_trade, = self.service.detail(long_id)["trades"]
        short_trade, = self.service.detail(short_id)["trades"]
        self.market.reduce_market.side_effect = ExchangeError("模拟响应丢失", uncertain=True)

        self.assertEqual(self.service.task_action(long_id, "close")["control"], "closing")
        self.tick()
        market_close = self.market.reduce_market.call_args
        self.assertEqual(market_close.args[:3], (SYMBOL, "SELL", Decimal("0.25")))
        self.assertEqual(market_close.kwargs["position_side"], "LONG")
        close_id = market_close.args[3]
        self.service.close()
        self.service = self.open_service()
        self.tick()
        self.market.reduce_market.assert_called_once()
        self.assertEqual(self.service.detail(long_id)["task"]["control"], "closing")

        self.positions["LONG"].update(positionAmt="0.10", notional="10")
        self.orders[close_id] = {
            "orderId": 200, "status": "EXPIRED", "executedQty": "0.15",
            "symbol": SYMBOL, "side": "SELL", "positionSide": "LONG", "clientOrderId": close_id,
        }
        self.execution(200, "SELL", "LONG")
        self.executions[-1]["qty"] = "0.15"
        self.tick()

        partial = self.service.detail(long_id)["task"]
        self.assertEqual(partial["control"], "closing")
        self.assertAlmostEqual(partial["position"]["quantity"], 0.10)
        self.assertTrue(partial["can_retry_close"])
        self.assertIn(long_trade["stop_id"], self.algos)
        self.market.reduce_market.assert_called_once()

        def fill_remaining(symbol, side, quantity, client_id, *, position_side):
            self.positions.pop(position_side)
            self.execution(201, side, position_side)
            self.executions[-1]["qty"] = str(quantity)
            self.orders[client_id] = {
                "orderId": 201, "status": "FILLED", "executedQty": str(quantity),
                "symbol": symbol, "side": side, "positionSide": position_side, "clientOrderId": client_id,
            }
            return self.orders[client_id]

        self.market.reduce_market.side_effect = fill_remaining
        self.service.task_action(long_id, "close")
        for _ in range(4):
            self.tick()

        closed = self.service.detail(long_id)
        self.assertEqual(closed["task"]["status"], "stopped")
        self.assertEqual(closed["trades"][0]["status"], "closed")
        self.assertEqual(self.service.detail(short_id)["task"]["control"], "running")
        self.assertEqual(set(self.algos), {short_trade["stop_id"], short_trade["target_id"]})
        self.assertEqual(self.market.reduce_market.call_count, 2)
        retry = self.market.reduce_market.call_args
        self.assertEqual(retry.args[:3], (SYMBOL, "SELL", Decimal("0.10")))
        self.assertEqual(retry.kwargs["position_side"], "LONG")
        self.assertNotEqual(retry.args[3], close_id)

    def test_unconfirmed_hedge_entry_reserves_the_leg_across_restart(self):
        owner = self.start_task("任务一", "short")
        other = self.start_task("任务二", "short")
        self.market.ioc.side_effect = ExchangeError("测试连接中断", uncertain=True)
        self.tick()
        order_id = self.service.tasks[owner]["order"]["id"]

        self.service.close()
        self.service = self.open_service()
        self.tick()

        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.ioc.call_args.kwargs["position_side"], "SHORT")
        self.assertEqual(self.service.tasks[owner]["order"]["id"], order_id)
        self.assertIsNone(self.service.tasks[other]["order"])
        self.market.protect.assert_not_called()

    def test_existing_other_side_cannot_be_used_as_a_protection_confirmation(self):
        identifier = self.start_task("做多任务", "long")
        self.market.protect.side_effect = ExchangeError("测试保护单拒绝")
        self.tick()
        trade, = self.service.detail(identifier)["trades"]
        self.algos[trade["stop_id"]] = {
            "symbol": SYMBOL, "clientAlgoId": trade["stop_id"], "algoStatus": "NEW", "side": "SELL",
            "positionSide": "SHORT", "orderType": "STOP_MARKET", "workingType": "MARK_PRICE",
            "closePosition": True, "triggerPrice": "95",
        }
        self.tick()

        self.assertFalse(self.service.detail(identifier)["task"]["position"]["protected"])
        self.assertEqual(set(self.algos), {trade["stop_id"]})
        self.market.cancel_algo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
