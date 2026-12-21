"""Offline USDT funding settlement and append-only historical reconciliation."""
from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import Mock

from app.paper_trading.backend.backfill_live_pnl import backfill
from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live_accounting import close_amounts, trade_fills
from app.paper_trading.tests import test_live_hedge as hedge


SYMBOL = "ETHUSDT"
SETTLED = 3_600_000


def fill(order, when, leg, side, qty, pnl="0"):
    return dict(symbol=SYMBOL, orderId=order, id=order, time=when, positionSide=leg,
                qty=qty, side=side, realizedPnl=pnl, commissionAsset="USDT", commission="0.1")


def posting(value, **kwargs):
    return dict(dict(symbol=SYMBOL, incomeType="FUNDING_FEE", time=SETTLED, asset="USDT", income=value), **kwargs)


class FundingTests(unittest.TestCase):
    def setUp(self):
        self.exchange = Mock()
        self.exchange.positions.return_value = {}
        self.rows = [
            fill(1, 10000, "LONG", "BUY", "2"),
            fill(2, 4000000, "LONG", "SELL", "2", "-10"),
        ]
        self.exchange.trades.return_value = self.rows
        self.trade = dict(position_side="LONG", entry_time_ms=10000, exit_time_ms=4000000,
                          signal_time_ms=9000, entry_order_id=1, exact_quantity="2", side="long")
        self.rate = dict(fundingTime=SETTLED + 2, fundingRate="0.001", markPrice="100", symbol=SYMBOL)
        self.exchange.funding_rates.return_value = [self.rate]

    def amounts(self, *rows, trade=None):
        trade = trade or self.trade
        entries, exits = trade_fills(trade, [r for r in self.rows if r["time"] <= trade["exit_time_ms"]])
        return close_amounts(self.exchange, SYMBOL, trade, entries, exits, rows)

    def test_only_long_at_settlement_despite_later_short_and_new_long(self):
        self.rows.extend([fill(3, 3700000, "SHORT", "SELL", "1"), fill(4, 4100000, "LONG", "BUY", "3")])
        self.exchange.positions.return_value = {"SHORT": {"positionAmt": "-1"}, "LONG": {"positionAmt": "3"}}
        result = self.amounts(posting("-0.02"), posting("777", symbol="DOGEUSDT"), posting("888", time=1))
        self.assertEqual((result["gross_pnl"], result["funding"], result["net_pnl"]), (-10, -0.02, -10.22))
        self.assertEqual(result["funding_source"], "ledger")
        self.exchange.funding_rates.assert_not_called()

    def test_explicit_side_does_not_need_inference(self):
        result = self.amounts(posting("-0.02", positionSide="LONG"), posting("0.45", positionSide="SHORT"))
        self.assertEqual(result["net_pnl"], -10.22)
        self.exchange.positions.assert_not_called()

    def test_two_legs_with_combined_or_separate_fees_reconcile_to_actual_total(self):
        self.rows.extend([fill(3, 20000, "SHORT", "SELL", "1"), fill(4, 3900000, "SHORT", "BUY", "1")])
        short = dict(self.trade, entry_order_id=3, entry_time_ms=20000, exit_time_ms=3900000,
                     position_side="SHORT", exact_quantity="1", side="short")
        for rows in ([posting("-0.10")], [posting("0.10"), posting("-0.20", time=SETTLED+1)]):
            long_result = self.amounts(*rows)
            short_result = self.amounts(*rows, trade=short)
            self.assertEqual(long_result["funding_source"], "rate")
            self.assertEqual((long_result["funding"], short_result["funding"]), (-.2, .1))
            self.assertEqual((long_result["net_pnl"], short_result["net_pnl"]), (-10.4, -.1))
        self.rate["fundingRate"] = "-0.001"
        self.assertEqual(self.amounts(posting("0.10"))["funding"], .2)

    def test_net_posting_with_partial_close_and_opposite_position_from_before_entry(self):
        self.rows[1]["qty"] = "1.5"
        self.rows.append(fill(3, 3000000, "LONG", "SELL", "0.5"))
        self.exchange.positions.return_value = {"SHORT": {"positionAmt": "-1"}}
        self.assertEqual(self.amounts(posting("-0.05"))["funding"], -.15)

    def test_mismatch_stale_history_duplicates_and_outages_leave_subtotal_only(self):
        def pending(*rows):
            with self.assertLogs("app.paper_trading.backend.live_accounting", level="WARNING"):
                result = self.amounts(*rows)
            self.assertIsNone(result["funding"])
            self.assertTrue(result["funding_unallocated"])
            self.assertIsNone(result["net_pnl"])
            self.assertEqual(result["pnl_before_funding"], -10.2)

        pending()  # A nonzero rate was settled, but the account hasn't posted it.
        pending(posting(".1", tranId=123), posting(".1", tranId=123))
        pending(posting(".1", time=10000))
        pending(posting(".1", asset="BNB"))
        self.exchange.positions.return_value = {"SHORT": {"positionAmt": "-1"}}
        pending(posting("1"))
        self.exchange.funding_rates.return_value = []
        pending(posting("-.1"))
        self.exchange.positions.side_effect = [{}, {"SHORT": {"positionAmt": "-2"}}]
        pending(posting("-.1"))
        self.exchange.positions.side_effect = ExchangeError("offline")
        pending(posting("-.1"))

    def test_unknown_commission_cannot_be_displayed_as_usdt(self):
        self.rows[0]["commissionAsset"] = "BNB"
        result = self.amounts(posting("-0.02"))
        self.assertFalse(result["fee_complete"])
        self.assertIsNone(result["pnl_before_funding"])
        self.assertIsNone(result["net_pnl"])
        self.assertEqual(result["funding"], -0.02)

    def test_older_exit_is_not_counted_in_new_trade(self):
        self.rows.append(fill(4, 9999, "LONG", "SELL", "1"))
        _, exits = trade_fills(self.trade, self.rows)
        self.assertEqual([e["id"] for e in exits], [2])


class AccountingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.case = hedge.LiveHedgeTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.task_id = self.case.start_task("long", "long")
        self.case.tick()
        self.case.tick()
        self.case.now += 30000
        self.case.income.append(posting("-.025", time=self.case.now))
        self.case.now += 30000
        self.case.positions.clear()
        self.case.execution(200, "SELL", "LONG", price="105", pnl="1.25")
        self.case.algos.clear()

    def test_single_leg_closed_once_and_notice_has_net(self):
        self.case.tick()
        self.case.tick()
        detail = self.case.service.detail(self.task_id)
        self.assertEqual(detail["trades"][0]["net_pnl"], 1.025)
        event, = [e for e in detail["events"] if e["type"] == "closed"]
        self.assertEqual(event["data"]["net_pnl"], 1.025)
        self.assertEqual(event["data"]["funding"], -.025)

    def test_backfill_matches_binding_survives_restart_and_does_not_rewrite_or_resend(self):
        self.case.market.positions.side_effect = ExchangeError("snapshot changed")
        with self.assertLogs("app.paper_trading.backend.live_accounting", level="WARNING"):
            self.case.tick()
        db = self.case.service.db
        self.case.service._setting("credential_id", "fixture")
        self.case.market.positions.side_effect = lambda symbol: {}
        self.case.market.trades.side_effect = lambda symbol, start, end=None: self.case.executions
        self.case.market.funding.return_value = self.case.income

        def saved():
            return db.execute("SELECT body FROM jobs WHERE id=?", (self.task_id,)).fetchone()[0]

        original = saved()
        self.assertIsNone(json.loads(original)["trades"][0]["net_pnl"])
        with self.assertRaises(ValueError):
            backfill(db, self.case.market, "other", True)
        with redirect_stdout(StringIO()):
            self.assertEqual(backfill(db, self.case.market, "fixture"), 0)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE type='pnl_reconciled'").fetchone()[0], 0)
            self.assertEqual(backfill(db, self.case.market, "fixture", True), 0)
            self.assertEqual(backfill(db, self.case.market, "fixture", True), 0)
        self.assertEqual(original, saved())
        rows = db.execute("SELECT delivery FROM events WHERE type='pnl_reconciled'").fetchall()
        self.assertEqual([r[0] for r in rows], [None])
        with db:
            for _ in range(151):
                self.case.service._journal(None, "test", "unrelated")
        self.case.service.close()
        self.case.service = self.case.open_service()
        detail = self.case.service.detail(self.task_id)
        self.assertEqual(detail["trades"][0]["net_pnl"], 1.025)
        self.case.market.ioc.assert_called_once()
