"""Account isolation, frozen rule versions, persistence and local HTTP checks."""
import copy
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from app.paper_trading.backend.service import Manager, MANUAL_TEMPLATE, DEFAULT_ACCOUNT, KELTNER_STRATEGY
from app.paper_trading.backend.engine import PaperEngine, _hash_config, validate_config
from app.paper_trading.backend.storage import Store
from app.paper_trading.backend.market import MarketDataError
from app.paper_trading.backend.trade_archive import TradeArchiveUnavailable
from app.paper_trading.server import handler_for

STEP = 60000


def bar(index, opened=100, closed=101, *, step=STEP):
    return {"open_time_ms": index * step, "close_time_ms": (index + 1) * step - 1,
            "open": str(opened), "close": str(closed), "high": str(max(opened, closed) + 1),
            "low": str(min(opened, closed) - 1), "volume": "10"}


def trade_quote(price, stamp, identifier):
    return {"price": str(price), "timestamp_ms": stamp, "trade_id": identifier,
            "received_ms": stamp + 1, "event_time_ms": stamp}


class Client:
    def __init__(self):
        self.bars = [bar(i) for i in range(200)]
        self.quotes = []
        self.clock = 200 * STEP + 1

    def symbols(self):
        return [{"symbol": "ETHUSDT", "base_asset": "ETH", "quote_asset": "USDT", **self.filters("ETHUSDT")}]

    def server_time(self):
        return self.clock

    def filters(self, _symbol):
        return dict(tick_size="0.01", qty_step="0.001", min_qty="0.001", min_notional="1", max_qty="1000")

    def klines(self, _symbol, _interval, limit=500, start_ms=None, end_ms=None):
        return [b for b in self.bars if (start_ms is None or b["open_time_ms"] >= start_ms)
                and (end_ms is None or b["open_time_ms"] <= end_ms)][-limit:]

    def iter_agg_trades(self, _symbol, start_ms, end_ms, after_id=None, stop_event=None):
        for quote in sorted(self.quotes, key=lambda item: (item["timestamp_ms"], item["trade_id"])):
            if stop_event is not None and stop_event.is_set():
                raise MarketDataError("fixture history cancelled")
            if start_ms <= quote["timestamp_ms"] <= end_ms and (after_id is None or int(quote["trade_id"]) > int(after_id)):
                yield copy.deepcopy(dict(quote, historical=True))


class Feed:
    created = []

    def __init__(self, symbol, interval, on_event, client=None):
        self.callback, self.stopped = on_event, False
        self.created.append(self)

    def start(self):
        self.callback("connection", {"status": "connecting", "message": "connecting", "received_ms": 1})
        self.callback("connection", {"status": "connected", "message": "connected", "received_ms": 2})

    def stop(self):
        self.stopped = True


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.db")
        self.client = Client()
        clock_patch = patch("app.paper_trading.backend.service.now_ms", side_effect=lambda: self.client.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        Feed.created = []
        self.manager = Manager(self.store, self.client, Feed, online=False, event_workers=False)
        definition = copy.deepcopy(MANUAL_TEMPLATE["definition"])
        definition["long"]["conditions"] = [{"op": "bullish"}]
        definition["short"]["enabled"] = False
        self.strategy = self.manager.save_strategy({"name": "阳线实验", "definition": definition})

    def tearDown(self):
        self.manager.shutdown()
        self.store.close()
        self.tmp.cleanup()

    def create(self, capital=1000, amount=50, start=True, *, interval="1m"):
        return self.manager.create({"name": "隔离实验", "symbol": "ETHUSDT", "interval": interval,
            "strategy": self.strategy, "account": {**DEFAULT_ACCOUNT, "initial_capital": capital,
                "order_amount": amount, "leverage": 2}, "start": start})["id"]

    def test_keltner_tasks_require_hourly_interval_except_legacy_drafts(self):
        body = {"name": "肯特纳逆势", "symbol": "ETHUSDT", "interval": "15m",
                "strategy": KELTNER_STRATEGY, "account": DEFAULT_ACCOUNT}
        with self.assertRaisesRegex(ValueError, "周期须为 1h"):
            self.manager.create(body)
        hourly = self.manager.create({**body, "interval": "1h"})
        with self.assertRaisesRegex(ValueError, "周期须为 1h"):
            self.manager.update(hourly["id"], body)
        with patch.dict(KELTNER_STRATEGY, {"default_interval": "15m"}):
            legacy = self.manager.create(body)
        renamed = self.manager.update(legacy["id"], {**body, "name": "旧草稿"})
        self.assertEqual(renamed["task"]["interval"], "15m")
        self.assertEqual(renamed["task"]["name"], "旧草稿")
        self.assertEqual(self.manager.update(legacy["id"], {**body, "interval": "1h"})["task"]["interval"], "1h")

    def test_wecom_live_signal_is_sent_only_for_the_enabled_task(self):
        hour_ms = 60 * STEP
        self.client.bars = [bar(i, step=hour_ms) for i in range(200)]
        self.client.clock = 200 * hour_ms + 1
        enabled, disabled = self.create(interval="1h"), self.create(interval="1h")
        self.ready(enabled)
        self.ready(disabled)
        webhook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=00000000-0000-0000-0000-000000000001"
        self.assertEqual(self.manager.configure_wecom(webhook), {"wecom_configured": True})
        self.assertEqual(self.store.wecom_webhook_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.manager.set_task_notifications(enabled, True)["task"]["wecom_enabled"])
        self.assertFalse(self.manager.detail(disabled)["task"]["wecom_enabled"])
        self.assertNotIn(webhook, json.dumps(self.manager.list_tasks()))
        finished = threading.Event()
        calls = []

        def send(url, message):
            calls.append((url, message))
            finished.set()

        with patch("app.paper_trading.backend.service.send_message", side_effect=send):
            delayed_ms = 201 * hour_ms + 2 * STEP
            signal_bar = {**bar(200, step=hour_ms), "received_ms": delayed_ms, "event_time_ms": delayed_ms}
            self.event("bar", signal_bar, interval="1h")
            self.assertTrue(finished.wait(1))
            self.event("bar", signal_bar, interval="1h")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], webhook)
            self.assertEqual(calls[0][1].split("\n"), [
                "😊模拟交易开仓提醒",
                "",
                "任务：隔离实验",
                "方向：🟢 做多",
                "品种：ETHUSDT",
                "周期：1小时",
                "",
                "进场参考价：101.00",
                "当前价格：暂不可用",
                "止盈触发价：102.52 距离开仓 1.50% 预计盈利 1.50U",
                "止损触发价：99.99 距离开仓 1.00% 预计亏损 1.00U",
                "盈亏按进场参考价估算，未计手续费和滑点。",
                "",
                "开仓保证金：50 USDT",
                "杠杆：2倍",
                "",
                "信号确认：17:00:00",
                "有效至：18:00:00",
            ])
            self.assertIsNotNone(self.manager.detail(disabled)["pending_order"])

    def test_wecom_backfill_does_not_notify(self):
        identifier = self.create()
        self.ready(identifier)
        self.manager.configure_wecom(
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=00000000-0000-0000-0000-000000000001")
        self.manager.set_task_notifications(identifier, True)
        self.client.bars.append(bar(200))
        self.client.clock = 201 * STEP + 1
        with patch("app.paper_trading.backend.service.send_message") as send:
            self.manager._reconcile(self.manager._get(identifier))
            replay_signal = next(event for event in self.store.logs(identifier) if event["type"] == "entry_signal")
            self.assertEqual(replay_signal["data"]["execution_context"]["mode"], "historical_replay")
            self.assertTrue(self.manager.wecom_queue.empty())
            self.assertIsNone(self.manager.wecom_thread)
            send.assert_not_called()

    def ready(self, identifier):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            task = self.manager.detail(identifier)["task"]
            if task["connection"]["status"] == "connected" and task["status"] == "running":
                return
            if task["status"] == "error":
                self.fail(task["connection"]["message"])
            time.sleep(.005)
        self.fail("task did not initialize")

    def event(self, kind, data, *, interval="1m"):
        if kind == "bar":
            self.client.clock = max(self.client.clock, data["close_time_ms"] + 1,
                                    data.get("received_ms", 0), data.get("event_time_ms", 0))
            self.client.bars = [row for row in self.client.bars if row["open_time_ms"] != data["open_time_ms"]]
            self.client.bars.append(copy.deepcopy(data))
            self.client.bars.sort(key=lambda row: row["open_time_ms"])
        self.manager._feed_event(("ETHUSDT", interval), kind, data)

    def quote(self, price, stamp, identifier):
        quote = trade_quote(price, stamp, identifier)
        self.client.clock = max(self.client.clock, stamp + 1)
        if not any(row["trade_id"] == identifier for row in self.client.quotes):
            self.client.quotes.append(copy.deepcopy(quote))
        self.event("quote", quote)

    def test_initial_connect_keeps_running_and_history_has_no_trades(self):
        identifier = self.create()
        self.ready(identifier)
        detail = self.manager.detail(identifier)
        self.assertEqual(len(detail["chart"]["candles"]), 200)
        self.assertEqual(detail["trades"], [])
        self.assertEqual(detail["account"]["equity"], 1000)

    def test_shared_feed_independent_cash_trades_and_pause(self):
        a, b = self.create(1000, 50), self.create(3000, 100)
        self.ready(a); self.ready(b)
        self.assertEqual(len(Feed.created), 1)
        self.manager.action(b, "pause")
        new = bar(200, 101, 102)
        self.event("bar", {**new, "received_ms": 201 * STEP, "event_time_ms": 201 * STEP})
        self.quote(102.01, 201 * STEP + 1, 1)
        ad, bd = self.manager.detail(a), self.manager.detail(b)
        self.assertIsNotNone(ad["position"])
        self.assertIsNone(bd["position"])
        self.assertLess(ad["account"]["balance"], 1000)
        self.assertEqual(bd["account"]["balance"], 3000)
        self.assertEqual(bd["task"]["status"], "paused")
        self.quote(110, 201 * STEP + 2, 2)
        self.assertEqual(self.manager.detail(a)["account"]["closed_count"], 1)
        self.assertEqual(self.manager.detail(b)["trades"], [])
        self.assertFalse(any(e["type"] == "entry_filled" for e in self.store.logs(b)))

    def test_one_tasks_blocked_history_does_not_block_other_shared_feed_account(self):
        a, b = self.create(1000, 50), self.create(3000, 50)
        self.ready(a); self.ready(b)
        self.open_position(a)
        self.assertIsNotNone(self.manager.detail(b)["position"])
        self.manager.shutdown()
        self.manager = Manager(self.store, self.client, Feed, online=True, event_workers=True)
        self.ready(a); self.ready(b)
        entered, release = threading.Event(), threading.Event()
        original = self.client.iter_agg_trades
        def blocked(*args, **kwargs):
            entered.set(); release.wait(3)
            yield from original(*args, **kwargs)
        self.client.iter_agg_trades = blocked
        rt = self.manager._get(a)
        with rt.lock:
            rt.task["connection"]["status"] = "recovering"
            rt.task["recovery_in_progress"] = True
            rt.recovery_retry_at = 0
            self.manager._sync_status(rt)
        try:
            self.quote(90, 201 * STEP + 2, 2)
            self.assertTrue(entered.wait(1))
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and self.manager.detail(b)["position"]:
                time.sleep(.005)
            self.assertIsNone(self.manager.detail(b)["position"])
            self.assertEqual(self.manager.detail(b)["account"]["closed_count"], 1)
            self.assertIsNotNone(self.manager.detail(a)["position"])
            release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.manager.detail(a)["position"]:
                time.sleep(.005)
            self.assertIsNone(self.manager.detail(a)["position"])
            self.assertEqual(self.manager.detail(a)["account"]["closed_count"], 1)
            self.assertEqual(self.manager.detail(a)["account"]["initial_capital"], 1000)
            self.assertEqual(self.manager.detail(b)["account"]["initial_capital"], 3000)
        finally:
            release.set()
            self.client.iter_agg_trades = original

    def test_partial_only_displayed_never_signals(self):
        identifier = self.create(); self.ready(identifier)
        self.event("partial", {**bar(200, 101, 102), "received_ms": 200 * STEP + 1})
        data = self.manager.detail(identifier)
        self.assertFalse(data["chart"]["candles"][-1]["closed"])
        self.assertIsNone(data["pending_order"])
        self.assertEqual(data["task"]["last_bar_time_ms"], 200 * STEP)
        self.manager.shutdown()
        restored = Manager(self.store, self.client, Feed, online=False, event_workers=False)
        try:
            self.assertFalse(restored.detail(identifier)["chart"]["candles"][-1]["closed"])
            self.assertEqual(restored.detail(identifier)["chart"]["candles"][-1]["time"], 200 * STEP // 1000)
        finally:
            restored.shutdown()

    def test_current_candle_indicator_previews_update_without_strategy_mutation(self):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        baseline = rt.engine.snapshot()
        log_ids = [e["id"] for e in self.store.logs(identifier)]
        values = []
        for close in (102, 99, 103):
            self.event("partial", {**bar(200, 101, close), "received_ms": 200 * STEP + 2})
            detail = self.manager.detail(identifier)
            preview = detail["metadata"]["indicator_preview"]
            self.assertFalse(preview["confirmed"])
            self.assertEqual(preview["time"], 200 * STEP // 1000)
            for series in detail["chart"]["indicators"]:
                self.assertEqual(series["data"][-1]["time"], preview["time"])
                self.assertTrue(series["data"][-1]["preview"])
                self.assertEqual(series["data"][-1]["value"], preview["values"][series["id"]])
            values.append(preview["values"])
            self.assertEqual(rt.engine.snapshot(), baseline)
            self.assertEqual([e["id"] for e in self.store.logs(identifier)], log_ids)
            self.assertIsNone(detail["pending_order"])
        self.assertGreater(values[0]["ema"], values[1]["ema"])
        self.assertGreater(values[2]["ema"], values[0]["ema"])
        # At close, the exact final preview becomes confirmed once.
        self.event("bar", {**bar(200, 101, 103), "received_ms": 201 * STEP, "event_time_ms": 201 * STEP})
        confirmed = self.manager.detail(identifier)
        self.assertIsNone(confirmed["metadata"]["indicator_preview"])
        self.assertIsNone(rt.partial)
        self.assertEqual(rt.engine.state["bar_count"], baseline["bar_count"] + 1)
        for series in confirmed["chart"]["indicators"]:
            self.assertNotIn("preview", series["data"][-1])
            self.assertEqual(series["data"][-1]["value"], values[-1][series["id"]])

    def test_stale_gap_and_context_only_candles_do_not_preview_indicators(self):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        for index, extra in [(199, {}), (201, {}), (200, {"context_only": True}), (200, {"closed": True})]:
            self.event("partial", {**bar(index, 101, 102), **extra})
            detail = self.manager.detail(identifier)
            self.assertIsNone(detail["metadata"]["indicator_preview"])
            for series in detail["chart"]["indicators"]:
                self.assertNotIn("preview", series)
                self.assertNotIn("preview", series["data"][-1])
        self.assertEqual(rt.engine.state["bar_count"], 200)

    def test_strategy_versions_and_copy_do_not_mutate_running_account(self):
        identifier = self.create(start=False)
        new = self.manager.save_strategy({"name": "新版", "definition": self.strategy["definition"]}, self.strategy["id"])
        self.assertEqual(new["version"], "2")
        self.assertEqual(self.manager.detail(identifier)["task"]["config"]["strategy"]["version"], "1")
        copied = self.manager.copy_task(identifier, {})["id"]
        self.assertNotEqual(copied, identifier)
        self.assertEqual(self.manager.detail(copied)["task"]["status"], "draft")
        self.assertEqual(self.manager.detail(copied)["trades"], [])
        body = copy.deepcopy(self.manager.detail(copied)["task"]["config"])
        body["account"]["initial_capital"] = 9999
        self.manager.update(copied, body)
        self.assertEqual(self.manager.detail(identifier)["account"]["initial_capital"], 1000)

    def test_restore_snapshot_keeps_account_and_indicator_seed(self):
        identifier = self.create(); self.ready(identifier)
        self.quote(101.5, 200 * STEP + 2, 99)
        self.manager.shutdown()
        other = Manager(self.store, self.client, Feed, online=False, event_workers=False)
        try:
            self.assertEqual(other.detail(identifier)["chart"], self.manager.detail(identifier)["chart"])
            self.assertEqual(other.detail(identifier)["account"], self.manager.detail(identifier)["account"])
            self.assertEqual(other._get(identifier).engine.state["seen_trade_ids"], ["99"])
        finally:
            other.shutdown()

    def test_recovery_replays_entry_exit_fees_and_account_then_resumes_live_signals(self):
        identifier = self.create(); self.ready(identifier)
        self.client.bars += [bar(200), bar(201, 101, 100)]
        self.client.quotes += [trade_quote(101.01, 201 * STEP + 1, 1),
                               trade_quote(104, 201 * STEP + 2, 2)]
        self.client.clock = 202 * STEP + 1
        self.event("connection", {"status": "reconnecting", "message": "gap", "received_ms": self.client.clock})
        self.event("connection", {"status": "connected", "message": "restored", "received_ms": self.client.clock})
        data = self.manager.detail(identifier)
        self.assertEqual(data["task"]["status"], "running")
        self.assertIsNone(data["task"]["pause_reason"])
        self.assertEqual(data["task"]["last_bar_time_ms"], 202 * STEP)
        self.assertEqual(data["account"]["closed_count"], 1)
        self.assertIsNone(data["position"])
        self.assertEqual(data["trades"][0]["entry_time_ms"], 201 * STEP + 1)
        self.assertEqual(data["trades"][0]["exit_time_ms"], 201 * STEP + 2)
        self.assertGreater(data["account"]["fees_paid"], 0)
        self.assertAlmostEqual(data["account"]["balance"], 1000 + data["trades"][0]["net_pnl"])
        self.assertEqual(data["account"]["equity"], data["account"]["balance"])
        self.assertTrue(data["equity"])
        self.assertIsNone(data["pending_order"])
        self.assertIn("data_gap", [e["type"] for e in data["logs"]])
        self.assertIn("auto_resumed", [e["type"] for e in data["logs"]])
        self.event("bar", {**bar(202, 101, 102), "received_ms": 203 * STEP, "event_time_ms": 203 * STEP})
        self.assertIsNotNone(self.manager.detail(identifier)["pending_order"])
        self.quote(102.1, 203 * STEP + 1, 3)
        self.assertIsNotNone(self.manager.detail(identifier)["position"])

    def test_manual_pause_remains_through_shared_feed_recovery(self):
        a, b = self.create(), self.create(); self.ready(a); self.ready(b)
        self.manager.action(b, "pause")
        self.client.bars += [bar(200)]
        self.client.clock = 201 * STEP + 1
        self.event("connection", {"status": "reconnecting", "message": "gap"})
        self.assertEqual(self.manager.detail(a)["task"]["pause_reason"], "connection")
        self.assertEqual(self.manager.detail(b)["task"]["pause_reason"], "manual")
        self.event("connection", {"status": "connected", "message": "restored"})
        self.assertEqual(self.manager.detail(a)["task"]["status"], "running")
        self.assertEqual(self.manager.detail(b)["task"]["status"], "paused")
        self.assertTrue(self.manager.detail(b)["task"]["manual_paused"])
        self.manager.action(b, "resume")
        self.ready(b)
        self.assertEqual(self.manager.detail(b)["task"]["status"], "running")

    def test_manual_pause_freezes_open_account_and_strategy_then_resume_replays_stop(self):
        identifier = self.create(); self.open_position(identifier)
        rt = self.manager._get(identifier)
        checkpoint = rt.engine.snapshot()
        self.manager.action(identifier, "pause")
        self.assertEqual(rt.task["manual_pause_checkpoint_ms"], rt.task["replay_cursor_ms"])
        self.quote(90, 201 * STEP + 2, 2)
        self.event("partial", {**bar(201, 102, 90), "received_ms": 201 * STEP + 3})
        self.assertEqual(rt.engine.snapshot(), checkpoint)
        self.assertIsNotNone(self.manager.detail(identifier)["position"])
        self.assertEqual(rt.partial["close"], 90)
        self.manager.action(identifier, "resume")
        self.ready(identifier)
        detail = self.manager.detail(identifier)
        self.assertIsNone(detail["position"])
        self.assertEqual(detail["account"]["closed_count"], 1)
        self.assertEqual(detail["trades"][-1]["exit_time_ms"], 201 * STEP + 2)
        self.assertEqual(detail["trades"][-1]["exit_fill"], 90)

    def test_replay_save_failure_keeps_account_candles_and_logs_at_checkpoint(self):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        checkpoint = rt.engine.snapshot()
        stored_candles = self.store.candles(identifier)[0]
        self.client.bars += [bar(200), bar(201, 101, 100)]
        self.client.quotes += [trade_quote(101.01, 201 * STEP + 1, 1),
                               trade_quote(104, 201 * STEP + 2, 2)]
        self.client.clock = 202 * STEP + 1
        real_save = self.store.save
        def fail_commit(task, state, events=(), candles=()):
            if any(event["type"] == "history_replayed" for event in events):
                raise sqlite3.OperationalError("simulated replay commit failure")
            return real_save(task, state, events, candles)
        with patch.object(self.store, "save", side_effect=fail_commit):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager._reconcile(rt)
        self.assertEqual(rt.engine.snapshot(), checkpoint)
        stored = next(state for task, state in self.store.load_tasks() if task["id"] == identifier)
        self.assertEqual(stored, checkpoint)
        self.assertEqual(self.store.candles(identifier)[0], stored_candles)
        self.assertNotIn("entry_fill", [event["type"] for event in self.store.logs(identifier)])
        self.manager._reconcile(rt)
        detail = self.manager.detail(identifier)
        self.assertEqual(detail["account"]["closed_count"], 1)
        self.assertEqual(len([event for event in detail["logs"] if event["type"] == "entry_fill"]), 1)

    def test_repeated_recovery_and_duplicate_first_live_quote_do_not_book_twice(self):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        self.client.bars += [bar(200), bar(201, 101, 100)]
        self.client.quotes += [trade_quote(101.01, 201 * STEP + 1, 1),
                               trade_quote(104, 201 * STEP + 2, 2)]
        self.client.clock = 202 * STEP + 1
        self.manager._reconcile(rt)
        checkpoint = rt.engine.snapshot()
        self.manager._reconcile(rt)
        self.assertEqual(rt.engine.snapshot(), checkpoint)
        self.quote(104, 201 * STEP + 2, 2)
        self.assertEqual(rt.engine.snapshot(), checkpoint)
        self.assertEqual(self.manager.detail(identifier)["account"]["closed_count"], 1)
        self.assertEqual(len([event for event in self.store.logs(identifier) if event["type"] == "entry_fill"]), 1)
        self.assertEqual(len([event for event in self.store.logs(identifier) if event["type"] == "exit_fill"]), 1)

    def test_interrupted_long_recovery_saves_only_complete_milliseconds_and_retries_suffix(self):
        identifier = self.create()
        self.ready(identifier)
        rt = self.manager._get(identifier)
        first_stamp = 201 * STEP + 1
        second_stamp = 203 * STEP + 1
        self.client.bars += [bar(200), bar(201, 101, 100), bar(202), bar(203, 101, 100)]
        self.client.quotes += [trade_quote(101.01, first_stamp, 1), trade_quote(104, first_stamp, 2),
                               trade_quote(101.01, second_stamp, 3), trade_quote(104, second_stamp + 1, 4)]
        self.client.clock = 204 * STEP + 1
        real_history = self.client.iter_agg_trades

        def interrupted(*args, **kwargs):
            for quote in real_history(*args, **kwargs):
                if quote["trade_id"] == 4:
                    raise MarketDataError("later trade page unavailable")
                yield quote

        with patch("app.paper_trading.backend.replay.CHECKPOINT_QUOTES", 1):
            with patch.object(self.client, "iter_agg_trades", side_effect=interrupted):
                self.assertFalse(self.manager._try_reconcile(rt))
            # IDs 1 and 2 share a timestamp. ID 3 proved this group complete,
            # but its own effects must remain private when page 4 fails.
            stored_task, stored_state = next((task, state) for task, state in self.store.load_tasks()
                                             if task["id"] == identifier)
            self.assertEqual(stored_task["replay_cursor_ms"], first_stamp)
            self.assertEqual(stored_task["status"], "paused")
            self.assertEqual(stored_state["last_trade_id"], "2")
            self.assertIsNone(stored_state["position"])
            self.assertEqual(rt.engine.snapshot(), stored_state)
            self.assertEqual([trade["entry_time_ms"] for trade in stored_state["trades"]], [first_stamp])
            candles, _ = self.store.candles(identifier)
            self.assertEqual(candles[-1]["open_time_ms"], 200 * STEP)

            with patch.object(self.client, "iter_agg_trades", wraps=real_history) as retried_history:
                self.manager._reconcile(rt)
                self.assertEqual(retried_history.call_args.args[1], first_stamp)
                self.assertEqual(retried_history.call_args.kwargs["after_id"], "2")
        detail = self.manager.detail(identifier)
        self.assertEqual([trade["entry_time_ms"] for trade in detail["trades"]], [first_stamp, second_stamp])
        for kind in ("entry_fill", "exit_fill"):
            self.assertEqual(len([event for event in detail["logs"] if event["type"] == kind]), 2)

    def replay_with_concurrent_control(self, action):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        checkpoint = rt.engine.snapshot()
        self.client.bars += [bar(200), bar(201, 101, 100), bar(202), bar(203, 101, 100)]
        self.client.quotes += [trade_quote(101.01, 201 * STEP + 1, 1),
                               trade_quote(104, 201 * STEP + 2, 2),
                               trade_quote(101.01, 203 * STEP + 1, 3),
                               trade_quote(104, 203 * STEP + 2, 4)]
        self.client.clock = 204 * STEP + 1
        entered, release = threading.Event(), threading.Event()
        original = self.client.iter_agg_trades
        def blocked(*args, **kwargs):
            entered.set(); release.wait(2)
            yield from original(*args, **kwargs)
        self.client.iter_agg_trades = blocked
        worker = threading.Thread(target=self.manager._try_reconcile, args=(rt,))
        worker.start()
        self.assertTrue(entered.wait(1))
        with patch("app.paper_trading.backend.service.now_ms", return_value=201 * STEP + 10):
            self.manager.action(identifier, action)
        release.set(); worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(rt.engine.snapshot(), checkpoint)
        self.client.iter_agg_trades = original
        if action == "pause":
            self.assertTrue(rt.task["manual_paused"])
            self.manager.action(identifier, "resume")
            self.ready(identifier)
        else:
            self.manager._reconcile(rt)
        detail = self.manager.detail(identifier)
        self.assertEqual(detail["account"]["closed_count"], 2 if action == "pause" else 1)
        self.assertEqual(detail["trades"][0]["entry_time_ms"], 201 * STEP + 1)
        self.assertEqual(detail["trades"][0]["exit_time_ms"], 201 * STEP + 2)
        self.assertIsNone(detail["position"])
        self.assertIsNone(detail["pending_order"])
        self.assertEqual(detail["task"]["replay_controls"], [])
        return detail

    def test_pause_during_replay_discards_partial_calculation_and_resume_replays_every_trade(self):
        detail = self.replay_with_concurrent_control("pause")
        self.assertEqual(detail["task"]["status"], "running")
        self.assertIsNone(detail["task"]["pause_reason"])
        self.assertFalse(detail["task"]["manual_paused"])

    def test_stop_during_replay_keeps_earlier_trades_and_stops_at_command_time(self):
        detail = self.replay_with_concurrent_control("stop")
        self.assertEqual(detail["task"]["status"], "stopped")
        self.assertTrue(detail["task"]["end_requested"])
        self.assertFalse(self.manager.feeds)

    def test_manual_pause_during_reconcile_is_not_overwritten(self):
        identifier = self.create(); self.ready(identifier)
        self.client.bars += [bar(200)]
        self.client.clock = 201 * STEP + 1
        entered, release = threading.Event(), threading.Event()
        real_klines = self.client.klines
        def blocked(*args, **kwargs):
            if kwargs.get("start_ms") is not None:
                entered.set(); release.wait(2)
            return real_klines(*args, **kwargs)
        self.client.klines = blocked
        worker = threading.Thread(target=self.event, args=("connection", {"status": "connected", "message": "restored"}))
        worker.start()
        self.assertTrue(entered.wait(1))
        self.manager.action(identifier, "pause")
        release.set(); worker.join(2)
        self.assertFalse(worker.is_alive())
        data = self.manager.detail(identifier)
        self.assertEqual(data["task"]["pause_reason"], "manual")
        self.assertEqual(data["task"]["status"], "paused")
        self.assertIsNone(data["pending_order"])

    def test_disconnect_preserves_pending_signal_until_historical_or_next_price(self):
        identifier = self.create(); self.ready(identifier)
        self.event("bar", {**bar(200, 101, 102), "received_ms": 201 * STEP, "event_time_ms": 201 * STEP})
        self.assertIsNotNone(self.manager.detail(identifier)["pending_order"])
        pending = copy.deepcopy(self.manager.detail(identifier)["pending_order"])
        self.client.clock = 201 * STEP + 1
        self.event("connection", {"status": "reconnecting", "message": "short gap"})
        self.event("connection", {"status": "connected", "message": "restored"})
        data = self.manager.detail(identifier)
        self.assertEqual(data["task"]["status"], "running")
        self.assertEqual(data["pending_order"], pending)
        self.quote(102.1, 201 * STEP + 2, 1)
        self.assertIsNotNone(self.manager.detail(identifier)["position"])

    def test_reconnect_does_not_hide_strategy_error_or_skip_position_stop(self):
        identifier = self.create(); self.open_position(identifier)
        self.client.clock = 201 * STEP + 1
        self.manager._fail(self.manager._get(identifier), "strategy error")
        self.event("connection", {"status": "reconnecting", "message": "gap"})
        self.event("connection", {"status": "connected", "message": "restored"})
        self.assertEqual(self.manager.detail(identifier)["task"]["status"], "error")
        self.assertEqual(self.manager.detail(identifier)["task"]["pause_reason"], "error")
        self.quote(90, 201 * STEP + 2, 2)
        self.assertIsNone(self.manager.detail(identifier)["position"])

    def test_legacy_pause_migration_uses_full_control_history(self):
        a, b, c = self.create(), self.create(), self.create()
        self.ready(a); self.ready(b); self.ready(c)
        self.manager.action(b, "pause")
        self.manager.action(c, "pause"); self.manager.action(c, "resume")
        for identifier in (a, b, c):
            rt = self.manager._get(identifier)
            rt.task.pop("manual_paused")
            rt.task["status"] = "paused"
            self.manager._save(rt, [self.manager._event("connection", "reconnecting") for _ in range(300)])
        other = Manager(self.store, self.client, Feed, online=False, event_workers=False)
        try:
            self.assertFalse(other.detail(a)["task"]["manual_paused"])
            self.assertTrue(other.detail(b)["task"]["manual_paused"])
            self.assertFalse(other.detail(c)["task"]["manual_paused"])
            self.assertIn("pause_policy_updated", [e["type"] for e in other.detail(b)["logs"]])
        finally:
            other.shutdown()

    def test_restart_auto_recovers_running_task_and_keeps_manual_pause(self):
        a, b = self.create(), self.create(); self.ready(a); self.ready(b)
        self.manager.action(b, "pause")
        self.manager.shutdown()
        other = Manager(self.store, self.client, Feed, online=True, event_workers=False)
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if all(other.detail(i)["task"]["connection"]["status"] == "connected" for i in (a, b)):
                    break
                time.sleep(.005)
            self.assertEqual(other.detail(a)["task"]["status"], "running")
            self.assertEqual(other.detail(b)["task"]["status"], "paused")
            self.assertEqual(other.detail(b)["task"]["pause_reason"], "manual")
            self.assertEqual(other.detail(a)["trades"], [])
        finally:
            other.shutdown()

    def test_transient_history_failure_preserves_checkpoint_until_replay_commits(self):
        identifier = self.create(); self.open_position(identifier)
        rt = self.manager._get(identifier)
        self.client.clock = 201 * STEP + 1
        original_clock = self.client.server_time
        def offline():
            raise MarketDataError("temporary network reset")
        self.event("connection", {"status": "reconnecting", "message": "gap"})
        checkpoint = rt.engine.snapshot()
        self.client.server_time = offline
        self.event("connection", {"status": "connected", "message": "quote stream recovered"})
        data = self.manager.detail(identifier)
        self.assertEqual(data["task"]["status"], "paused")
        self.assertEqual(data["task"]["pause_reason"], "connection")
        self.assertTrue(data["task"]["recovery_in_progress"])
        # A later live price must not jump over unprocessed history.
        self.quote(90, 201 * STEP + 2, 2)
        self.assertEqual(rt.engine.snapshot(), checkpoint)
        self.assertIsNotNone(self.manager.detail(identifier)["position"])
        self.client.server_time = original_clock
        rt.recovery_retry_at = 0
        self.quote(101, 201 * STEP + 3, 3)
        data = self.manager.detail(identifier)
        self.assertEqual(data["task"]["status"], "running")
        self.assertFalse(data["task"]["recovery_in_progress"])
        self.assertIsNone(data["pending_order"])
        self.assertIsNone(data["position"])
        self.assertEqual(data["trades"][-1]["exit_time_ms"], 201 * STEP + 2)
        self.assertEqual(data["trades"][-1]["exit_fill"], 90)
        self.assertIn("recovery_retry", [e["type"] for e in data["logs"]])

    def test_failed_recovery_never_overrides_new_manual_pause(self):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        original_clock = self.client.server_time
        def offline():
            raise MarketDataError("temporary reset")
        self.client.server_time = offline
        self.event("connection", {"status": "connected", "message": "retry"})
        self.manager.action(identifier, "pause")
        self.client.server_time = original_clock
        rt.recovery_retry_at = 0
        self.quote(101, 200 * STEP + 1, 1)
        data = self.manager.detail(identifier)
        self.assertEqual(data["task"]["pause_reason"], "manual")
        self.assertEqual(data["task"]["status"], "paused")
        self.assertTrue(data["task"]["manual_paused"])

    def test_required_archive_wait_pauses_recovery_and_throttles_live_gap_retries(self):
        identifier = self.create()
        self.open_position(identifier)
        rt = self.manager._get(identifier)
        before = time.monotonic()
        with patch.object(self.client, "iter_agg_trades", side_effect=TradeArchiveUnavailable("archive missing")) as history:
            self.event("connection", {"status": "connected", "message": "quote stream recovered"})
            self.quote(90, 201 * STEP + 2, 3)
            self.assertEqual(history.call_count, 1)
        self.assertEqual(rt.task["status"], "paused")
        self.assertTrue(rt.task["recovery_in_progress"])
        self.assertIn("等待币安历史成交归档", rt.task["connection"]["message"])
        self.assertGreaterEqual(rt.recovery_retry_at, before + 60)
        self.assertIsNotNone(rt.engine.state["position"])

    def test_recovery_retry_log_merges_current_errors_and_marks_them_resolved(self):
        identifier = self.create()
        self.ready(identifier)
        rt = self.manager._get(identifier)
        first_stamp = self.client.clock
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO logs(task_id,time_ms,type,message,data) VALUES(?,?,?,?,?)",
                (identifier, first_stamp - 1, "recovery_retry", "旧版失败", '{"error":"connection reset"}'),
            )

        with patch.object(self.client, "iter_agg_trades", side_effect=MarketDataError("connection reset")):
            self.assertFalse(self.manager._try_reconcile(rt))
            self.store.append_event(identifier, self.manager._event("connection", "正在连接"))
            self.client.clock += 5000
            self.assertFalse(self.manager._try_reconcile(rt))
        legacy, retry = reversed([event["data"] for event in self.store.logs(identifier)
                                  if event["type"] == "recovery_retry"])
        self.assertEqual(legacy, {"error": "connection reset"})
        self.assertEqual(retry, {"error": "connection reset", "checkpoint_ms": rt.task["replay_cursor_ms"],
                                 "retry_count": 2, "first_failure_ms": first_stamp,
                                 "last_failure_ms": self.client.clock})

        self.client.clock += 5000
        with patch.object(self.client, "iter_agg_trades", side_effect=TradeArchiveUnavailable("archive missing")):
            self.assertFalse(self.manager._try_reconcile(rt))
        rt.recovery_retry_at = 0
        self.client.clock += 5000
        self.assertTrue(self.manager._try_reconcile(rt))
        archive, reset, legacy = [event["data"] for event in self.store.logs(identifier)
                                  if event["type"] == "recovery_retry"]
        self.assertEqual(archive["retry_count"], 1)
        self.assertEqual(archive["resolved_at_ms"], self.client.clock)
        self.assertEqual(reset["resolved_at_ms"], self.client.clock)
        self.assertNotIn("resolved_at_ms", legacy)
        self.assertEqual(self.store.logs(identifier)[0]["type"], "auto_resumed")

        self.client.clock += 5000
        with patch.object(self.client, "iter_agg_trades", side_effect=MarketDataError("connection reset")):
            self.assertFalse(self.manager._try_reconcile(rt))
        last_retry = self.store.logs(identifier)[0]["data"]
        self.assertEqual(last_retry["retry_count"], 1)
        self.assertEqual(last_retry["first_failure_ms"], self.client.clock)
        self.manager.action(identifier, "pause")
        self.assertEqual(self.store.logs(identifier)[1]["data"]["interrupted_at_ms"], self.client.clock)

    def test_explicit_close_waits_for_history_then_fills_at_its_effective_time(self):
        identifier = self.create(); self.open_position(identifier)
        original_clock = self.client.server_time
        self.manager.action(identifier, "close")
        self.client.server_time = lambda: (_ for _ in ()).throw(MarketDataError("Kline endpoint down"))
        self.event("connection", {"status": "reconnecting", "message": "gap"})
        self.event("connection", {"status": "connected", "message": "trade stream restored"})
        data = self.manager.detail(identifier)
        self.assertEqual(data["pending_exit"]["reason"], "manual_stop")
        self.assertEqual(data["task"]["pause_reason"], "ending")
        self.quote(102.1, 201 * STEP + 2, 2)
        data = self.manager.detail(identifier)
        self.assertIsNotNone(data["position"])
        self.assertEqual(data["account"]["closed_count"], 0)
        self.client.server_time = original_clock
        self.manager._get(identifier).recovery_retry_at = 0
        self.quote(102.2, 201 * STEP + 3, 3)
        data = self.manager.detail(identifier)
        self.assertIsNone(data["position"])
        self.assertEqual(data["task"]["status"], "stopped")
        self.assertEqual(data["trades"][-1]["exit_reason"], "manual_stop")
        self.assertEqual(data["trades"][-1]["exit_time_ms"], 201 * STEP + 2)

    def test_restart_network_failure_schedules_retry_and_preserves_intent(self):
        a, b = self.create(), self.create(); self.ready(a); self.ready(b)
        self.manager.action(b, "pause")
        self.manager.shutdown()
        original_clock = self.client.server_time
        self.client.server_time = lambda: (_ for _ in ()).throw(MarketDataError("temporary startup reset"))
        retries = []
        with patch.object(Manager, "_schedule_start_retry",
                          side_effect=lambda rt, restoring, lifecycle, delay: retries.append(rt.task["id"])):
            other = Manager(self.store, self.client, Feed, online=True, event_workers=False)
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and len(retries) < 1:
                    time.sleep(.005)
                # A frozen task does not request history until the user resumes.
                self.assertEqual(set(retries), {a})
                self.assertEqual(other.detail(a)["task"]["pause_reason"], "connection")
                self.assertEqual(other.detail(b)["task"]["pause_reason"], "manual")
                self.assertNotEqual(other.detail(a)["task"]["status"], "error")
                self.client.server_time = original_clock
                other._start(other._get(a), restoring=True)
                other._start(other._get(b), restoring=True)
                self.assertEqual(other.detail(a)["task"]["status"], "running")
                self.assertEqual(other.detail(b)["task"]["pause_reason"], "manual")
            finally:
                other.shutdown()

    def test_stop_detaches_only_when_all_subscribers_end(self):
        a, b = self.create(), self.create(); self.ready(a); self.ready(b)
        self.manager.action(a, "stop")
        self.assertFalse(Feed.created[0].stopped)
        self.manager.action(b, "stop")
        self.assertTrue(Feed.created[0].stopped)
        self.assertEqual(self.manager.detail(a)["task"]["status"], "stopped")

    def test_force_stop_freezes_checkpoint_and_restarts_while_stale_history_is_blocked(self):
        identifier = self.create()
        self.open_position(identifier)
        rt = self.manager._get(identifier)
        checkpoint = rt.engine.snapshot()
        cursor = rt.task["replay_cursor_ms"]
        self.client.clock = 201 * STEP + 3
        self.client.quotes.append(trade_quote(90, 201 * STEP + 2, 2))
        entered, release = threading.Event(), threading.Event()
        original = self.client.iter_agg_trades

        def blocked(*args, **kwargs):
            if threading.current_thread() is stale:
                entered.set()
                release.wait(3)
                raise RuntimeError("old network completion")
            yield from original(*args, **kwargs)

        self.client.iter_agg_trades = blocked
        old_lifecycle = rt.lifecycle
        stale = threading.Thread(target=self.manager._deliver_feed_event,
                                 args=(rt, "connection", {"status": "connected"}, old_lifecycle))
        stale.start()
        try:
            self.assertTrue(entered.wait(1))
            self.manager.action(identifier, "close")
            frozen = self.manager.action(identifier, "force_stop")["task"]
            self.assertEqual(frozen["status"], "stopped")
            self.assertEqual(frozen["stop_mode"], "force")
            self.assertEqual(frozen["stop_checkpoint_ms"], cursor)
            self.assertEqual(frozen["stopped_at_ms"], self.client.clock)
            self.assertTrue(frozen["can_restart"])
            self.assertEqual(frozen["replay_controls"], [])
            saved_task, saved_engine = self.store.load_tasks()[0]
            self.assertEqual(saved_task["status"], "stopped")
            self.assertEqual(saved_engine, checkpoint)
            self.assertEqual(rt.engine.snapshot(), checkpoint)
            self.assertEqual(self.manager.feeds, {})
            self.assertIsNotNone(self.manager.detail(identifier)["position"])

            result = self.manager.action(identifier, "restart")
            self.assertEqual(result["id"], identifier)
            self.ready(identifier)
            self.assertTrue(stale.is_alive())
            detail = self.manager.detail(identifier)
            self.assertFalse(detail["task"]["end_requested"])
            self.assertFalse(detail["task"]["can_restart"])
            self.assertEqual(detail["account"]["closed_count"], 1)
            self.assertIsNone(detail["position"])
            self.assertEqual(detail["trades"][-1]["exit_fill"], 90)
            self.assertNotEqual(detail["trades"][-1]["exit_reason"], "manual_stop")
        finally:
            release.set()
            stale.join(2)
        self.assertFalse(stale.is_alive())
        self.assertEqual(self.manager.detail(identifier)["task"]["status"], "running")
        self.assertEqual(self.manager.detail(identifier)["account"]["closed_count"], 1)

    def test_graceful_end_can_resume_existing_task_after_store_reload(self):
        identifier = self.create()
        self.ready(identifier)
        original = self.manager._get(identifier).engine.snapshot()
        stopped = self.manager.action(identifier, "stop")["task"]
        self.assertEqual(stopped["stop_mode"], "manual")
        self.assertEqual(stopped["stop_checkpoint_ms"], stopped["replay_cursor_ms"])
        self.assertTrue(stopped["can_restart"])
        self.manager.shutdown()
        self.manager = Manager(self.store, self.client, Feed, online=False, event_workers=False)
        self.assertTrue(self.manager.detail(identifier)["task"]["can_restart"])
        self.assertEqual(self.manager._get(identifier).engine.snapshot(), original)
        self.manager.action(identifier, "restart")
        self.ready(identifier)
        self.assertFalse(self.manager.detail(identifier)["task"]["end_requested"])

    def test_force_stop_before_bootstrap_can_restart_without_a_checkpoint(self):
        identifier = self.create(start=False)
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        original = self.client.server_time

        def blocked():
            if not entered.is_set():
                entered.set()
                release.wait(3)
                finished.set()
                raise RuntimeError("old startup request failed")
            return original()

        self.client.server_time = blocked
        self.manager.action(identifier, "start")
        try:
            self.assertTrue(entered.wait(1))
            stopped = self.manager.action(identifier, "force_stop")["task"]
            self.assertTrue(stopped["can_restart"])
            self.assertIsNone(stopped["stop_checkpoint_ms"])
            self.manager.action(identifier, "restart")
            self.ready(identifier)
        finally:
            release.set()
        self.assertTrue(finished.wait(1))
        self.assertEqual(self.manager.detail(identifier)["task"]["status"], "running")

    def test_running_config_is_immutable(self):
        identifier = self.create(); self.ready(identifier)
        with self.assertRaises(ValueError):
            self.manager.update(identifier, self.manager.detail(identifier)["task"]["config"])

    def open_position(self, identifier):
        self.ready(identifier)
        self.event("bar", {**bar(200, 101, 102), "received_ms": 201 * STEP, "event_time_ms": 201 * STEP})
        self.quote(102.01, 201 * STEP + 1, 1)
        self.assertIsNotNone(self.manager.detail(identifier)["position"])

    def test_error_still_executes_protective_stop(self):
        identifier = self.create()
        self.open_position(identifier)
        self.manager._fail(self.manager._get(identifier), "模拟单根K处理失败")
        self.quote(90, 201 * STEP + 2, 2)
        self.assertIsNone(self.manager.detail(identifier)["position"])
        self.assertEqual(self.manager.detail(identifier)["account"]["closed_count"], 1)

    def test_manual_close_survives_recovery_gap(self):
        identifier = self.create()
        self.open_position(identifier)
        self.manager.action(identifier, "close")
        self.client.bars += [bar(200), bar(201)]
        self.client.clock = 202 * STEP + 1
        self.manager._reconcile(self.manager._get(identifier))
        self.quote(102.1, 202 * STEP + 2, 2)
        data = self.manager.detail(identifier)
        self.assertIsNone(data["position"])
        self.assertEqual(data["task"]["status"], "stopped")
        self.assertEqual(data["trades"][-1]["exit_reason"], "manual_stop")

    def test_stop_during_recovery_does_not_resurrect_task(self):
        identifier = self.create(); self.ready(identifier)
        self.client.bars += [bar(200)]
        self.client.clock = 201 * STEP + 1
        entered, release = threading.Event(), threading.Event()
        real_klines = self.client.klines
        def blocked(*args, **kwargs):
            if kwargs.get("start_ms") is not None:
                entered.set(); release.wait(2)
            return real_klines(*args, **kwargs)
        self.client.klines = blocked
        worker = threading.Thread(target=self.manager._try_reconcile, args=(self.manager._get(identifier),))
        worker.start()
        self.assertTrue(entered.wait(1))
        self.manager.action(identifier, "stop")
        release.set(); worker.join(2)
        self.assertFalse(worker.is_alive())
        # The command was issued inside the fixed replay horizon. Discard that
        # calculation, then retry with the now-recorded command in event order.
        self.manager._reconcile(self.manager._get(identifier))
        self.assertEqual(self.manager.detail(identifier)["task"]["status"], "stopped")
        self.assertEqual(self.manager.feeds, {})
        self.manager._attach(self.manager._get(identifier))
        self.assertEqual(self.manager.feeds, {})

    def test_first_transport_fallback_does_not_pause_new_task(self):
        identifier = self.create(); self.ready(identifier)
        rt = self.manager._get(identifier)
        with rt.lock:
            rt.task["connection"]["status"] = "connecting"
        self.event("connection", {"status": "reconnecting", "message": "首次切换REST", "source": "rest_agg_trades"})
        self.event("connection", {"status": "connected", "message": "REST连接", "source": "rest_agg_trades"})
        self.assertEqual(self.manager.detail(identifier)["task"]["status"], "running")

    def test_historical_chart_paging_and_task_isolation(self):
        a, b = self.create(), self.create(start=False)
        self.ready(a)
        history = self.manager.chart(a, limit=50)
        self.assertEqual(len(history["candles"]), 50)
        self.assertTrue(history["has_more"])
        before = history["candles"][0]["time"]
        older = self.manager.chart(a, before=before, limit=50)
        self.assertLess(older["candles"][-1]["time"], before)
        self.assertTrue(older["indicators"][0]["data"])
        around = self.manager.chart(a, around=100 * STEP // 1000, limit=20)
        self.assertEqual(around["candles"][10]["time"], 100 * STEP // 1000)
        self.assertEqual(self.manager.chart(b)["candles"], [])

    def test_final_execution_candle_is_context_not_future_strategy_input(self):
        identifier = self.create()
        self.open_position(identifier)
        rt = self.manager._get(identifier)
        count = rt.engine.state["bar_count"]
        self.manager.action(identifier, "close")
        self.client.bars += [bar(200), bar(201)]
        self.client.clock = 202 * STEP + 1
        self.quote(102.1, 201 * STEP + 2, 2)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and not (rt.partial and rt.partial.get("context_only")):
            time.sleep(.005)
        self.assertTrue(rt.partial["context_only"])
        self.assertEqual(rt.engine.state["bar_count"], count)
        self.assertEqual(self.manager.detail(identifier)["account"]["closed_count"], 1)
        self.assertTrue(self.manager.detail(identifier)["chart"]["candles"][-1]["context_only"])

    def test_delete_stopped_task_removes_only_its_account_chart_and_logs(self):
        a, b = self.create(), self.create(); self.ready(a); self.ready(b)
        untouched = self.manager.detail(b)
        self.manager.action(a, "stop")
        rt = self.manager._get(a)
        self.assertTrue(self.manager.chart(a)["candles"])
        self.manager.delete(a)
        with self.assertRaises(KeyError):
            self.manager.detail(a)
        self.assertEqual([t["id"] for t in self.manager.list_tasks()], [b])
        self.assertEqual(self.manager.detail(b), untouched)
        self.assertEqual(self.store.logs(a), [])
        self.assertEqual(self.store.candles(a)[0], [])
        self.assertEqual([t[0]["id"] for t in self.store.load_tasks()], [b])
        self.assertTrue(self.store.strategy(self.strategy["id"]))
        # Captured background references cannot reinsert the deleted account.
        self.manager._save(rt, [self.manager._event("late", "stale worker")])
        self.manager._fail(rt, "late failure")
        self.manager._attach(rt)
        self.assertEqual([t[0]["id"] for t in self.store.load_tasks()], [b])
        self.assertEqual(self.store.logs(a), [])

    def test_delete_draft_and_reject_live_or_pending_tasks(self):
        draft = self.create(start=False)
        self.manager.delete(draft)
        with self.assertRaises(KeyError):
            self.manager.delete(draft)
        active = self.create(); self.ready(active)
        with self.assertRaises(ValueError):
            self.manager.delete(active)
        self.manager.action(active, "pause")
        with self.assertRaises(ValueError):
            self.manager.delete(active)
        self.manager.action(active, "resume")
        self.open_position(active)
        self.manager.action(active, "stop")
        with self.assertRaises(ValueError):
            self.manager.delete(active)
        self.assertIsNotNone(self.manager.detail(active)["position"])

    def test_delete_failure_restores_task_for_retry(self):
        identifier = self.create(start=False)
        rt = self.manager._get(identifier)
        with patch.object(self.store, "delete", side_effect=sqlite3.OperationalError("test failure")):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager.delete(identifier)
        self.assertFalse(rt.deleted)
        self.assertEqual(self.manager.detail(identifier)["task"]["status"], "draft")
        self.manager.delete(identifier)

    def test_http_delete_removes_draft_but_rejects_running_task(self):
        draft, active = self.create(start=False), self.create()
        self.ready(active)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.manager, 0))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d/api/tasks/" % httpd.server_address[1]
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(base + active, method="DELETE"))
            self.assertEqual(cm.exception.code, 400)
            result = json.load(urllib.request.urlopen(urllib.request.Request(base + draft, method="DELETE")))
            self.assertTrue(result["deleted"])
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + draft)
            self.assertEqual(cm.exception.code, 404)
            self.assertEqual(json.load(urllib.request.urlopen(base + active))["task"]["status"], "running")
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_http_rename_keeps_the_running_account_and_open_position(self):
        identifier = self.create()
        self.open_position(identifier)
        rt = self.manager._get(identifier)
        checkpoint = rt.engine.snapshot()
        task_before = self.manager.detail(identifier)["task"]
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.manager, 0))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        endpoint = "http://127.0.0.1:%d/api/tasks/%s/rename" % (httpd.server_address[1], identifier)

        def send(name):
            request = urllib.request.Request(endpoint, data=json.dumps({"name": name}).encode(),
                                             headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=2) as response:
                return json.load(response)

        try:
            with self.assertRaises(urllib.error.HTTPError) as invalid:
                send("  ")
            self.assertEqual(invalid.exception.code, 400)
            self.assertEqual(self.manager.detail(identifier)["task"]["name"], task_before["name"])
            task = send("  ETH · 运行中  ")["task"]
            self.assertEqual(task["id"], identifier)
            self.assertEqual(task["status"], "running")
            self.assertEqual(task["name"], "ETH · 运行中")
            self.assertEqual(task["config"], {**task_before["config"], "name": task["name"]})
            self.assertEqual(rt.engine.snapshot(), checkpoint)
            document, state = self.store.load_tasks()[0]
            self.assertEqual(document["name"], task["name"])
            self.assertEqual(state, checkpoint)
            self.assertEqual(self.manager.list_tasks()[0]["name"], task["name"])
            send(task["name"])
            self.assertEqual(sum(log["type"] == "task_renamed" for log in self.store.logs(identifier)), 1)
            self.quote(110, 201 * STEP + 2, 2)
            detail = self.manager.detail(identifier)
            self.assertEqual(detail["account"]["closed_count"], 1)
            self.assertEqual(detail["task"]["name"], task["name"])
            self.assertEqual(len(Feed.created), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_rename_during_history_replay_survives_the_commit(self):
        identifier = self.create()
        self.open_position(identifier)
        rt = self.manager._get(identifier)
        self.client.quotes.append(trade_quote(110, 201 * STEP + 2, 2))
        self.client.clock = 201 * STEP + 3
        entered, release = threading.Event(), threading.Event()
        original = self.client.iter_agg_trades

        def blocked(*args, **kwargs):
            entered.set()
            release.wait(2)
            yield from original(*args, **kwargs)

        with patch.object(self.client, "iter_agg_trades", side_effect=blocked):
            worker = threading.Thread(target=self.manager._reconcile, args=(rt,))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                with patch.object(self.store, "save", side_effect=sqlite3.OperationalError("test")):
                    with self.assertRaises(sqlite3.OperationalError):
                        self.manager.rename(identifier, "保存失败")
                self.assertEqual(rt.task["name"], "隔离实验")
                self.manager.rename(identifier, "补算中改名")
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        detail = self.manager.detail(identifier)
        self.assertEqual(detail["account"]["closed_count"], 1)
        self.assertEqual(detail["task"]["name"], "补算中改名")
        self.assertNotIn("name", rt.engine.config)
        self.assertEqual(self.store.load_tasks()[0][0]["name"], "补算中改名")

    def test_legacy_snapshot_recovers_after_task_was_renamed(self):
        identifier = self.create()
        self.open_position(identifier)
        self.manager.shutdown()
        task, snapshot = self.store.load_tasks()[0]
        previous_name = task["name"]
        old_hash = _hash_config(validate_config(task["config"]))
        legacy = {**snapshot, "schema_version": 1, "config_hash": old_hash}
        task.update(name="新名称", status="error", pause_reason="error")
        task["config"]["name"] = task["name"]
        self.store.save(task, legacy, [
            self.manager._event("task_renamed", "任务名称已更新", {"previous_name": previous_name, "name": task["name"]})
        ])

        restarted = Manager(self.store, self.client, Feed, online=False, event_workers=False)
        try:
            rt = restarted._get(identifier)
            self.assertEqual(rt.engine.snapshot(), snapshot)
            self.assertEqual(restarted.detail(identifier)["task"]["name"], "新名称")
            self.assertEqual(self.store.load_tasks()[0][1], snapshot)
            for config in ({**task["config"], "id": "another-task"},
                           {**task["config"], "account": {**task["config"]["account"], "leverage": 3}}):
                with self.assertRaisesRegex(ValueError, "配置快照不匹配"):
                    PaperEngine(config, legacy, legacy_task_names=(previous_name,))
            restarted.action(identifier, "start")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and restarted.detail(identifier)["task"]["status"] != "running":
                time.sleep(.005)
            self.assertEqual(restarted.detail(identifier)["task"]["status"], "running")
            self.assertIsNotNone(restarted.detail(identifier)["position"])
        finally:
            restarted.shutdown()

    def test_http_force_stop_and_restart_keep_same_task(self):
        identifier = self.create()
        self.ready(identifier)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.manager, 0))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        endpoint = "http://127.0.0.1:%d/api/tasks/%s" % (httpd.server_address[1], identifier)

        def send(action):
            request = urllib.request.Request(endpoint + "/action",
                data=json.dumps({"action": action}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=2) as response:
                return json.load(response)

        try:
            stopped = send("force_stop")
            self.assertEqual(stopped["id"], identifier)
            self.assertEqual(stopped["task"]["status"], "stopped")
            self.assertEqual(stopped["task"]["stop_mode"], "force")
            self.assertTrue(stopped["task"]["can_restart"])
            self.assertEqual(send("restart")["id"], identifier)
            self.ready(identifier)
            with urllib.request.urlopen(endpoint, timeout=2) as response:
                self.assertEqual(json.load(response)["task"]["status"], "running")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_final_candle_worker_finishing_after_delete_does_not_restore_task(self):
        identifier = self.create(); self.open_position(identifier)
        entered, release = threading.Event(), threading.Event()
        original_klines = self.client.klines
        def blocked(*args, **kwargs):
            if kwargs.get("limit") == 1:
                entered.set(); release.wait(2)
            return original_klines(*args, **kwargs)
        self.client.bars += [bar(200), bar(201)]
        self.client.klines = blocked
        self.manager.action(identifier, "close")
        self.client.clock = 202 * STEP + 1
        self.quote(102.1, 201 * STEP + 2, 2)
        self.assertTrue(entered.wait(1))
        rt = self.manager._get(identifier)
        self.manager.delete(identifier)
        release.set()
        self.manager._save(rt)
        self.assertEqual(self.store.load_tasks(), [])
        self.assertEqual(self.store.logs(identifier), [])

    def test_task_folders_keep_account_state_and_remove_only_memberships(self):
        active, draft = self.create(), self.create(start=False)
        self.ready(active)
        self.open_position(active)
        account = self.manager.detail(active)
        folder = self.manager.save_task_folder("  模拟策略  ")["folder"]
        self.assertEqual(folder["name"], "模拟策略")
        with self.assertRaisesRegex(ValueError, "已存在"):
            self.manager.save_task_folder("模拟策略")
        with self.assertRaisesRegex(KeyError, "文件夹不存在"):
            self.manager.move_task_to_folder(active, "missing")
        for identifier in (active, draft):
            self.manager.move_task_to_folder(identifier, folder["id"])
        updated = self.manager.save_task_folder("实际跟踪", folder["id"])["folder"]
        reopened = Store(Path(self.tmp.name) / "state.db")
        try:
            self.assertEqual(reopened.task_folders(), ([updated], {active: folder["id"], draft: folder["id"]}))
        finally:
            reopened.close()
        self.assertEqual(self.manager.detail(active), account)
        self.assertEqual({task["folder_id"] for task in self.manager.task_sidebar()["tasks"]}, {folder["id"]})

        self.manager.delete(draft)
        self.assertEqual(self.store.task_folders()[1], {active: folder["id"]})
        self.manager.delete_task_folder(folder["id"])
        self.assertEqual(self.store.task_folders(), ([], {}))
        self.assertEqual(self.manager.task_sidebar()["tasks"][0]["folder_id"], None)
        self.assertEqual(self.manager.detail(active), account)

    def test_http_contract_rejects_cross_origin_and_invalid_json(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.manager, 0))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d" % httpd.server_address[1]
        try:
            payload = json.load(urllib.request.urlopen(url + "/api/bootstrap"))
            self.assertEqual(payload["tasks"], [])
            self.assertIn(self.strategy["id"], {item["id"] for item in payload["strategies"]})
            self.assertIn(MANUAL_TEMPLATE["id"], {item["id"] for item in payload["strategies"]})
            request = urllib.request.Request(url + "/api/tasks", data=b'{}', headers={"Content-Type": "application/json", "Origin": "https://example.com"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(request)
            self.assertEqual(cm.exception.code, 403)
            request = urllib.request.Request(url + "/api/tasks", data=b'{"amount":NaN}', headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(request)
            self.assertEqual(cm.exception.code, 400)
        finally:
            httpd.shutdown(); httpd.server_close()


if __name__ == "__main__":
    unittest.main()
