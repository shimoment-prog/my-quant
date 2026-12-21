"""Clock-driven live tests with persisted indicators and an offline exchange."""
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live import LiveService
from app.paper_trading.backend.live_schedule import ClosePreparation, next_close, next_delay
from app.paper_trading.backend.live_signals import LiveSignals
from app.paper_trading.tests.test_live import CONFIG, CONTRACT, SYMBOL, mark_history
from app.paper_trading.tests.test_live_signals import CONFIG as SOURCE, HOUR, candle


class ScheduleTests(unittest.TestCase):
    def test_next_wake_prepares_each_interval_and_never_sleeps_across_close(self):
        jobs = [{"interval": "1h"}, {"interval": "5m"}]
        close = HOUR + 300_000
        self.assertEqual(next_close(jobs[0], HOUR), 2 * HOUR)
        self.assertEqual(next_close(jobs[1], HOUR), close)
        self.assertEqual(next_delay(jobs, close - 16_000, close - 15_100), .1)
        self.assertEqual(next_delay(jobs, close - 10_000, close - 200), .2)
        self.assertEqual(next_delay(jobs, close - 500, close + 100), 0)
        self.assertEqual(next_delay(jobs, close, close + 1), 3)

    def test_overlapping_periods_prepare_once_and_expire(self):
        prep = ClosePreparation()
        exchange = Mock()
        jobs = [dict(interval=i, control="running", symbol=SYMBOL) for i in ("5m", "1h")]
        now = HOUR - 15_001
        with ThreadPoolExecutor(2) as pool:
            for now in (HOUR - 15_001, HOUR - 15_000, HOUR - 15_000):
                prep.schedule(pool, exchange, lambda: now, threading.Event(), jobs)
                self.assertEqual(len(prep.pending), int(now >= HOUR - 15_000))
        exchange.filters.assert_called_once_with(SYMBOL)
        exchange.brackets.assert_called_once_with(SYMBOL)
        self.assertIs(prep.get(SYMBOL, HOUR, "brackets"), exchange.brackets.return_value)
        self.assertIsNone(prep.get(SYMBOL, HOUR + 5_001, "brackets"))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {"QUANT_LIVE_ENV": "demo", "QUANT_LIVE_API_KEY": "",
                                      "QUANT_LIVE_API_SECRET": ""})
        env.start()
        self.addCleanup(env.stop)
        self.close = 202 * HOUR
        self.now = self.close - 12_000
        self.exchange = market = Mock()
        market.account.return_value = {
            "assets": [{"asset": "USDT", "availableBalance": "5000", "marginBalance": "5000"}],
            "positions": [],
        }
        market.income.return_value = []
        market.position_mode.return_value = True
        market.positions.return_value = {}
        market.open_orders.return_value = market.open_algos.return_value = []
        market.filters.return_value = CONTRACT
        market.symbol_config.return_value = {
            "marginType": "ISOLATED", "isAutoAddMargin": False, "leverage": "5", "maxNotionalValue": "5000",
        }
        market.brackets.return_value = {"brackets": [{"notionalCap": "5000", "maintMarginRatio": "0.005"}]}
        market.mark_history.side_effect = mark_history
        market.mark.side_effect = lambda symbol: {"time": self.now, "markPrice": "100"}
        market.book.side_effect = lambda symbol: {"T": self.now, "asks": [["99", "10"]], "bids": [["98", "10"]]}
        market.ioc.return_value = {"status": "EXPIRED", "executedQty": "0"}
        paper = Mock()
        paper._get.return_value = SimpleNamespace(lock=threading.RLock(), task={
            "name": SYMBOL, "symbol": SYMBOL, "status": "running", "interval": "1h", "config": SOURCE,
        })
        self.runtime = Path(temporary.name)
        self.service = LiveService(self.runtime, paper, exchange=market,
                                   clock=lambda: self.now, vault=Mock(supported=False))
        self.addCleanup(self.service.close)
        self.service.set_limits({"max_notional": 5000, "daily_loss": 500})
        self.identifier = self.service.create({"source_task_id": "offline", **CONFIG})["id"]
        self.service.task_action(self.identifier, "start")
        engine = LiveSignals(SOURCE, "0.01")
        engine.bootstrap([candle(i) for i in range(200)], 200 * HOUR)
        engine.on_bar(candle(200, 100, 95, 100, 94), 201 * HOUR)
        self.task = self.service.tasks[self.identifier]
        self.task.update(checkpoint=engine.snapshot(), validated=True)
        market.klines.return_value = [candle(201, 98, 100, 100.1, 97.9)]

    def prepare(self):
        self.service.tick()
        self.service._preparation.pending[SYMBOL, self.close].result(timeout=2)
        self.assertIsNotNone(self.task["checkpoint"]["setup"])
        self.exchange.klines.assert_not_called()
        self.exchange.book.assert_not_called()
        self.exchange.change_leverage.assert_not_called()
        self.exchange.ioc.assert_not_called()
        self.now = self.close + 300

    def test_closed_signal_reuses_brackets_and_journals_first_quote_separately(self):
        self.prepare()
        self.exchange.book.side_effect = lambda symbol: {"T": self.now, "asks": [["101", "10"]]}
        self.service.tick()
        self.exchange.ioc.assert_not_called()
        self.assertEqual(self.task["signal"]["close_ms"], self.close)
        self.assertEqual(self.exchange.klines.call_args.kwargs["end_ms"], self.close - 1)
        self.now += 700
        self.exchange.book.side_effect = lambda symbol: {"T": self.now, "asks": [["99", "10"]]}
        self.service.tick()
        self.exchange.ioc.assert_called_once()
        self.exchange.brackets.assert_called_once_with(SYMBOL)
        events = self.service.detail(self.identifier)["events"]
        self.assertEqual([(ev["type"], ev["data"]["elapsed_ms"]) for ev in events
                          if ev["type"] in ("entry_quote", "entry_submit")],
                         [("entry_submit", 1000), ("entry_quote", 300)])

    def test_stream_close_while_flat_audit_is_not_due_checks_risk_and_submits(self):
        self.stream_close()
        self.assertFalse(self.service._refresh.audit_due(self.task, self.now))
        self.exchange.reset_mock()
        self.service.tick(scheduled=True)
        self.exchange.klines.assert_not_called()
        self.exchange.book.assert_not_called()
        for method in (self.exchange.income, self.exchange.position_mode, self.exchange.account,
                       self.exchange.positions, self.exchange.open_orders, self.exchange.open_algos,
                       self.exchange.symbol_config, self.exchange.ioc):
            method.assert_called_once()

    def test_new_exchange_margin_settings_override_preparation(self):
        self.prepare()
        self.exchange.symbol_config.return_value = dict(self.exchange.symbol_config.return_value, marginType="CROSSED")
        self.service.tick()
        self.exchange.ioc.assert_not_called()
        self.assertEqual(self.task["control"], "blocked")

    def test_missing_close_preserves_setup_then_recovers(self):
        self.prepare()
        key = self.exchange.klines.return_value
        self.exchange.klines.return_value = []
        self.service.tick()
        self.exchange.ioc.assert_not_called()
        self.assertIsNotNone(self.task["checkpoint"]["setup"])
        self.exchange.klines.return_value = key
        self.service.tick()
        self.exchange.ioc.assert_called_once()

    def test_failed_preparation_uses_fresh_reads(self):
        self.exchange.brackets.side_effect = ExchangeError("offline")
        self.service.tick()
        with self.assertRaises(ExchangeError):
            self.service._preparation.pending[SYMBOL, self.close].result(timeout=2)
        self.exchange.brackets.side_effect = None
        self.now = self.close + 100
        self.service.tick()
        self.exchange.ioc.assert_called_once()
        self.assertEqual(self.exchange.brackets.call_count, 2)

    def test_restart_rechecks_partial_minute_and_finds_intervening_exit(self):
        self.prepare()
        self.now = self.close + 121_000
        self.exchange.book.side_effect = lambda symbol: {"T": self.now, "asks": [["101", "10"]]}
        self.service.tick()
        self.service.close()
        self.service = LiveService(self.runtime, Mock(), exchange=self.exchange,
                                   clock=lambda: self.now, vault=Mock(supported=False))
        self.addCleanup(self.service.close)
        self.now += 60_000
        self.exchange.mark_history.side_effect = lambda *args: mark_history(*args, high="125")
        self.service.tick()
        self.assertEqual(self.exchange.mark_history.call_args.args, (SYMBOL, self.close + 120_000, self.now))
        self.assertIsNone(self.service.detail(self.identifier)["task"]["signal"])
        self.exchange.ioc.assert_not_called()

    def stream_close(self, *, price="99"):
        from app.paper_trading.backend.live_feed import LiveFeed
        from app.paper_trading.tests.test_live_feed import Readers, frame

        self.prepare()
        readers = Readers()
        self.service.feed = LiveFeed("demo", self.service.clock, self.service._wake, readers)
        self.service.feed.sync([(SYMBOL, "1h")])
        for kind in ("bar", "mark", "book"):
            channel = readers.channel("public" if kind == "book" else "market")
            self.assertTrue(channel.push(frame(kind, self.now, price=price if kind == "book" else "100")))
        self.exchange.account.reset_mock()
        return readers

    def test_streamed_close_keeps_private_reconciliation_and_mark_history(self):
        self.stream_close()
        self.service.tick()
        self.exchange.klines.assert_not_called()
        self.exchange.book.assert_not_called()
        self.exchange.mark.assert_not_called()
        self.exchange.account.assert_called_once()
        self.exchange.mark_history.assert_called_once()
        self.exchange.ioc.assert_called_once()
        self.assertEqual(self.task["signal"]["candle_source"], "WS")

    def test_lost_stream_uses_rest_without_skipping_mark_history(self):
        readers = self.stream_close()
        readers.channel("market").disconnect()
        readers.channel("public").disconnect()
        self.service.tick()
        self.exchange.klines.assert_called_once()
        self.exchange.mark.assert_called_once()
        self.exchange.book.assert_called_once()
        self.exchange.mark_history.assert_called_once()
        self.exchange.ioc.assert_called_once()

    def test_historical_stop_wins_against_good_websocket_quote(self):
        self.stream_close()
        self.exchange.mark_history.side_effect = lambda *args: mark_history(*args, low="50")
        self.service.tick()
        self.exchange.ioc.assert_not_called()
        self.assertIsNone(self.task["signal"])

    def test_streamed_signal_captures_tolerance_and_rechecks_after_price_change(self):
        from app.paper_trading.tests.test_live_feed import frame
        self.service.configure(self.identifier, {"entry_tolerance_bps": 4})
        readers = self.stream_close(price="100.04")
        public = readers.channel("public")

        def moved(symbol):
            public.push(frame("book", self.now, price="100.05", update=11))
            return self.exchange.symbol_config.return_value

        self.exchange.symbol_config.side_effect = moved
        self.service.tick(scheduled=True)
        self.exchange.symbol_config.assert_called()
        self.exchange.ioc.assert_not_called()
        self.assertEqual(self.task["status"], "waiting")
        self.service.configure(self.identifier, {"entry_tolerance_bps": 0})
        self.assertEqual(self.task["signal"]["config"]["entry_tolerance_bps"], 4)
        self.exchange.symbol_config.side_effect = None
        self.service._wake.clear()
        public.push(frame("book", self.now, price="100.04", update=12))
        self.assertTrue(self.service._wake.is_set())
        self.service.tick(scheduled=True)
        self.exchange.ioc.assert_called_once()
        self.assertEqual(str(self.exchange.ioc.call_args.args[3]), "100.04")

    def test_moved_price_during_risk_review_is_checked_again(self):
        from app.paper_trading.tests.test_live_feed import frame
        readers = self.stream_close()

        def moved(symbol):
            readers.channel("public").push(frame("book", self.now, price="101", update=11))
            return self.exchange.symbol_config.return_value

        self.exchange.symbol_config.side_effect = moved
        self.service.tick()
        self.exchange.ioc.assert_not_called()
