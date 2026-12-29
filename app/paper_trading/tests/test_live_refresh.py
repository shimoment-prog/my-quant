"""Run the production scheduler against an exchange double and a simulated clock."""

import unittest
from unittest.mock import patch

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live_schedule import period
from app.paper_trading.tests import test_live as fixtures


class ScheduledRefreshTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.LiveExecutionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.live, self.market = case.service, case.market
        self.task = self.live.tasks[case.task_id]
        loader = patch.object(self.live, "_load_signals", return_value=True)
        self.load = loader.start()
        self.addCleanup(loader.stop)

    def tick(self, advance=0):
        self.case.now += advance
        self.live.tick(scheduled=True)

    def fill(self, *args):
        self.case.position_amount = "0.25"
        return {"status": "FILLED", "executedQty": "0.25", "avgPrice": "99.00",
                "orderId": 44, "updateTime": self.case.now}

    def test_five_idle_minutes(self):
        self.task["signal"] = None
        first = self.case.now
        self.tick()
        self.tick(1000)
        self.assertEqual(self.live.last_reconciled_ms, first)
        for _ in range(298):
            self.tick(1000)
        for read in (self.market.account, self.market.position, self.market.open_orders, self.market.open_algos):
            self.assertEqual(read.call_count, 10)
        self.assertEqual(self.market.income.call_count, 5)
        self.market.position_mode.assert_called_once()
        self.assertEqual(self.live.last_reconciled_ms, first + 270_000)
        self.tick(1000)
        self.assertEqual(self.market.position_mode.call_count, 2)
        self.assertFalse(self.case.connection_events())

    def test_balance_refresh_retains_income_timestamp_and_failures_cannot_advance_it(self):
        self.task["signal"] = None
        first = self.case.now
        self.market.income.return_value = [{"incomeType": "COMMISSION", "asset": "USDT", "income": "-2"}]
        self.tick()
        self.market.income.return_value = []
        self.market.account.return_value["assets"][0]["availableBalance"] = "4500"
        self.tick(30_000)
        account = self.live.snapshot()["account"]
        self.assertEqual((account["available"], account["daily_pnl"], account["daily_checked_ms"]), (4500, -2, first))
        self.market.income.side_effect = ExchangeError("暂无法读取流水")
        self.case.signal()
        self.tick(30_000)
        self.assertFalse(self.live.connected)
        self.assertEqual(self.live.snapshot()["account"], account)
        self.assertEqual(self.live.last_reconciled_ms, first + 30_000)
        self.market.ioc.assert_not_called()
        self.market.income.side_effect = None
        self.tick(3000)
        self.assertTrue(self.live.connected)
        self.assertEqual(self.live.snapshot()["account"]["daily_checked_ms"], self.case.now)
        self.market.ioc.assert_called_once()

    def test_protected_position_and_otherwise_idle_account(self):
        self.case.open_protected_trade()
        self.market.reset_mock()
        for _ in range(59):
            self.tick(1000)
        for read in (self.market.account, self.market.position, self.market.open_orders, self.market.open_algos):
            self.assertEqual(read.call_count, 11)
        self.market.income.assert_not_called()
        self.market.position_mode.assert_not_called()
        self.tick(1000)
        self.market.income.assert_called_once()
        self.market.protect.assert_not_called()

    def test_unknown_ioc_is_reconciled_next_second_without_resubmission(self):
        self.market.ioc.side_effect = ExchangeError("响应丢失", uncertain=True)
        self.tick()
        self.assertEqual(self.live._refresh.delay([self.task], self.case.now, True), 1)
        self.market.query_order.return_value = self.fill()
        self.tick(999)
        self.market.query_order.assert_not_called()
        self.tick(1)
        self.market.query_order.assert_called_once()
        self.market.ioc.assert_called_once()
        self.assertTrue(self.task["trade"]["protection_pair_active"])
        self.assertEqual(self.market.income.call_count, 2)

    def test_unconfirmed_protection_retries_and_then_returns_to_five_seconds(self):
        self.market.ioc.side_effect = self.fill
        self.market.protect.side_effect = ExchangeError("止损异常")
        self.tick()
        self.assertEqual(period(self.task), 1000)
        self.market.protect.side_effect = self.case.remember_protection
        self.tick(1000)
        self.assertEqual(self.market.protect.call_count, 3)
        self.assertEqual(period(self.task), 5000)
        self.market.reduce_market.assert_not_called()

    def test_missing_stop_preserves_emergency_deadline_and_retry_after_rejection(self):
        self.market.ioc.side_effect = self.fill
        self.market.protect.side_effect = ExchangeError("止损异常")
        self.market.reduce_market.side_effect = ExchangeError("拒单")
        self.tick()
        for _ in range(7):
            self.tick(1000)
        self.market.reduce_market.assert_not_called()
        self.tick(1000)
        self.market.reduce_market.assert_called_once()
        self.assertEqual(period(self.task), 1000)

    def test_pending_close_and_fill_refresh_the_daily_account_even_when_paused(self):
        self.market.ioc.side_effect = self.fill
        self.tick()
        entry = self.case.now
        self.assertEqual(self.market.account.call_count, 2)
        self.assertEqual(self.market.income.call_count, 2)
        self.live.account_action("pause")
        self.live.task_action(self.case.task_id, "close")
        self.tick(100)
        self.market.reduce_market.assert_called_once()
        self.assertEqual(period(self.task), 1000)
        self.market.query_order.return_value = {"status": "FILLED"}
        self.case.position_amount = "0"
        self.case.algos.clear()
        self.tick(1000)
        self.market.query_order.assert_called_once()
        self.market.trades.return_value = [
            {"orderId": 44, "time": entry, "side": "BUY", "qty": "0.25", "price": "99",
             "realizedPnl": "0", "commission": "0.10", "commissionAsset": "USDT"},
            {"orderId": 45, "time": self.case.now, "side": "SELL", "qty": "0.25", "price": "105",
             "realizedPnl": "1.50", "commission": "0.10", "commissionAsset": "USDT"}]
        self.market.income.return_value = [{"incomeType": "REALIZED_PNL", "asset": "USDT", "income": "1.50"}]
        self.tick(1000)
        self.assertEqual(self.task["control"], "stopped")
        self.assertEqual(self.live.snapshot()["account"]["daily_pnl"], 1.5)
        self.market.ioc.assert_called_once()

    def test_preclose_once_and_beijing_midnight(self):
        self.task["signal"] = None
        midnight = self.live._day_start(self.case.now) + 86_400_000
        self.case.now = midnight - 16_000
        self.tick()
        self.tick(1000)
        self.tick(14_000)
        self.assertEqual(self.market.income.call_count, 2)
        self.assertEqual(self.market.position_mode.call_count, 2)
        self.tick(1000)
        self.assertEqual(self.market.income.call_count, 3)
        self.market.income.assert_called_with(midnight)

    def test_streaming_avoids_duplicate_account_warmup(self):
        self.task["signal"] = None
        self.case.now = self.live._day_start(self.case.now) + 3600000 - 16000
        original = self.live.user_feed.drain
        with patch.object(self.live.user_feed, "drain", side_effect=lambda: (True, original()[1])):
            self.tick()
            self.market.reset_mock()
            self.tick(1000)
            for read in (self.market.account, self.market.income, self.market.position_mode):
                read.assert_not_called()
            self.tick(14000)
            for read in (self.market.account, self.market.income, self.market.position_mode):
                read.assert_called_once()
            self.market.ioc.assert_not_called()

    def test_worse_quotes_wait_without_polling_account_and_better_quote_rechecks_everything(self):
        self.case.set_book("101")
        self.tick()
        self.market.reset_mock()
        self.tick(1000)
        self.market.account.assert_not_called()
        self.market.income.assert_not_called()
        self.market.position.assert_not_called()
        self.case.set_book("99")
        self.tick(1000)
        for read in (self.market.account, self.market.income, self.market.position_mode, self.market.position,
                     self.market.open_orders, self.market.open_algos, self.market.symbol_config, self.market.ioc):
            read.assert_called_once()

    def test_idle_account_cannot_authorize_after_daily_loss_or_mode_change(self):
        self.case.set_book("101")
        self.tick()
        self.case.set_book("99")
        self.market.position_mode.return_value = True
        self.tick(1000)
        self.market.ioc.assert_not_called()
        self.assertFalse(self.live.connected)
        self.market.position_mode.return_value = False
        self.market.income.return_value = [{"incomeType": "REALIZED_PNL", "asset": "USDT", "income": "-510"}]
        self.tick(1000)
        self.assertFalse(self.live.connected)
        self.market.ioc.assert_not_called()
        self.tick(2000)
        self.market.ioc.assert_not_called()
        self.assertIsNone(self.task.get("signal"))
        self.assertEqual(self.live.snapshot()["account"]["daily_pnl"], -510)

    def test_external_opposite_hedge_leg_does_not_block_an_idle_task(self):
        self.task["signal"] = None
        self.market.position_mode.return_value = True
        self.market.positions.return_value = {"SHORT": {"positionAmt": "-1", "markPrice": "100"}}
        self.tick()
        self.assertEqual(self.task["control"], "running")
        self.market.positions.assert_called_once()
        self.case.signal()
        self.tick(1000)
        self.market.ioc.assert_called_once()
        self.assertEqual(self.market.ioc.call_args.kwargs["position_side"], "LONG")

    def test_estimated_pnl_is_display_only_and_falls_back_to_last_position(self):
        self.case.open_protected_trade()
        original = self.task["position"].copy()
        with patch.object(self.live.feed, "mark", return_value={"time": self.case.now, "markPrice": "102"}) as mark:
            position = self.live.snapshot()["tasks"][0]["position"]
            self.assertTrue(position["estimated"])
            self.assertEqual(position["unrealized_pnl"], 0.75)
            mark.assert_called_with(fixtures.SYMBOL, original["checked_ms"])
            self.assertEqual(self.task["position"], original)
        restored = self.live.snapshot()["tasks"][0]["position"]
        self.assertEqual(restored, dict(original, target_working_type="CONTRACT_PRICE", protection_pair_active=True))
        self.assertEqual(self.task["position"], original)
