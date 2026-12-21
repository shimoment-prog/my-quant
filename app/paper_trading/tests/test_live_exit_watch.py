"""Observe intraminute exits using local mark-price frames."""

import threading
import unittest

from app.paper_trading.backend.live_feed import LiveFeed, MARK_MS
from app.paper_trading.tests.test_live_feed import CLOSE, SYMBOL, Readers, frame


class ExitWatchTests(unittest.TestCase):
    def setUp(self):
        self.now = CLOSE + 100
        self.readers = Readers()
        self.wake = threading.Event()
        self.feed = LiveFeed("demo", lambda: self.now, self.wake, self.readers)
        self.addCleanup(self.feed.stop)
        self.feed.sync([(SYMBOL, "1h")])
        self.market = self.readers.channel("market")
        self.signal = {"close_ms": CLOSE, "stop": "95", "target": "105", "expiry_ms": CLOSE + 60_000}

    def push(self, price="100", advance=1000):
        self.now += advance
        self.assertTrue(self.market.push(frame("mark", self.now, price=price)))

    def monitor(self):
        return self.feed.monitor("task", SYMBOL, self.signal)

    def test_fresh_quotes_restore_continuity_and_skipped_samples_require_a_check(self):
        self.assertEqual(self.monitor(), "gap")
        self.push()
        self.assertEqual(self.monitor(), "gap")
        self.push()
        self.assertEqual(self.monitor(), "live")
        self.push(advance=2000)
        self.push()
        self.assertTrue(self.feed.exit_gap("task", self.signal))
        self.assertEqual(self.monitor(), "gap")
        self.assertEqual(self.monitor(), "live")
        self.assertFalse(self.feed.exit_gap("task", self.signal))
        self.now += MARK_MS + 1
        self.assertTrue(self.feed.exit_gap("task", self.signal))
        self.assertEqual(self.monitor(), "gap")
        self.assertFalse(self.wake.is_set())

    def test_transient_stop_latches_across_watches_clears_and_resubscription(self):
        self.push()
        self.monitor()
        self.feed.clear_watches()
        self.push("95")
        self.push()
        self.feed.acknowledge({})
        self.assertTrue(self.wake.is_set())
        self.assertEqual(self.feed.mark(SYMBOL, CLOSE)["markPrice"], "100")
        self.assertTrue(self.feed.exit_hit("task", self.signal))
        self.market.disconnect()
        self.feed.sync([(SYMBOL, "1h"), ("BTCUSDT", "1h")])
        self.assertEqual(self.monitor(), "hit")
        self.feed.clear_watches()
        self.feed.acknowledge({})
        self.assertFalse(self.wake.is_set())
        self.assertTrue(self.feed.exit_hit("task", self.signal))
        self.feed.retain_signals([])
        self.assertFalse(self.feed.exit_hit("task", self.signal))

    def test_latest_mark_arms_short_target_and_changed_trade_has_own_latch(self):
        self.signal.update(stop=105, target=95)
        self.push("95")
        self.assertEqual(self.monitor(), "hit")
        self.signal["target"] = 90
        self.assertFalse(self.feed.exit_hit("task", self.signal))
        self.assertEqual(self.monitor(), "gap")
        self.push("105")
        self.assertEqual(self.monitor(), "hit")
        self.signal.update(close_ms=self.now + 1)
        self.assertEqual(self.monitor(), "gap")
        self.assertFalse(self.feed.exit_hit("task", self.signal))

    def test_late_touch_does_not_overwrite_newer_quote_or_wake_twice(self):
        self.push()
        self.monitor()
        self.push()
        late = frame("mark", self.now - 500, price="106")
        self.assertTrue(self.market.push(late))
        self.assertEqual(self.monitor(), "hit")
        self.assertEqual(self.feed.mark(SYMBOL, CLOSE)["markPrice"], "100")
        self.assertTrue(self.wake.is_set())
        self.wake.clear()
        self.market.push(late)
        self.assertFalse(self.wake.is_set())

    def test_missing_malformed_or_reconnected_mark_requires_rest_even_after_recovery(self):
        self.push()
        self.monitor()
        self.readers.channel("public").disconnect()
        self.assertEqual(self.monitor(), "live")
        self.market.disconnect()
        self.push()
        self.assertEqual(self.monitor(), "gap")
        self.assertFalse(self.market.push(frame("mark", self.now, price="NaN")))
        self.push()
        self.assertTrue(self.feed.exit_gap("task", self.signal))
        self.assertEqual(self.monitor(), "gap")
        self.assertEqual(self.monitor(), "live")
        self.assertFalse(self.feed.exit_hit("task", self.signal))

    def test_concurrent_tasks_are_isolated_and_expired_frames_cannot_wake(self):
        other = dict(self.signal, stop="92", target="106")
        self.feed.monitor("other", SYMBOL, other)
        self.monitor()
        self.push("105")
        self.assertTrue(self.feed.exit_hit("task", self.signal))
        self.assertFalse(self.feed.exit_hit("other", other))
        self.feed.retain_signals(["other"])
        self.wake.clear()
        self.now = other["expiry_ms"]
        self.push("106", 0)
        self.assertFalse(self.feed.exit_hit("other", other))
        self.assertFalse(self.wake.is_set())
