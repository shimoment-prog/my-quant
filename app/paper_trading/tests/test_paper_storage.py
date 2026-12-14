"""Regression tests for the paper-trading SQLite checkpoint and history."""

import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app.paper_trading.backend.storage import Store


def trade(identifier, exit_time_ms, net_pnl):
    return {"id": identifier, "status": "closed", "exit_time_ms": exit_time_ms,
            "net_pnl": net_pnl, "audit": {"trigger": "收盘信号"}}


def equity_point(stamp, amount):
    return {"time": stamp, "equity": amount}


def candle(open_time_ms, close):
    return {"open_time_ms": open_time_ms, "close_time_ms": open_time_ms + 59_999,
            "open": 100, "high": 110, "low": 90, "close": close, "volume": 1,
            "indicators": {"sma": 100.25}}


class PaperStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"

    def test_legacy_checkpoint_is_reconstructed_exactly_across_restarts(self):
        task = {"id": "legacy", "name": "原有任务", "status": "running"}
        state = {"schema_version": 1, "last_trade_id": 2000, "cash": 1005.125,
                 "position": {"id": "legacy-11", "status": "open", "entry_time_ms": 4000},
                 "trades": [trade("legacy-9", 2000, 9.25), trade("legacy-10", 2000, -4.125)],
                 "equity": [equity_point(1, 1000), equity_point(2, 1005.125)],
                 "bars": [candle(60_000, 102), candle(120_000, 103)], "last_bar_close_ms": 179_999,
                 "indicator_state": {"ema": {"value": 103, "previous": 102}}}
        draft = {"id": "draft", "name": "草稿"}
        draft_state = {"schema_version": 1, "position": None, "cash": 2000, "trades": [], "equity": [],
                       "bars": [], "last_bar_close_ms": None}
        chart_only = [dict(candle(0, 101), context_only=True), dict(candle(180_000, 104), context_only=True)]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, document TEXT NOT NULL, state TEXT NOT NULL)")
            db.executemany("INSERT INTO tasks VALUES (?, ?, ?)",
                           [(doc["id"], json.dumps(doc), json.dumps(snapshot))
                            for doc, snapshot in ((task, state), (draft, draft_state))])
            db.execute("CREATE TABLE candles (task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, "
                       "open_time_ms INTEGER NOT NULL, document TEXT NOT NULL, PRIMARY KEY(task_id,open_time_ms))")
            db.executemany("INSERT INTO candles VALUES(?,?,?)", [(task["id"], bar["open_time_ms"], json.dumps(bar))
                                                                 for bar in chart_only])

        with closing(Store(self.path)) as store:
            saved_tasks = store.load_tasks()
            self.assertEqual(saved_tasks, [(task, state), (draft, draft_state)])
            for document, snapshot in saved_tasks:
                store.save(document, snapshot)
            raw = store.db.execute("SELECT state FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
            stored_checkpoint = json.loads(raw)
            self.assertNotIn("bars", stored_checkpoint)
            self.assertNotIn("equity", stored_checkpoint)

        for _ in range(2):
            with closing(Store(self.path)) as store:
                self.assertEqual(store.load_tasks(), [(task, state), (draft, draft_state)])
                self.assertEqual(store.candles(task["id"]), ([chart_only[0], *state["bars"], chart_only[1]], False))

    def test_same_second_equity_replaces_the_last_point_and_tasks_are_isolated(self):
        first, second = {"id": "one", "name": "任务一"}, {"id": "two", "name": "任务二"}
        first_state = {"cash": 1010, "trades": [trade("one-1", 3100, 10)],
                       "equity": [equity_point(2, 1000), equity_point(3, 1010)]}
        second_state = {"cash": 1990, "trades": [trade("two-1", 3100, -10)],
                        "equity": [equity_point(3, 1990)]}
        revised_state = copy.deepcopy(first_state)
        revised_state.update(cash=1020, last_trade_id=33)
        revised_state["equity"][-1] = equity_point(3, 1020)
        with closing(Store(self.path)) as store:
            store.save(first, first_state)
            store.save(second, second_state)
            store.save(first, revised_state)
            store.save(first, revised_state)

        with closing(Store(self.path)) as store:
            self.assertEqual(store.load_tasks(), [(first, revised_state), (second, second_state)])
            store.delete("one")
            self.assertEqual(store.load_tasks(), [(second, second_state)])
            store.save(first, {"cash": 1000, "trades": [], "equity": []})
            self.assertEqual(store.load_tasks()[-1], (first, {"cash": 1000, "trades": [], "equity": []}))

    def test_save_failure_rolls_back_checkpoint_history_events_and_candles(self):
        task = {"id": "one", "name": "原任务"}
        prior = {"cash": 1000, "last_trade_id": 1, "trades": [], "equity": [equity_point(1, 1000)]}
        old_candle = {"open_time_ms": 0, "close": "100"}
        old_event = {"time_ms": 1000, "type": "task_created", "message": "原始日志"}
        updated_task = {**task, "name": "改名后"}
        updated = {"cash": 1005, "last_trade_id": 2, "trades": [trade("one-1", 2000, 5)],
                   "equity": [*prior["equity"], equity_point(2, 1005)]}
        new_event = {"time_ms": 2000, "type": "exit_fill", "message": "新增日志"}
        new_candles = [{**old_candle, "close": "103"}, {"open_time_ms": 60_000, "close": "105"}]

        with closing(Store(self.path)) as store:
            store.save(task, prior, [old_event], [old_candle])
            with store.db:
                store.db.executescript("""
                    CREATE TRIGGER reject_new_candle BEFORE INSERT ON candles
                    WHEN NEW.open_time_ms = 60000
                    BEGIN SELECT RAISE(ABORT, 'forced test failure'); END;
                """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "forced test failure"):
                store.save(updated_task, updated, [new_event], new_candles)
            self.assertEqual(store.load_tasks(), [(task, prior)])
            self.assertEqual(store.candles("one"), ([old_candle], False))
            self.assertEqual([event["message"] for event in store.logs("one")], ["原始日志"])

            with store.db:
                store.db.execute("DROP TRIGGER reject_new_candle")
            store.save(updated_task, updated, [new_event], new_candles)

        with closing(Store(self.path)) as store:
            self.assertEqual(store.load_tasks(), [(updated_task, updated)])
            self.assertEqual(store.candles("one"), (new_candles, False))
            self.assertEqual([event["message"] for event in store.logs("one")], ["新增日志", "原始日志"])

    def test_routine_save_leaves_existing_candle_and_equity_rows_untouched(self):
        task = {"id": "one", "name": "任务"}
        existing_candle = candle(60_000, 102)
        new_candle = candle(120_000, 103)
        initial = {"cash": 1000, "bars": [existing_candle], "last_bar_close_ms": 119_999,
                   "equity": [equity_point(1, 1000), equity_point(2, 1001)]}
        update = {**initial, "cash": 1002, "bars": [existing_candle, new_candle],
                  "last_bar_close_ms": 179_999, "equity": [*initial["equity"], equity_point(3, 1002)]}
        with closing(Store(self.path)) as store:
            store.save(task, initial, candles=[existing_candle])
            writes = []
            store.db.set_trace_callback(writes.append)
            try:
                store.save(task, {**initial, "last_trade_id": 1})
                store.save(task, update, candles=[new_candle])
            finally:
                store.db.set_trace_callback(None)
            history_writes = [sql.lower() for sql in writes if
                              sql.lstrip().lower().startswith(("insert", "replace", "update")) and
                              ("candles" in sql.lower() or "equity_points" in sql.lower())]
            self.assertEqual(len(history_writes), 2)
            self.assertEqual(sum("candles" in sql for sql in history_writes), 1)
            self.assertEqual(sum("equity_points" in sql for sql in history_writes), 1)

        with closing(Store(self.path)) as store:
            self.assertEqual(store.load_tasks(), [(task, update)])

    def test_equity_window_limits_rows_without_losing_the_newest_point(self):
        task = {"id": "one", "name": "任务"}
        initial = {"equity": [equity_point(stamp, 1000 + stamp / 10) for stamp in range(10_000)]}
        updated = {"equity": [*initial["equity"][1:], equity_point(10_000, 2000.25)]}
        with closing(Store(self.path)) as store:
            store.save(task, initial)
            store.save(task, updated)
            rows = store.db.execute("SELECT COUNT(*), MIN(time_s), MAX(time_s) FROM equity_points").fetchone()
            self.assertEqual(rows, (10_000, 1, 10_000))

        with closing(Store(self.path)) as store:
            self.assertEqual(store.load_tasks(), [(task, updated)])


if __name__ == "__main__":
    unittest.main()
