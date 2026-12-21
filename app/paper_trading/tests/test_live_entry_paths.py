"""Scheduled execution with a simulated exchange, clock and public streams."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from app.paper_trading.tests import test_live_schedule as scheduled, test_live_parallel_safety as parallel
from app.paper_trading.tests.test_live import SYMBOL, mark_history
from app.paper_trading.tests.test_live_feed import frame
from app.paper_trading.tests.test_live_signals import HOUR, candle


class EntryPathTests(unittest.TestCase):
    def setUp(self):
        case = self.case = scheduled.ScheduleTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.live = case.service
        self.task = case.task
        self.market = case.exchange
        self.task["config"]["signal_ttl_seconds"] = 36_000

    def tick(self):
        self.live.tick(scheduled=True)

    def start_wait(self):
        readers = self.case.stream_close(price="101")
        self.public, self.stream = readers.channel("public"), readers.channel("market")
        self.tick()
        self.assertEqual(self.task["status"], "waiting")

    def push(self, offset, quote="101", mark="100"):
        self.case.now = self.case.close + offset
        self.stream.push(frame("mark", self.case.now, price=mark))
        self.public.push(frame("book", self.case.now, price=quote, update=offset))

    def test_one_hour_wait_at_three_second_intervals_and_recheck_before_entry(self):
        self.start_wait()
        for second in range(1, 3600):
            self.push(second * 1000 + 300)
            if second % 3 == 0:
                self.tick()
        self.market.ioc.assert_not_called()
        self.market.book.assert_not_called()
        self.market.mark.assert_not_called()
        self.assertEqual(self.market.mark_history.call_count, 60)
        for index, call in enumerate(self.market.mark_history.call_args_list[1:]):
            start = self.case.close + index * 60_000
            self.assertEqual(call.args, (SYMBOL, start, start + 60_000))
        self.live._wake.clear()
        self.push(3_599_600, quote="99")
        self.assertTrue(self.live._wake.is_set())
        self.tick()
        self.market.mark_history.assert_called_with(SYMBOL, self.case.close + 59 * 60_000, self.case.now)
        self.market.ioc.assert_called_once()

    def test_new_signal_reads_risk_and_contract_before_history_finishes(self):
        self.case.stream_close()
        self.market.reset_mock()
        entered, release = threading.Event(), threading.Event()
        private = [threading.Event() for _ in range(3)]
        def slow_history(*args):
            entered.set()
            if not release.wait(3):
                raise TimeoutError()
            return mark_history(*args)
        self.market.mark_history.side_effect = slow_history
        for method, seen in zip((self.market.account, self.market.symbol_config, self.market.positions), private):
            method.side_effect = lambda *a, seen=seen, method=method: seen.set() or method.return_value
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(self.tick)
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(all(seen.wait(1) for seen in private))
                self.market.ioc.assert_not_called()
            finally:
                release.set()
            work.result(2)
        self.market.ioc.assert_called_once()
        self.market.account.assert_called_once()
        self.market.positions.assert_called_once()
        self.market.symbol_config.assert_called_once()

    def test_price_touch_and_reversal_between_ticks_cannot_be_lost(self):
        self.start_wait()
        self.push(1300, mark="125")
        self.push(2300, quote="99")
        self.tick()
        self.assertIsNone(self.task["signal"])
        self.market.ioc.assert_not_called()

    def test_exit_during_entry_risk_checks_stops_submission_even_after_price_returns(self):
        readers = self.case.stream_close()
        def update(symbol):
            for offset, value in [(100, "125"), (200, "100")]:
                readers.channel("market").push(frame("mark", self.case.now + offset, price=value))
            return self.market.symbol_config.return_value
        self.market.symbol_config.side_effect = update
        self.tick()
        self.market.ioc.assert_not_called()
        self.assertIsNone(self.task["signal"])

    def test_gap_in_stream_requires_rest_even_when_quote_is_unfavorable(self):
        self.start_wait()
        self.market.mark_history.side_effect = lambda *a: mark_history(*a, high="125")
        self.push(3300)
        self.tick()
        self.assertEqual(self.market.mark_history.call_count, 2)
        self.assertIsNone(self.task["signal"])
        self.market.ioc.assert_not_called()

    def test_missing_closed_minute_prevents_entry_until_history_is_repaired(self):
        self.start_wait()
        self.market.mark_history.return_value = []
        self.market.mark_history.side_effect = None
        self.push(60_300, quote="99")
        self.tick()
        self.assertEqual(self.task["status"], "recovering")
        self.market.ioc.assert_not_called()
        self.market.mark_history.side_effect = mark_history
        self.push(61_300, quote="99")
        self.tick()
        self.market.mark_history.assert_called_with(SYMBOL, self.case.close, self.case.now)
        self.market.ioc.assert_called_once()

    def test_long_recovery_is_nonblocking_and_never_uses_a_stale_quote(self):
        self.start_wait()
        self.push(3_000_300, quote="99")
        entered, release = threading.Event(), threading.Event()
        def slow_history(*args):
            entered.set()
            if not release.wait(3):
                raise TimeoutError()
            return mark_history(*args)
        self.market.mark_history.side_effect = slow_history
        self.live._wake.clear()
        with ThreadPoolExecutor(1) as pool:
            try:
                pool.submit(self.tick).result(1)
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.task["status"], "recovering")
                self.market.ioc.assert_not_called()
                self.push(3_001_300, quote="101")
                pool.submit(self.tick).result(1)
                self.assertEqual(self.market.mark_history.call_count, 2)
            finally:
                release.set()
        self.assertTrue(self.live._wake.wait(1))
        self.tick()
        self.market.mark_history.assert_called_with(SYMBOL, self.case.close + 3_000_000, self.case.now)
        self.market.ioc.assert_not_called()
        self.push(3_002_300, quote="99")
        self.tick()
        self.market.ioc.assert_called_once()

    def test_historical_touch_during_sleep_invalidates_recovered_signal(self):
        self.start_wait()
        self.push(500_000, quote="99")
        self.market.mark_history.side_effect = lambda *a: mark_history(*a, low="50")
        self.live._wake.clear()
        self.tick()
        self.assertTrue(self.live._wake.wait(1))
        self.tick()
        self.assertIsNone(self.task["signal"])
        self.market.ioc.assert_not_called()

    def test_gap_rebuilds_strategy_once_then_checks_all_missing_mark_minutes(self):
        self.case.now = self.case.close + HOUR + 300
        self.market.klines.return_value.append(candle(202))
        self.live._wake.clear()
        self.tick()
        self.assertTrue(self.live._wake.wait(1))
        self.assertEqual(self.task["checkpoint"]["last_close_ms"], self.case.close - HOUR)
        self.live._wake.clear()
        self.tick()
        self.assertTrue(self.live._wake.wait(1))
        self.assertEqual(self.task["checkpoint"]["last_close_ms"], self.case.close + HOUR)
        self.market.ioc.assert_not_called()
        self.tick()
        self.market.klines.assert_called_once()
        self.assertEqual([c.args[1:] for c in self.market.mark_history.call_args_list],
                         [(self.case.close, self.case.close + HOUR), (self.case.close + HOUR, self.case.now)])
        self.market.ioc.assert_called_once()

    def test_pause_before_history_completes_does_not_restore_discarded_signal(self):
        self.start_wait()
        self.push(3_000_300, quote="99")
        self.live._wake.clear()
        self.tick()
        self.assertTrue(self.live._wake.wait(1))
        self.live.task_action(self.case.identifier, "pause")
        self.live.task_action(self.case.identifier, "resume")
        self.tick()
        self.market.ioc.assert_not_called()
        self.assertIsNone(self.task["signal"])


class RecoveryPriorityTests(unittest.TestCase):
    def test_another_symbols_order_proceeds_while_gap_request_remains_stalled(self):
        case = parallel.ParallelLiveSafetyTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        task = case.service.tasks[case.add_task()]
        task["signal"]["close_ms"] -= 600_000
        case.add_task("BTCUSDT")
        blocked, release = threading.Event(), threading.Event()
        def history(symbol, start, end):
            if symbol == SYMBOL:
                blocked.set()
                if not release.wait(3):
                    raise TimeoutError()
            return mark_history(symbol, start, end)
        case.market.mark_history.side_effect = history
        with ThreadPoolExecutor(1) as pool:
            try:
                pool.submit(case.service.tick, scheduled=True).result(1)
                self.assertTrue(blocked.wait(1))
                case.market.ioc.assert_called_once()
                self.assertEqual(case.market.ioc.call_args.args[0], "BTCUSDT")
                self.assertIsNone(task.get("order"))
            finally:
                release.set()
