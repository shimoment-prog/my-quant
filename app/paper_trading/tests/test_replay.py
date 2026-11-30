"""Chronological account recovery using offline exchange candles and trades."""
import copy
import threading
import unittest

from app.paper_trading.backend.engine import PaperEngine
from app.paper_trading.backend.market import MarketDataError
from app.paper_trading.backend.replay import replay
from app.paper_trading.tests.test_engine import (
    FILTERS, STEP, candle, config, fake_position,
)


POLICY = {"manual_paused": False, "end_requested": False, "end_action": None}


def boot(cfg=None):
    engine = PaperEngine(cfg or config())
    engine.bootstrap([candle(i) for i in range(200)], FILTERS, 200 * STEP)
    return engine


def quote(stamp, price, identifier):
    return {"timestamp_ms": stamp, "price": str(price), "trade_id": identifier,
            "received_ms": 999 * STEP, "source": "rest_agg_trades"}


class HistoryClient:
    def __init__(self, bars=(), quotes=(), fail_after=None):
        self.bars, self.quotes = list(bars), list(quotes)
        self.fail_after = fail_after

    def klines(self, _symbol, _interval, limit=1500, start_ms=None, end_ms=None):
        return [copy.deepcopy(row) for row in self.bars
                if (start_ms is None or row["open_time_ms"] >= start_ms)
                and (end_ms is None or row["open_time_ms"] <= end_ms)][:limit]

    def iter_agg_trades(self, _symbol, start_ms, end_ms, after_id=None, stop_event=None):
        count = 0
        for row in self.quotes:
            if not start_ms <= row["timestamp_ms"] <= end_ms:
                continue
            if after_id is not None and row["trade_id"] <= after_id:
                continue
            if self.fail_after is not None and count >= self.fail_after:
                raise MarketDataError("history page unavailable")
            yield copy.deepcopy(row)
            count += 1


def economically_equal(snapshot):
    """Replay provenance differs; every broker/indicator/account field must agree."""
    if isinstance(snapshot, dict):
        return {key: economically_equal(value) for key, value in snapshot.items()
                if key not in {"entry_origin", "exit_origin"}}
    if isinstance(snapshot, list):
        return [economically_equal(value) for value in snapshot]
    return snapshot


def run_continuously(engine, bars, quotes, end_ms):
    # Independent reference schedule: close confirmations precede prices at
    # the same exchange millisecond, and prices keep their aggregate ID order.
    timeline = [(row["close_time_ms"] + 1, 0, index, row)
                for index, row in enumerate(bars) if row["close_time_ms"] + 1 <= end_ms]
    timeline += [(row["timestamp_ms"], 1, row["trade_id"], row)
                 for row in quotes if row["timestamp_ms"] <= end_ms]
    for stamp, kind, _identifier, row in sorted(timeline):
        if kind == 0:
            engine.on_bar(row, stamp)
        else:
            engine.on_quote(float(row["price"]), stamp, row["trade_id"], stamp)


class ReplayTests(unittest.TestCase):
    def recover(self, engine, client, end_ms, start_ms=None, after_id=None,
                policy=None, controls=(), stop_event=None):
        return replay(engine, client, start_ms if start_ms is not None else 200 * STEP,
                      end_ms, after_id, policy or POLICY, list(controls),
                      stop_event or threading.Event(), recovered_at_ms=999 * STEP)

    def test_multiple_trades_match_uninterrupted_account_and_indicator_state(self):
        original = boot()
        baseline = original.snapshot()
        bars = [candle(i, high=103, low=97) for i in range(200, 205)]
        quotes = [quote(201 * STEP, 100, 1), quote(201 * STEP + 1, 102, 2),
                  quote(202 * STEP, 100, 3), quote(203 * STEP, 100, 4),
                  quote(203 * STEP + 1, 98, 5), quote(204 * STEP, 100, 6),
                  quote(205 * STEP, 100, 7)]
        continuous = PaperEngine(original.config, baseline)
        run_continuously(continuous, bars, quotes, 205 * STEP)
        recovered = PaperEngine(original.config, baseline)
        result = self.recover(recovered, HistoryClient(bars, quotes), 205 * STEP)
        self.assertEqual(economically_equal(recovered.snapshot()), continuous.snapshot())
        self.assertEqual(original.snapshot(), baseline)
        account = recovered.account_view()
        self.assertEqual(account["closed_count"], 2)
        self.assertEqual(account["winning_count"], 1)
        self.assertEqual(account["losing_count"], 1)
        self.assertAlmostEqual(account["balance"], 9985.005)
        self.assertAlmostEqual(account["fees_paid"], 4.995)
        self.assertAlmostEqual(account["realized_pnl"], -13.995)
        self.assertEqual(account["margin_used"], 200)
        self.assertEqual(recovered.state["sequence"], 3)
        self.assertEqual(result["quote_count"], len(quotes))
        self.assertEqual(len(result["candles"]), 5)
        self.assertGreater(account["max_drawdown_percent"], 0)
        self.assertTrue(recovered.state["equity"])
        for trade in recovered.state["trades"]:
            self.assertEqual(trade["entry_origin"]["mode"], "historical_replay")
            self.assertEqual(trade["exit_origin"]["mode"], "historical_replay")

    def test_existing_pending_order_survives_and_fills_at_same_boundary(self):
        engine = boot()
        engine.on_bar(candle(200), 201 * STEP)
        self.assertIsNotNone(engine.state["pending_order"])
        self.recover(engine, HistoryClient(quotes=[quote(201 * STEP, 100.1, 10)]),
                     201 * STEP, start_ms=201 * STEP)
        self.assertEqual(engine.state["position"]["entry_fill"], 100.1)
        self.assertEqual(engine.state["position"]["entry_time_ms"], 201 * STEP)
        self.assertIsNone(engine.state["pending_order"])

    def test_existing_position_resolves_same_candle_bracket_by_trade_order(self):
        for side, prices, reason, exit_price in [
                (1, [94, 108], "stop", 94), (1, [108, 94], "target", 107.5),
                (-1, [106, 92], "stop", 106), (-1, [92, 106], "target", 92.5)]:
            with self.subTest(side=side, prices=prices):
                engine = boot()
                fake_position(engine, side=side)
                quotes = [quote(200 * STEP + 10 + i, value, 10 + i)
                          for i, value in enumerate(prices)]
                self.recover(engine, HistoryClient(quotes=quotes), 200 * STEP + 100)
                self.assertEqual(len(engine.state["trades"]), 1)
                trade = engine.state["trades"][0]
                self.assertEqual(trade["exit_reason"], reason)
                self.assertEqual(trade["exit_fill"], exit_price)
                self.assertIsNone(engine.state["position"])
                self.assertNotIn("entry_origin", trade)
                self.assertEqual(trade["exit_origin"]["mode"], "historical_replay")

    def test_same_millisecond_trade_ids_fill_then_exit_once(self):
        engine = boot()
        quotes = [quote(201 * STEP, 100, 10), quote(201 * STEP, 102, 11)]
        self.recover(engine, HistoryClient([candle(200)], quotes), 201 * STEP)
        self.assertEqual(engine.state["sequence"], 1)
        trade = engine.state["trades"][0]
        self.assertEqual(trade["entry_time_ms"], trade["exit_time_ms"])
        self.assertEqual(trade["exit_reason"], "target")
        baseline = engine.snapshot()
        self.recover(engine, HistoryClient(quotes=quotes), 201 * STEP,
                     start_ms=201 * STEP, after_id=11)
        self.assertEqual(engine.snapshot(), baseline)

    def test_pause_and_resume_apply_at_command_time_not_gap_start(self):
        engine = boot()
        bars = [candle(i) for i in range(200, 205)]
        quotes = [quote(201 * STEP, 100, 1), quote(201 * STEP + 1, 102, 2),
                  quote(203 * STEP, 100, 3), quote(205 * STEP, 100, 4)]
        controls = [{"id": 1, "time_ms": 201 * STEP + 2, "action": "pause"},
                    {"id": 2, "time_ms": 204 * STEP + 1, "action": "resume"}]
        result = self.recover(engine, HistoryClient(bars, quotes), 205 * STEP,
                              controls=controls)
        self.assertEqual(len(engine.state["trades"]), 1)
        self.assertEqual(engine.state["trades"][0]["entry_time_ms"], 201 * STEP)
        self.assertEqual(engine.state["position"]["entry_time_ms"], 205 * STEP)
        self.assertEqual(result["applied_controls"], [1, 2])
        self.assertFalse(result["policy"]["manual_paused"])

    def test_initial_manual_pause_blocks_entries_but_keeps_protective_exits(self):
        engine = boot()
        fake_position(engine)
        rows = [candle(200), candle(201)]
        quotes = [quote(200 * STEP + 1, 94, 10), quote(202 * STEP, 100, 11)]
        result = self.recover(engine, HistoryClient(rows, quotes), 202 * STEP,
                              policy={**POLICY, "manual_paused": True})
        self.assertEqual(engine.state["trades"][0]["exit_reason"], "stop")
        self.assertIsNone(engine.state["position"])
        self.assertIsNone(engine.state["pending_order"])
        self.assertTrue(result["policy"]["manual_paused"])

    def test_close_command_uses_first_quote_after_actual_command_time(self):
        engine = boot()
        fake_position(engine)
        quotes = [quote(200 * STEP + 10, 100.2, 10), quote(200 * STEP + 30, 100.5, 11)]
        result = self.recover(engine, HistoryClient(quotes=quotes), 200 * STEP + 100,
                              controls=[{"id": 1, "time_ms": 200 * STEP + 20, "action": "close"}])
        trade = engine.state["trades"][0]
        self.assertEqual(trade["exit_reason"], "manual_stop")
        self.assertEqual(trade["exit_time_ms"], 200 * STEP + 30)
        self.assertEqual(trade["exit_fill"], 100.5)
        self.assertTrue(result["stopped"])

    def test_stop_waits_for_existing_bracket_and_never_force_closes(self):
        engine = boot()
        fake_position(engine)
        quotes = [quote(200 * STEP + 10, 100.2, 10), quote(200 * STEP + 30, 101, 11),
                  quote(200 * STEP + 40, 108, 12), quote(201 * STEP, 100, 13)]
        result = self.recover(engine, HistoryClient([candle(200)], quotes), 201 * STEP,
                              controls=[{"id": 1, "time_ms": 200 * STEP + 20, "action": "stop"}])
        self.assertTrue(result["stopped"])
        self.assertEqual(engine.state["trades"][0]["exit_reason"], "target")
        self.assertEqual(engine.state["trades"][0]["exit_time_ms"], 200 * STEP + 40)
        self.assertEqual(result["quote_count"], 3)

    def test_stop_cancels_unfilled_entry_without_manufacturing_a_position(self):
        engine = boot()
        engine.on_bar(candle(200), 201 * STEP)
        result = self.recover(engine, HistoryClient(quotes=[quote(201 * STEP + 2, 100, 10)]),
                              201 * STEP + 10, start_ms=201 * STEP,
                              controls=[{"id": 1, "time_ms": 201 * STEP + 1, "action": "stop"}])
        self.assertTrue(result["stopped"])
        self.assertEqual(engine.state["trades"], [])
        self.assertIsNone(engine.state["pending_order"])
        self.assertEqual(engine.account_view()["balance"], 10000)

    def test_prices_are_never_synthesized_from_candle_extremes(self):
        engine = boot()
        fake_position(engine)
        result = self.recover(engine, HistoryClient([candle(200, high=150, low=50)]), 201 * STEP)
        self.assertEqual(result["quote_count"], 0)
        self.assertEqual(engine.state["trades"], [])
        self.assertIsNotNone(engine.state["position"])

    def test_page_failure_and_cancellation_leave_callers_original_snapshot_untouched(self):
        for canceled in (False, True):
            with self.subTest(canceled=canceled):
                original = boot()
                baseline = original.snapshot()
                private = PaperEngine(original.config, baseline)
                event = threading.Event()
                if canceled:
                    event.set()
                rows = [candle(200)]
                quotes = [quote(201 * STEP, 100, 10), quote(201 * STEP + 1, 102, 11)]
                client = HistoryClient(rows, quotes, fail_after=1)
                with self.assertRaises(MarketDataError):
                    self.recover(private, client, 201 * STEP + 2, stop_event=event)
                self.assertEqual(original.snapshot(), baseline)
                self.assertEqual(original.account_view()["balance"], 10000)

    def test_missing_candle_rejects_entire_private_recovery(self):
        original = boot()
        baseline = original.snapshot()
        private = PaperEngine(original.config, baseline)
        with self.assertRaisesRegex(MarketDataError, "历史K线"):
            self.recover(private, HistoryClient([candle(201)]), 202 * STEP)
        self.assertEqual(original.snapshot(), baseline)

    def test_all_four_exit_models_match_continuous_event_processing(self):
        cases = [
            ("rr15", [candle(200, 110)], [quote(200 * STEP + 1, 108, 10)], 201 * STEP, "target"),
            ("trail_ema", [candle(200, 110)],
             [quote(200 * STEP + 1, 108, 10), quote(201 * STEP, 101, 11)], 201 * STEP, "stop"),
            ("ema_slow", [candle(200, 110), candle(201, 105)],
             [quote(200 * STEP + 1, 108, 10), quote(202 * STEP, 105, 11)], 202 * STEP, "ema_slow_close"),
            ("ema_turn", [candle(200, 110), candle(201, 90)],
             [quote(200 * STEP + 1, 108, 10), quote(202 * STEP, 102, 11)], 202 * STEP, "ema_turn_close"),
        ]
        for mode, bars, quotes, end, reason in cases:
            with self.subTest(mode=mode):
                original = boot(config("code", mode))
                fake_position(original, mode=mode)
                continuous = PaperEngine(original.config, original.snapshot())
                recovered = PaperEngine(original.config, original.snapshot())
                run_continuously(continuous, bars, quotes, end)
                self.recover(recovered, HistoryClient(bars, quotes), end)
                self.assertEqual(economically_equal(recovered.snapshot()), continuous.snapshot())
                self.assertEqual(recovered.state["trades"][0]["exit_reason"], reason)


if __name__ == "__main__":
    unittest.main()
