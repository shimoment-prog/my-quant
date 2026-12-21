"""Offline checks for nonblocking, bounded history recovery."""

import threading
import unittest
from unittest.mock import Mock

from app.paper_trading.backend.live_recovery import RecoveryReads


class RecoveryReadsTests(unittest.TestCase):
    def setUp(self):
        self.wake = threading.Event()
        self.reads = RecoveryReads(self.wake)
        self.addCleanup(self.reads.close)
        self.started = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def slow(self, value, *, started=None):
        (started or self.started).set()
        if not self.release.wait(3):
            raise TimeoutError("blocked test worker")
        return value

    def test_identical_polls_share_one_read_and_one_completion(self):
        key = ("marks", 0, 60_000)
        read = Mock(side_effect=self.slow)
        self.assertIsNone(self.reads.poll("a", key, read, "first"))
        self.assertTrue(self.started.wait(1))
        for _ in range(100):
            self.assertIsNone(self.reads.poll("a", key, read, "duplicate"))
        self.assertFalse(self.reads.consume_wake())
        self.release.set()
        self.assertTrue(self.wake.wait(1))
        self.wake.clear()
        self.assertTrue(self.reads.consume_wake())
        self.assertFalse(self.reads.consume_wake())
        self.assertEqual(self.reads.poll("a", key, read).result(), "first")
        read.assert_called_once_with("first")
        self.assertIsNone(self.reads.poll("a", key, read, "fresh"))
        self.assertTrue(self.wake.wait(1))
        self.assertEqual(self.reads.poll("a", key, read).result(), "fresh")

    def test_clock_changes_only_queue_latest_range_and_discard_old_result(self):
        self.reads.poll("a", ("marks", 1), self.slow, "old")
        self.assertTrue(self.started.wait(1))
        new = Mock(side_effect=lambda n: n)
        for end in range(2, 201):
            self.assertIsNone(self.reads.poll("a", ("marks", end), new, end))
        new.assert_not_called()
        self.release.set()
        self.assertTrue(self.wake.wait(1))
        self.assertEqual(self.reads.poll("a", ("marks", 200), new).result(), 200)
        new.assert_called_once_with(200)

    def test_failure_is_returned_once_and_isolated_from_other_read(self):
        self.reads.poll("a", ("marks",), self.slow, "old")
        self.assertTrue(self.started.wait(1))
        error = Mock(side_effect=ValueError("missing bars"))
        self.reads.poll("a", ("candles",), error)
        self.assertTrue(self.wake.wait(1))
        with self.assertRaisesRegex(ValueError, "missing bars"):
            self.reads.poll("a", ("candles",), error).result()
        self.reads.discard("a", "candles")
        self.wake.clear()
        self.release.set()
        self.assertTrue(self.wake.wait(1))
        self.assertEqual(self.reads.poll("a", ("marks",), self.slow).result(), "old")

    def test_discard_then_reuse_identical_key_never_publishes_obsolete_data(self):
        self.reads.poll("a", ("marks",), self.slow, "old")
        self.assertTrue(self.started.wait(1))
        self.reads.discard("a")
        self.reads.poll("a", ("marks",), self.slow, "new")
        self.release.set()
        self.assertTrue(self.wake.wait(1))
        self.assertEqual(self.reads.poll("a", ("marks",), self.slow).result(), "new")

    def test_close_does_not_wait_or_start_a_queued_read(self):
        second = threading.Event()
        self.reads.poll("a", ("marks",), self.slow, "one")
        self.reads.poll("b", ("marks",), self.slow, "two", started=second)
        self.assertTrue(self.started.wait(1) and second.wait(1))
        queued = Mock()
        self.reads.poll("c", ("marks",), queued)
        self.reads.close()
        self.release.set()
        self.assertIsNone(self.reads.poll("a", ("marks",), queued))
        self.assertFalse(self.reads.consume_wake())
        self.assertFalse(self.wake.is_set())
        queued.assert_not_called()
