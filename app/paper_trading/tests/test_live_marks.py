"""Offline checks of the persisted live mark-price cursor."""
import json
import unittest
from unittest.mock import Mock

from app.paper_trading.backend.binance_execution import ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.live_marks import MARK_CURSOR_KEY, MINUTE_MS, MarkDataUnavailable, checked_marks
from app.paper_trading.tests.test_live import SYMBOL, mark_history


class LiveMarksTests(unittest.TestCase):
    def setUp(self):
        self.exchange = Mock()
        self.exchange.mark_history.side_effect = mark_history
        self.signal = {"close_ms": 0, "stop": 90, "target": 110}

    def check(self, now):
        return checked_marks(self.exchange, SYMBOL, self.signal, now)

    def test_recheck_partial_minute_and_catch_up_after_restart(self):
        now = 599 * MINUTE_MS + 5_000
        self.assertEqual(len(self.check(now)), 600)
        self.assertEqual(self.signal[MARK_CURSOR_KEY], 599 * MINUTE_MS)
        self.assertEqual(len(self.check(now + 1000)), 1)
        self.assertEqual(len(self.check(now + MINUTE_MS)), 2)
        self.signal = json.loads(json.dumps(self.signal))
        later = now + 12 * MINUTE_MS
        self.assertEqual(len(self.check(later)), 12)
        self.exchange.mark_history.assert_called_with(SYMBOL, 600 * MINUTE_MS, later)

    def test_stop_or_target_touched_in_partial_minute_is_checked_again_when_closed(self):
        for stop, target in [(90, 110), (110, 90)]:
            for high, low in [("110", "95"), ("105", "90")]:
                with self.subTest(stop=stop, high=high):
                    self.signal = {"close_ms": 0, "stop": stop, "target": target}
                    self.exchange.mark_history.side_effect = mark_history
                    self.check(MINUTE_MS + 1000)
                    self.exchange.mark_history.side_effect = lambda *args: mark_history(*args, high=high, low=low)
                    rows = self.check(2 * MINUTE_MS + 1000)
                    self.assertEqual(rows[0][2:4], [high, low])
                    self.assertEqual(self.signal[MARK_CURSOR_KEY], MINUTE_MS)

    def test_missing_duplicate_and_truncated_rows_leave_cursor_unchanged(self):
        self.check(MINUTE_MS + 1)
        now = 2 * MINUTE_MS + 500
        first, last = mark_history(SYMBOL, MINUTE_MS, now)
        self.exchange.mark_history.side_effect = None
        for rows in ([], [first], [last], [first, first], [last, first], [first, last[:4]]):
            with self.subTest(rows=rows):
                self.exchange.mark_history.return_value = rows
                with self.assertRaises(MarkDataUnavailable):
                    self.check(now)
                self.assertEqual(self.signal[MARK_CURSOR_KEY], MINUTE_MS)
        self.exchange.mark_history.side_effect = mark_history
        self.check(now + 1)
        self.exchange.mark_history.assert_called_with(SYMBOL, MINUTE_MS, now + 1)

    def test_mark_history_gap_is_local_but_network_and_shutdown_errors_propagate(self):
        self.exchange.mark_history.side_effect = ExchangeError("币安标记价格 K 线存在缺口")
        with self.assertRaises(MarkDataUnavailable):
            self.check(1_000)
        for error in [ExchangeError("币安请求失败"), ExchangeRequestCancelled()]:
            self.exchange.mark_history.side_effect = error
            with self.assertRaises(type(error)):
                self.check(1_000)
        self.assertNotIn(MARK_CURSOR_KEY, self.signal)

    def test_invalid_cursor_rechecks_from_the_signal(self):
        for cursor in (123, -MINUTE_MS, 3 * MINUTE_MS, "60000"):
            self.signal[MARK_CURSOR_KEY] = cursor
            self.check(2 * MINUTE_MS)
            self.exchange.mark_history.assert_called_with(SYMBOL, 0, 2 * MINUTE_MS)
            self.assertEqual(self.signal[MARK_CURSOR_KEY], 2 * MINUTE_MS)

    def test_exact_signal_time_waits_for_first_mark_evidence(self):
        with self.assertRaises(MarkDataUnavailable):
            self.check(0)
        self.exchange.mark_history.assert_not_called()
