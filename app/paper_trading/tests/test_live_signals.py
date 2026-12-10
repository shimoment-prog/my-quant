"""Confirm signal parity across an isolated, persisted live strategy run."""
import json
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from engine import INTERVAL_MS, KELTNER_STRATEGY_ID, PaperEngine
from live_signals import LiveSignals


HOUR = INTERVAL_MS["1h"]
CONFIG = {"symbol": "ETHUSDT", "interval": "1h",
          "strategy": {"id": KELTNER_STRATEGY_ID, "kind": "code", "params": {"max_adverse_di_points": 100}}}
FILTERS = {"tick_size": .01, "qty_step": .001, "min_qty": .001, "min_notional": 5}


def candle(index, opening=100, close=100, high=100.1, low=99.9):
    return {"open_time_ms": index * HOUR, "close_time_ms": (index + 1) * HOUR - 1,
            "open": opening, "close": close, "high": high, "low": low, "volume": 100}


class LiveSignalTests(unittest.TestCase):
    def setUp(self):
        self.warmup = [candle(index) for index in range(200)]
        self.live = LiveSignals(CONFIG, FILTERS["tick_size"])
        self.live.bootstrap(self.warmup, 200 * HOUR)

    def test_same_long_and_short_intents_as_paper_after_restart(self):
        for side in ("long", "short"):
            with self.subTest(side=side):
                live = LiveSignals(CONFIG, FILTERS["tick_size"], self.live.snapshot())
                paper = PaperEngine(CONFIG)
                paper.bootstrap(self.warmup, FILTERS, 200 * HOUR)
                trigger = (candle(200, 100, 95, 100, 94) if side == "long"
                           else candle(200, 100, 105, 106, 100))
                key = (candle(201, 98, 100, 100.1, 97.9) if side == "long"
                       else candle(201, 102, 100, 102.1, 99.9))
                self.assertIsNone(live.on_bar(trigger, 201 * HOUR))
                paper.on_bar(trigger, 201 * HOUR)
                live = LiveSignals(CONFIG, ".01", json.loads(json.dumps(live.snapshot())))
                intent = live.on_bar(key, 202 * HOUR)
                paper_events = paper.on_bar(key, 202 * HOUR)
                expected = next(event["data"] for event in paper_events if event["type"] == "entry_signal")
                self.assertEqual(intent.side, side)
                self.assertEqual(intent.close_ms, expected["signal_time_ms"])
                self.assertEqual(intent.reference, expected["entry_reference"])
                self.assertEqual(intent.stop, expected["initial_stop"])
                self.assertEqual(intent.target, expected["target"])
                self.assertEqual(intent.di_gap, expected["audit"]["di_gap"])
                self.assertEqual(intent.adx, expected["audit"]["adx"])
                self.assertEqual(live.chart(), paper.view()["chart"])
                self.assertIsNone(live.on_bar(key, 202 * HOUR))
                with self.assertRaises(FrozenInstanceError):
                    intent.target = 1

    def test_gap_or_future_bar_keeps_checkpoint_and_paused_bar_clears_setup(self):
        trigger = candle(200, 100, 95, 100, 94)
        before = self.live.snapshot()
        with self.assertRaises(ValueError):
            self.live.on_bar(trigger, 201 * HOUR - 1)
        with self.assertRaises(ValueError):
            self.live.on_bar(candle(201), 202 * HOUR)
        self.assertEqual(self.live.snapshot(), before)
        self.live.on_bar(trigger, 201 * HOUR)
        self.assertIsNotNone(self.live.snapshot()["setup"])
        key = candle(201, 98, 100, 100.1, 97.9)
        self.assertIsNone(self.live.on_bar(key, 202 * HOUR, allow_entries=False))
        self.assertIsNone(self.live.snapshot()["setup"])
        self.assertEqual(self.live.last_close_ms, 202 * HOUR)


if __name__ == "__main__":
    unittest.main()
