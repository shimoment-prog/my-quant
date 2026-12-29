"""Exercise cross-margin configuration and entry risk with a fake exchange."""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.engine import KELTNER_STRATEGY_ID
from app.paper_trading.backend.live import LiveService
from app.paper_trading.tests.test_live import CONFIG, CONTRACT, SYMBOL, mark_history


class LiveCrossTests(unittest.TestCase):
    def setUp(self):
        runtime = tempfile.TemporaryDirectory()
        self.addCleanup(runtime.cleanup)
        self.now = 1_800_000_001_000
        self.market = Mock()
        self.market.account.return_value = {
            "assets": [{"asset": "USDT", "availableBalance": "20", "marginBalance": "20"}],
            "positions": [],
            "availableBalance": "1000",
            "totalCrossWalletBalance": "1000",
            "totalCrossUnPnl": "0",
            "totalMaintMargin": "0",
        }
        self.market.income.return_value = []
        self.market.position_mode.return_value = True
        self.market.positions.return_value = {}
        self.market.open_orders.return_value = []
        self.market.open_algos.return_value = []
        self.market.filters.return_value = CONTRACT
        self.market.symbol_config.return_value = {
            "marginType": "CROSSED", "isAutoAddMargin": True, "leverage": "5", "maxNotionalValue": "5000",
        }
        self.market.brackets.return_value = {"brackets": [{"notionalCap": "5000", "maintMarginRatio": "0.005"}]}
        self.market.mark_history.side_effect = mark_history
        self.market.mark.return_value = {"time": self.now, "markPrice": "100"}
        self.market.book.return_value = {"T": self.now, "asks": [["99.00", "10"]], "bids": [["98.99", "10"]]}
        self.market.ioc.return_value = {"status": "EXPIRED", "executedQty": "0", "positionSide": "LONG"}
        paper = Mock()
        paper._get.return_value = SimpleNamespace(
            lock=threading.RLock(),
            task={"name": "ETH", "symbol": SYMBOL, "interval": "1h", "status": "running",
                  "config": {"strategy": {"id": KELTNER_STRATEGY_ID}}},
        )
        environment = patch.dict(os.environ, {"QUANT_LIVE_ENV": "demo", "QUANT_LIVE_API_KEY": "",
                                              "QUANT_LIVE_API_SECRET": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.service = LiveService(Path(runtime.name), paper, exchange=self.market,
                                   clock=lambda: self.now, vault=Mock(supported=False))
        self.addCleanup(self.service.close)
        self.service.set_limits({"max_notional": 10_000, "daily_loss": 500})

    def create(self, margin_mode=None):
        config = {**CONFIG, "max_loss": 200}
        if margin_mode is not None:
            config["margin_mode"] = margin_mode
        return self.service.create({"source_task_id": "paper-eth", **config})["id"]

    def signal(self, identifier):
        task = self.service.tasks[identifier]
        task["signal"] = {
            "side": "long", "close_ms": self.now - 1000, "reference": 100, "stop": 75, "target": 125,
            "status": "waiting", "attempt": 0, "config": task["config"].copy(), "expiry_ms": self.now + 300_000,
        }
        self.service._save(task)

    def tick(self):
        with patch.object(self.service, "_load_signals", return_value=True):
            self.service.tick()

    def test_definite_agreement_rejection_releases_order_and_does_not_replay(self):
        identifier = self.create("CROSSED")
        self.service.task_action(identifier, "start")
        self.signal(identifier)
        self.market.ioc.side_effect = ExchangeError("TradFi（代码 -4411）", code=-4411)
        self.tick()
        self.tick()
        task = self.service.tasks[identifier]
        self.assertEqual(task["control"], "running")
        for key in ("signal", "trade", "order"):
            self.assertIsNone(task.get(key))
        self.market.ioc.assert_called_once()
        self.market.query_order.assert_not_called()
        events = self.service.detail(identifier)["events"]
        self.assertEqual(sum(e["type"] == "rejected" and "-4411" in e["message"] for e in events), 1)

    def test_cross_entry_uses_shared_balance_for_available_margin_and_stop_headroom(self):
        identifier = self.create("CROSSED")
        self.service.task_action(identifier, "start")
        self.signal(identifier)

        self.tick()

        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.ioc.call_args.kwargs["position_side"], "LONG")
        self.market.change_leverage.assert_not_called()

    def test_cross_stop_uses_equity_after_unrealized_loss_and_existing_maintenance(self):
        self.market.account.return_value.update({
            "positions": [{"symbol": "BTCUSDT", "positionSide": "LONG", "notional": "650"}],
            "availableBalance": "110",
            "totalCrossWalletBalance": "440",
            "totalCrossUnPnl": "-250",
            "totalMaintMargin": "70",
        })
        identifier = self.create("CROSSED")
        self.service.task_action(identifier, "start")
        self.signal(identifier)

        self.tick()

        self.market.ioc.assert_not_called()
        events = self.service.detail(identifier)["events"]
        self.assertTrue(any(event["type"] == "rejected" and "全仓" in event["message"] for event in events))

    def test_cross_entry_requires_exchange_cross_account_totals(self):
        account = self.market.account.return_value
        account.pop("totalCrossUnPnl")
        account["assets"][0].update(availableBalance="1000", marginBalance="1000")
        identifier = self.create("CROSSED")
        self.service.task_action(identifier, "start")
        self.signal(identifier)

        self.tick()

        self.market.ioc.assert_not_called()

    def test_cross_entry_still_applies_trade_loss_limit(self):
        identifier = self.create("CROSSED")
        self.service.configure(identifier, {"max_loss": 80})
        self.service.task_action(identifier, "start")
        self.signal(identifier)

        self.tick()

        self.market.ioc.assert_not_called()
        events = self.service.detail(identifier)["events"]
        self.assertTrue(any(event["type"] == "rejected" and "单笔计划亏损" in event["message"] for event in events))

    def test_saving_mode_to_blocked_legacy_task_requires_separate_start_action(self):
        identifier = self.create()
        task = self.service.tasks[identifier]
        task["config"].pop("margin_mode", None)
        self.service._save(task)
        self.service.task_action(identifier, "start")
        self.tick()
        self.assertEqual(self.service.detail(identifier)["task"]["status"], "blocked")

        saved = self.service.configure(identifier, {"margin_mode": "CROSSED"})
        self.assertEqual(saved["config"]["margin_mode"], "CROSSED")
        self.tick()

        self.assertEqual(self.service.detail(identifier)["task"]["status"], "blocked")
        self.market.ioc.assert_not_called()
        self.service.task_action(identifier, "resume")
        self.signal(identifier)
        self.tick()
        self.market.ioc.assert_called_once()

    def test_running_task_mode_cannot_change(self):
        identifier = self.create("CROSSED")
        self.service.task_action(identifier, "start")

        with self.assertRaises(ValueError):
            self.service.configure(identifier, {"margin_mode": "ISOLATED"})

        self.assertEqual(self.service.detail(identifier)["task"]["config"]["margin_mode"], "CROSSED")

    def test_isolated_auto_add_must_match_the_exchange_before_entry(self):
        self.market.symbol_config.return_value.update(marginType="ISOLATED", isAutoAddMargin=False)
        self.market.account.return_value["assets"][0].update(availableBalance="1000", marginBalance="1000")
        task = self.service.create({"source_task_id": "paper-eth", **CONFIG, "auto_add_margin": True})
        identifier = task["id"]
        self.service.task_action(identifier, "start")
        self.tick()

        blocked = self.service.detail(identifier)["task"]
        self.assertTrue(blocked["config"]["auto_add_margin"])
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("开启自动追加保证金", blocked["message"])
        self.market.ioc.assert_not_called()

        self.market.symbol_config.return_value["isAutoAddMargin"] = "true"
        self.service.task_action(identifier, "resume")
        self.signal(identifier)
        self.service.tasks[identifier]["signal"].update(stop=95, target=105)
        self.tick()
        self.market.ioc.assert_called_once()

    def test_cross_disables_auto_add_in_saved_configuration(self):
        identifier = self.create("CROSSED")
        task = self.service.configure(identifier, {"auto_add_margin": True})
        self.assertFalse(task["config"]["auto_add_margin"])

        with self.assertRaisesRegex(ValueError, "自动追加保证金"):
            self.service.configure(identifier, {"auto_add_margin": "true"})


if __name__ == "__main__":
    unittest.main()
