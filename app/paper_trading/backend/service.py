"""Task lifecycle, shared public feeds and independently persisted accounts."""
from __future__ import annotations

import copy
from collections import deque
import logging
from queue import Empty, Full, Queue
import sqlite3
import threading
import time
import uuid

from .engine import (CODE_STRATEGY_ID, KELTNER_DEFAULTS, KELTNER_STRATEGY_ID,
                     INTERVAL_MS, PaperEngine, validate_config, validate_manual, validate_task_name)
from .market import BinancePublicClient, MarketFeed, MarketDataError
from .replay import replay, apply_control
from .trade_archive import TradeArchiveUnavailable
from .wecom import WeComError, entry_message, entry_signal_expiry_ms, send_message, validate_webhook

LOGGER = logging.getLogger(__name__)
ARCHIVE_RETRY_SECONDS = 60

DEFAULT_ACCOUNT = {"initial_capital": 10000, "sizing": "margin", "order_amount": 200,
                   "leverage": 10, "fee_percent": .05, "slippage_ticks": 0}
CODE_STRATEGY = {
    "id": CODE_STRATEGY_ID, "kind": "code", "name": "EMA / SMA / RSI 同向交叉关键K",
    "version": "1.0.0", "params": {"prior_bars": 3, "exit_model": "rr15"},
    "description": "橙色EMA10、白色SMA10、RSI14；连续同向后交叉，从下一根起等待关键K。支持四种退出。",
}
KELTNER_STRATEGY = {
    "id": KELTNER_STRATEGY_ID, "kind": "code", "name": "双肯特纳通道 + DMI 逆势",
    "version": "1.0.0", "params": KELTNER_DEFAULTS, "default_interval": "1h",
    "description": "收盘越过蓝轨后，等关键 K 收回橙轨并确认 DMI。可加 ADX 过滤，按区间极值止损，固定 1R 止盈。",
}
CODE_STRATEGIES = {item["id"]: item for item in (CODE_STRATEGY, KELTNER_STRATEGY)}
MANUAL_TEMPLATE = {
    "id": "builtin_ema_sma_rsi", "kind": "manual", "name": "双均线与RSI（简单模板）", "version": "1",
    "description": "同根已收盘K的均线交叉与RSI过滤；可复制修改，不等同于同向关键K代码策略。",
    "definition": {
        "indicators": [{"id": "ema", "type": "EMA", "length": 10, "source": "close"},
                       {"id": "sma", "type": "SMA", "length": 10, "source": "close"},
                       {"id": "rsi", "type": "RSI", "length": 14, "source": "close"}],
        "long": {"enabled": True, "logic": "all", "conditions": [
            {"left": "ema", "op": "cross_up", "right": "sma"}, {"left": "rsi", "op": "gt", "right": 50}]},
        "short": {"enabled": True, "logic": "all", "conditions": [
            {"left": "ema", "op": "cross_down", "right": "sma"}, {"left": "rsi", "op": "lt", "right": 50}]},
        "long_exit": {"enabled": False, "logic": "all", "conditions": []},
        "short_exit": {"enabled": False, "logic": "all", "conditions": []},
        "exit": {"stop_type": "percent", "stop_percent": 1, "stop_indicator": "ema", "reward_risk": 1.5},
    },
}


def now_ms():
    return int(time.time() * 1000)


def numeric_candle(bar):
    # The transport preserves original decimal strings; the indicator engine
    # uses validated finite numbers and Decimal(str(price)) for tick rounding.
    return {**bar, **{key: float(bar[key]) for key in ("open", "high", "low", "close", "volume")}}


class Runtime:
    def __init__(self, task, state=None, *, legacy_task_names=()):
        self.task = copy.deepcopy(task)
        self.engine = PaperEngine(task["config"], state, legacy_task_names=legacy_task_names)
        self.lock = threading.RLock()
        self.replay_lock = threading.Lock()
        self.replay_generation = 0
        self.lifecycle = 0
        self.feed_queue = deque()
        self.feed_condition = threading.Condition()
        self.feed_worker_started = False
        self.partial = copy.deepcopy(task.get("display_partial"))
        self.last_save = 0.0
        self.recovery_retry_at = 0.0
        self.start_retry_scheduled = False
        self.deleted = False
        self.wecom_revision = 0
        self.chart_dirty = []


class ReplayCancellation:
    def __init__(self, closed, runtime, generation):
        self.closed, self.runtime, self.generation = closed, runtime, generation

    def is_set(self):
        return (self.closed.is_set() or self.runtime.deleted or self.runtime.task["manual_paused"] or
                self.runtime.replay_generation != self.generation)

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.is_set() and time.monotonic() < deadline:
            self.closed.wait(min(.1, max(0, deadline - time.monotonic())))
        return self.is_set()


class Manager:
    def __init__(self, store, client=None, feed_factory=MarketFeed, online=True, event_workers=True):
        self.store, self.client, self.feed_factory = store, client or BinancePublicClient(), feed_factory
        self.event_workers = event_workers
        self.lock = threading.RLock()
        self.tasks, self.feeds = {}, {}
        self.closed = threading.Event()
        self.wecom_lock = threading.Lock()
        self.wecom_webhook = store.read_wecom_webhook()
        self.wecom_queue = Queue(maxsize=100)
        self.wecom_thread = None
        self.market = {"symbols": store.get_setting("market_symbols", []), "status": "connecting", "error": None}
        for task, state in self.store.load_tasks():
            migration_events = []
            if "manual_paused" not in task:
                intent = self.store.manual_pause_intent(task["id"])
                task["manual_paused"] = intent if intent is not None else task["status"] == "paused"
                migration_events.append(self._event("pause_policy_updated",
                    "暂停原因已区分：行情恢复后自动继续；用户手动暂停保持",
                    {"manual_paused": task["manual_paused"], "inferred_from_full_history": intent is not None}))
            task.setdefault("recovery_in_progress", False)
            if "execution_policy" not in task:
                baseline = max(state.get("last_quote_timestamp_ms") or 0, state.get("last_bar_close_ms") or 0,
                               task.get("started_at_ms") or 0)
                task["replay_baseline_ms"] = baseline
                task["replay_cursor_ms"] = baseline
                task["execution_policy"] = {"manual_paused": False,
                    "end_requested": task.get("end_requested", False), "end_action": task.get("end_action")}
                task["replay_controls"] = []
                if (state.get("seen_trade_ids") and (state.get("last_quote_timestamp_ms") or 0) >= baseline):
                    state["last_trade_id"] = state["seen_trade_ids"][-1]
                migration_events.append(self._event("replay_enabled", "已启用历史成交补算；此前旧版跳过的缺口不覆盖现有账户",
                    {"baseline_ms": baseline}))
            task["recovery_requires_review"] = False
            legacy_names = self.store.task_name_history(task["id"]) if state.get("schema_version") == 1 else ()
            rt = Runtime(task, state, legacy_task_names=legacy_names)
            self.tasks[task["id"]] = rt
            self._save(rt, migration_events)
        self.online = False
        if online:
            self.start()

    def start(self):
        """The server registers production sources before paper recovery begins."""
        with self.lock:
            if self.online or self.closed.is_set():
                return
            self.online = True
        threading.Thread(target=self.refresh_market, name="market-catalog", daemon=True).start()
        for rt in list(self.tasks.values()):
            if rt.task["status"] in {"running", "paused", "starting"} or (
                    rt.task["status"] == "error" and rt.engine.state["position"]):
                rt.task["recovery_in_progress"] = True
                self._sync_status(rt)
                self._spawn_start(rt, restoring=True)
            elif rt.task["status"] == "stopped":
                self._capture_final_bar(rt)

    def refresh_market(self):
        try:
            symbols = self.client.symbols()
            self.market = {"symbols": symbols, "status": "connected", "error": None}
            if not self.closed.is_set():
                self.store.set_setting("market_symbols", symbols)
        except Exception as exc:
            self.market = {**self.market, "status": "error", "error": str(exc)}

    def strategies(self):
        return copy.deepcopy([*CODE_STRATEGIES.values(), MANUAL_TEMPLATE, *self.store.strategies()])

    def save_strategy(self, body, identifier=None):
        if not isinstance(body, dict):
            raise ValueError("策略设置必须为对象")
        name = body.get("name", "")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError("策略名称需要1至100个字符")
        definition = validate_manual(body.get("definition"))
        with self.lock:
            version = int(self.store.strategy(identifier)["version"]) + 1 if identifier else 1
            identifier = identifier or "manual_" + uuid.uuid4().hex
            item = {"id": identifier, "kind": "manual", "name": name.strip(), "version": str(version),
                    "definition": definition, "description": "手动指标条件策略", "created_at_ms": now_ms()}
            self.store.save_strategy(item)
        return item

    def _strategy_snapshot(self, supplied):
        if not isinstance(supplied, dict):
            raise ValueError("请选择策略")
        identifier = supplied.get("id")
        if identifier in CODE_STRATEGIES:
            strategy = CODE_STRATEGIES[identifier]
            if str(supplied.get("version", strategy["version"])) != strategy["version"]:
                raise ValueError("代码策略版本不存在")
            return {**copy.deepcopy(strategy), "params": supplied.get("params", strategy["params"])}
        if identifier == MANUAL_TEMPLATE["id"]:
            return copy.deepcopy(MANUAL_TEMPLATE)
        item = self.store.strategy(identifier, supplied.get("version"))
        return copy.deepcopy(item)

    def _config(self, body, identifier, previous_config=None):
        if not isinstance(body, dict):
            raise ValueError("任务设置必须为对象")
        config = {key: copy.deepcopy(body.get(key)) for key in ("name", "symbol", "interval")}
        config.update(id=identifier, strategy=self._strategy_snapshot(body.get("strategy")),
                      account=body.get("account", DEFAULT_ACCOUNT))
        config = validate_config(config)
        if config["strategy"]["id"] == KELTNER_STRATEGY_ID and config["interval"] != KELTNER_STRATEGY["default_interval"]:
            previous_config = previous_config or {}
            if (previous_config.get("strategy", {}).get("id") != KELTNER_STRATEGY_ID or
                    previous_config.get("interval") != config["interval"]):
                raise ValueError("双肯特纳通道 + DMI 逆势任务的周期须为 1h")
        return config

    def create(self, body):
        identifier = uuid.uuid4().hex
        config = self._config(body, identifier)
        task = {"id": identifier, "name": config["name"], "symbol": config["symbol"],
                "interval": config["interval"], "config": config, "status": "draft",
                "created_at_ms": now_ms(), "started_at_ms": None, "last_bar_time_ms": None,
                "last_quote_time_ms": None, "end_requested": False, "end_action": None,
                "manual_paused": False, "recovery_in_progress": False, "pause_reason": None,
                "execution_policy": {"manual_paused": False, "end_requested": False, "end_action": None},
                "replay_controls": [], "replay_cursor_ms": None, "replay_baseline_ms": None,
                "connection": {"status": "disconnected", "message": "尚未启动", "last_event_ms": None}}
        rt = Runtime(task)
        with self.lock:
            self.tasks[identifier] = rt
        with rt.lock:
            self._save(rt, [self._event("task_created", "独立模拟任务已保存；尚未开始接收信号")])
        if body.get("start") is True:
            self.action(identifier, "start")
        return {"id": identifier, "task": self.summary(rt)}

    def update(self, identifier, body):
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            if rt.task["status"] != "draft":
                raise ValueError("已运行的任务使用固定快照，请复制任务后调整")
            config = self._config(body, identifier, rt.task["config"])
            rt.task.update(config=config, name=config["name"], symbol=config["symbol"], interval=config["interval"])
            rt.engine = PaperEngine(config)
            self._save(rt, [self._event("task_updated", "草稿配置已更新")])
        if body.get("start") is True:
            self.action(identifier, "start")
        return {"id": identifier, "task": self.summary(rt)}

    def rename(self, identifier, name):
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            name = validate_task_name(name)
            previous_name = rt.task["name"]
            if name != previous_name:
                task = {**rt.task, "name": name, "config": {**rt.task["config"], "name": name}}
                self._save(rt, [self._event("task_renamed", "任务名称已更新",
                                           {"previous_name": previous_name, "name": name})], task=task)
                rt.task = task
            return {"id": identifier, "task": self.summary(rt)}

    def notification_settings(self):
        with self.wecom_lock:
            return {"wecom_configured": bool(self.wecom_webhook)}

    def configure_wecom(self, webhook):
        if isinstance(webhook, str):
            webhook = webhook.strip().replace(r"https\://", "https://", 1)
        webhook = validate_webhook(webhook)
        with self.wecom_lock:
            self.store.write_wecom_webhook(webhook)
            self.wecom_webhook = webhook
        return self.notification_settings()

    def test_wecom(self):
        with self.wecom_lock:
            webhook = self.wecom_webhook
        if not webhook:
            raise ValueError("请先配置企业微信 Webhook")
        send_message(webhook, "模拟交易提醒\n企业微信消息推送已连通。")
        return {"sent": True}

    def set_task_notifications(self, identifier, enabled):
        if type(enabled) is not bool:
            raise ValueError("推送开关必须是布尔值")
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            if enabled != rt.task.get("wecom_enabled", False):
                task = {**rt.task, "wecom_enabled": enabled}
                message = "已开启企业微信开仓信号推送" if enabled else "已关闭企业微信开仓信号推送"
                self._save(rt, [self._event("wecom_settings", message)], task=task)
                rt.task = task
                rt.wecom_revision += 1
            return {"id": identifier, "task": self.summary(rt)}

    def _queue_wecom(self, rt, events):
        if self.closed.is_set() or not rt.task.get("wecom_enabled") or rt.task["status"] != "running":
            return
        for event in events:
            if event["type"] != "entry_signal" or event["data"].get("execution_context"):
                continue
            with self.wecom_lock:
                if not self.wecom_webhook:
                    return
                try:
                    self.wecom_queue.put_nowait((rt, rt.lifecycle, rt.wecom_revision, event))
                except Full:
                    LOGGER.warning("WeCom queue full for task %s", rt.task["id"])
                    return
                if self.wecom_thread is None:
                    self.wecom_thread = threading.Thread(target=self._deliver_wecom, name="wecom-notifications", daemon=True)
                    self.wecom_thread.start()

    def _deliver_wecom(self):
        while not self.closed.is_set():
            try:
                rt, lifecycle, revision, event = self.wecom_queue.get(timeout=.25)
            except Empty:
                continue
            with rt.lock:
                if (not self._is_current(rt, lifecycle) or rt.wecom_revision != revision or
                        rt.task["status"] != "running" or not rt.task.get("wecom_enabled")):
                    continue
                task = rt.task
                quote = (rt.engine.state["last_price"], rt.engine.state["last_quote_timestamp_ms"])
                filters = rt.engine.state["filters"] or {}
                tick_size, qty_step = filters.get("tick_size"), filters.get("qty_step")
                with self.wecom_lock:
                    webhook = self.wecom_webhook
            signal_time = event["data"]["signal_time_ms"]
            event_data = {"signal_time_ms": signal_time}
            if now_ms() >= entry_signal_expiry_ms(task, signal_time):
                result = self._event("wecom_expired", "开仓信号已过期，未发送", event_data)
            else:
                try:
                    send_message(webhook, entry_message(task, event, *quote, tick_size=tick_size, qty_step=qty_step))
                    result = self._event("wecom_sent", "企业微信已接收开仓信号", event_data)
                except WeComError as exc:
                    result = self._event("wecom_failed", str(exc), event_data)
                except Exception:
                    result = self._event("wecom_failed", "企业微信推送处理失败", event_data)
            with rt.lock:
                if not self.closed.is_set() and not rt.deleted:
                    try:
                        self.store.append_event(rt.task["id"], result)
                    except sqlite3.Error:
                        LOGGER.warning("Could not save WeCom delivery status for task %s", rt.task["id"])

    def copy_task(self, identifier, body):
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            config = copy.deepcopy(rt.task["config"])
        config["name"] = body.get("name") or config["name"] + " · 对照"
        config["start"] = False
        return self.create(config)

    def _get(self, identifier):
        with self.lock:
            rt = self.tasks.get(identifier)
        if rt is None or rt.deleted:
            raise KeyError("任务不存在")
        return rt

    @staticmethod
    def _event(kind, message, data=None):
        return {"type": kind, "time_ms": now_ms(), "message": message, "data": data or {}}

    @staticmethod
    def _ensure_present(rt):
        if rt.deleted:
            raise KeyError("任务不存在")

    def _save(self, rt, events=(), *, task=None):
        # Asynchronous final-candle work or a previously captured shutdown
        # reference must not recreate a task after its deletion committed.
        with rt.lock:
            if rt.deleted:
                return
            task = rt.task if task is None else task
            task["display_partial"] = copy.deepcopy(rt.partial)
            self.store.save(task, rt.engine.state, events, rt.chart_dirty)
            rt.chart_dirty = []
            rt.last_save = time.monotonic()
            if events:
                self._queue_wecom(rt, events)

    def summary(self, rt):
        with rt.lock:
            self._ensure_present(rt)
            return {**self._task_view(rt), "account": rt.engine.account_view()}

    @staticmethod
    def _can_restart(rt):
        if rt.task["status"] != "stopped":
            return False
        if rt.engine.state["initialized"]:
            return rt.task.get("replay_cursor_ms") is not None
        return rt.task.get("stop_mode") in {"manual", "force"}

    def _task_view(self, rt):
        return {**copy.deepcopy(rt.task), "can_restart": self._can_restart(rt),
                "wecom_enabled": rt.task.get("wecom_enabled", False)}

    def _is_current(self, rt, lifecycle):
        return not self.closed.is_set() and not rt.deleted and rt.lifecycle == lifecycle

    @staticmethod
    def _mark_stopped(task, mode="manual"):
        task.update(status="stopped", pause_reason=None, recovery_in_progress=False,
                    replay_progress=None, stopped_at_ms=now_ms(),
                    stop_checkpoint_ms=task.get("replay_cursor_ms"), stop_mode=mode)
        task["connection"] = {**task["connection"], "status": "disconnected", "message": "任务已结束"}

    def list_tasks(self):
        with self.lock:
            tasks = list(self.tasks.values())
        results = []
        for rt in tasks:
            try:
                results.append(self.summary(rt))
            except KeyError:
                continue
        return results

    def task_sidebar(self):
        tasks = self.list_tasks()
        folders, memberships = self.store.task_folders()
        return {"tasks": [{**task, "folder_id": memberships.get(task["id"])} for task in tasks],
                "folders": folders}

    def save_task_folder(self, name, identifier=None):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
            raise ValueError("文件夹名称需要 1 至 40 个字符")
        name = name.strip()
        if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in name):
            raise ValueError("文件夹名称不能包含控制字符")
        create = identifier is None
        return {"folder": self.store.save_task_folder(uuid.uuid4().hex if create else identifier, name, create=create)}

    def delete_task_folder(self, identifier):
        self.store.delete_task_folder(identifier)
        return {"deleted": True}

    def move_task_to_folder(self, identifier, folder_id):
        if folder_id is not None and (not isinstance(folder_id, str) or not folder_id):
            raise ValueError("文件夹 ID 无效")
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            self.store.move_task_to_folder(identifier, folder_id)
        return {"id": identifier, "folder_id": folder_id}

    def detail(self, identifier):
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            result = rt.engine.view()
            result["task"] = self._task_view(rt)
            if result.get("position"):
                result["trades"] = result["trades"] + [copy.deepcopy(result["position"])]
            preview_metadata = None
            # Roll back to the last confirmed indicator state for every
            # intrabar preview. Only on_bar may commit it to strategy state.
            if rt.partial:
                bar = rt.partial
                if not result["chart"]["candles"] or bar["open_time_ms"] // 1000 > result["chart"]["candles"][-1]["time"]:
                    result["chart"]["candles"].append({"time": bar["open_time_ms"] // 1000,
                        **{key: bar[key] for key in ("open", "high", "low", "close", "volume")},
                        "closed": bar.get("closed", False), "context_only": bar.get("context_only", False)})
                    if not bar.get("closed", False) and not bar.get("context_only", False):
                        values = rt.engine.preview_indicators(bar)
                        ready = {key: value for key, value in values.items() if value is not None}
                        if ready:
                            preview_time = bar["open_time_ms"] // 1000
                            preview_metadata = {"time": preview_time, "values": ready, "confirmed": False}
                            for series in result["chart"]["indicators"]:
                                if series["id"] in ready:
                                    point = {"time": preview_time, "value": ready[series["id"]], "preview": True}
                                    series["data"].append(point)
                                    series["preview"] = {"time": preview_time, "value": point["value"], "confirmed": False}
            result["logs"] = self.store.logs(identifier)
            result["metadata"].update(gap_policy="断线或手动暂停后，从账户检查点按真实历史成交补算至今；暂停期间账户冻结",
                                       last_price=rt.engine.state["last_price"],
                                       market_source=rt.task["connection"].get("source", "not_connected"))
            result["metadata"]["tail_candle_context_only"] = bool(rt.partial and rt.partial.get("context_only"))
            result["metadata"]["indicator_preview"] = preview_metadata
            return result

    def _capture_final_bar(self, rt):
        """Preserve the actual exchange candle containing a final intrabar fill.

        It is chart context only. It never advances frozen strategy state or
        creates orders, and incomplete OHLC is explicitly marked incomplete.
        """
        with rt.lock:
            if rt.deleted or rt.task.get("stop_mode") == "force":
                return
            lifecycle = rt.lifecycle
            stamp = rt.engine.state["last_quote_timestamp_ms"]
            last_close = rt.engine.state["last_bar_close_ms"]
            if stamp is None or last_close is None:
                return
            step = INTERVAL_MS[rt.task["interval"]]
            opened = stamp // step * step
            if opened < last_close:
                return
            if rt.partial and rt.partial.get("closed") and rt.partial.get("open_time_ms") == opened:
                return
            config = copy.deepcopy(rt.task["config"])
        def capture():
            try:
                rows = self.client.klines(config["symbol"], config["interval"], limit=1,
                                          start_ms=opened, end_ms=opened + step - 1)
                current = self.client.server_time()
                if not rows or rows[0]["open_time_ms"] != opened:
                    return
                candle = dict(numeric_candle(rows[0]), context_only=True,
                              closed=rows[0]["close_time_ms"] + 1 <= current)
                with rt.lock:
                    if not self._is_current(rt, lifecycle) or rt.task["status"] != "stopped":
                        return
                    rt.partial = candle
                    if candle["closed"]:
                        rt.chart_dirty.append(dict(candle, indicators={}))
                    self._save(rt)
            except Exception:
                # The last received partial is already persisted. A network
                # failure must not change the closed account or invent OHLC.
                return
        threading.Thread(target=capture, name="final-candle-" + rt.task["id"][:8], daemon=True).start()

    def chart(self, identifier, before=None, around=None, limit=500):
        rt = self._get(identifier)
        with rt.lock:
            self._ensure_present(rt)
            bars, more = self.store.candles(identifier, before, around, limit)
            indicators = rt.engine.chart_indicators(bars)
        candles = [{"time": b["open_time_ms"] // 1000, "closed": True,
                    **{key: b[key] for key in ("open", "high", "low", "close", "volume")}} for b in bars]
        return {"candles": candles, "indicators": indicators, "has_more": more}

    def action(self, identifier, action):
        rt = self._get(identifier)
        should_start = should_detach = False
        with rt.lock:
            self._ensure_present(rt)
            status = rt.task["status"]
            if action == "restart" or (action == "start" and status == "stopped"):
                if not self._can_restart(rt):
                    raise ValueError("该任务没有可恢复的检查点")
                task = copy.deepcopy(rt.task)
                engine = PaperEngine(rt.task["config"], rt.engine.snapshot())
                restoring = engine.state["initialized"]
                pending_exit = engine.state["pending_exit"]
                if pending_exit and pending_exit["reason"] == "manual_stop":
                    engine.state["pending_exit"] = None
                task.update(status="starting", manual_paused=False, end_requested=False, end_action=None,
                            pause_reason="connection", recovery_in_progress=True, replay_progress=None,
                            replay_controls=[], execution_policy={"manual_paused": False, "end_requested": False,
                                                                   "end_action": None},
                            connection={"status": "connecting", "message": "正在从任务结束检查点恢复" if restoring else "正在初始化行情",
                                        "last_event_ms": None})
                self.store.save(task, engine.state, [self._event(
                    "restarted", "正在从结束检查点补算历史成交、K线与账户" if restoring else "正在按原任务配置初始化行情",
                    {"checkpoint_ms": task.get("replay_cursor_ms")})], rt.chart_dirty)
                rt.task, rt.engine = task, engine
                rt.chart_dirty = []
                rt.last_save = time.monotonic()
                self._invalidate_lifecycle(rt)
                should_start = True
                events = None
            elif action == "force_stop":
                if status == "stopped":
                    return {"id": identifier, "task": self.summary(rt)}
                if status not in {"starting", "running", "paused", "error"}:
                    raise ValueError("该任务当前不能强制结束")
                task = copy.deepcopy(rt.task)
                task.update(manual_paused=False, end_requested=True, end_action=None,
                            replay_controls=[], display_partial=copy.deepcopy(rt.partial))
                self._mark_stopped(task, "force")
                task["connection"]["message"] = "已强制结束，保留账户检查点与持仓"
                self.store.save(task, rt.engine.state, [self._event(
                    "force_stopped", "已强制结束，保留最后确认的账户、策略状态和持仓",
                    {"checkpoint_ms": task["stop_checkpoint_ms"], "stopped_at_ms": task["stopped_at_ms"]})],
                    rt.chart_dirty)
                rt.task = task
                rt.chart_dirty = []
                rt.last_save = time.monotonic()
                self._invalidate_lifecycle(rt)
                should_detach = True
                events = None
            elif action == "start":
                if status not in {"draft", "error"}:
                    raise ValueError("只有草稿、异常任务或有检查点的已结束任务可启动")
                rt.task["status"] = "starting"
                rt.task["pause_reason"] = "connection"
                rt.task["recovery_in_progress"] = True
                if status == "draft":
                    rt.task["end_requested"] = False
                    rt.task["manual_paused"] = False
                should_start = True
                events = [self._event("starting", "正在加载合约限制和历史K线，预热期间不下单")]
            elif action in {"pause", "resume"}:
                if action == "pause":
                    if status not in {"running", "paused"} or rt.task.get("end_requested"):
                        raise ValueError("只有未结束的运行任务可暂停模拟")
                    rt.replay_generation += 1
                    rt.task["manual_paused"] = True
                    rt.task["manual_pause_checkpoint_ms"] = rt.task.get("replay_cursor_ms")
                    rt.task["recovery_in_progress"] = False
                    rt.task["replay_progress"] = None
                    events = [self._event("paused", "模拟已暂停，账户和策略状态冻结；恢复时补算暂停期间", {
                        "checkpoint_ms": rt.task["manual_pause_checkpoint_ms"]})]
                else:
                    if not rt.task.get("manual_paused") or rt.task.get("end_requested"):
                        raise ValueError("只有手动暂停的任务可恢复模拟")
                    rt.replay_generation += 1
                    rt.task["manual_paused"] = False
                    rt.task["recovery_in_progress"] = True
                    should_start = True
                    events = [self._event("resumed", "正在从暂停检查点补算至今，完成后继续实时模拟")]
                self._sync_status(rt)
            elif action in {"stop", "close"}:
                if status not in {"running", "paused", "error"}:
                    raise ValueError("该任务当前不能结束")
                control = {"id": uuid.uuid4().hex, "action": action, "time_ms": now_ms()}
                rt.task["end_requested"] = True
                if action == "close" or rt.task.get("end_action") != "close":
                    rt.task["end_action"] = action
                events = [self._event("ending", "请求平仓并结束" if action == "close" else "请求结束任务", control)]
                if rt.task["manual_paused"]:
                    rt.task["manual_paused"] = False
                    rt.task["recovery_in_progress"] = True
                    should_start = True
                if (rt.task["recovery_in_progress"] or rt.task["replay_controls"]) and rt.engine.state["initialized"]:
                    rt.task["replay_controls"].append(control)
                else:
                    events += apply_control(rt.engine, rt.task["execution_policy"], control)
                    if rt.task["execution_policy"].get("end_requested") and not rt.engine.state["position"]:
                        self._mark_stopped(rt.task)
                        should_detach = True
                        events.append(self._event("stopped", "任务已结束，保留完整账户与交易记录"))
                self._sync_status(rt)
            else:
                raise ValueError("不支持的任务操作")
            if events is not None:
                self._save(rt, events)
            lifecycle = rt.lifecycle
        if should_start:
            self._spawn_start(rt, lifecycle=lifecycle)
        if should_detach:
            self._detach(rt, lifecycle, background=action == "force_stop")
        return {"id": identifier, "task": self.summary(rt)}

    @staticmethod
    def _invalidate_lifecycle(rt):
        rt.lifecycle += 1
        rt.replay_generation += 1
        # A network request may outlive its replay cancellation. A new run owns
        # an independent lock and feed worker while the stale request unwinds.
        rt.replay_lock = threading.Lock()
        rt.start_retry_scheduled = False
        rt.recovery_retry_at = 0.0
        with rt.feed_condition:
            rt.feed_queue.clear()
            rt.feed_worker_started = False
            rt.feed_condition.notify_all()

    def _consume_controls(self, rt, through_ms):
        events = []
        remaining = []
        for control in rt.task["replay_controls"]:
            if control["time_ms"] <= through_ms:
                events += apply_control(rt.engine, rt.task["execution_policy"], control)
            else:
                remaining.append(control)
        rt.task["replay_controls"] = remaining
        policy = rt.task["execution_policy"]
        if policy.get("end_requested") and not rt.engine.state["position"]:
            self._mark_stopped(rt.task)
        return events

    def _spawn_start(self, rt, restoring=False, lifecycle=None):
        lifecycle = rt.lifecycle if lifecycle is None else lifecycle
        threading.Thread(target=self._start, args=(rt, restoring, lifecycle),
                         name="start-" + rt.task["id"][:8], daemon=True).start()

    def _schedule_start_retry(self, rt, restoring, lifecycle, delay):
        with rt.lock:
            if not self._is_current(rt, lifecycle) or rt.start_retry_scheduled or rt.task["status"] in {"draft", "stopped"}:
                return
            rt.start_retry_scheduled = True
        def retry():
            if self.closed.wait(delay):
                return
            with rt.lock:
                if not self._is_current(rt, lifecycle):
                    return
                rt.start_retry_scheduled = False
                if rt.task["status"] in {"draft", "stopped"}:
                    return
            self._start(rt, restoring, lifecycle)
        threading.Thread(target=retry, name="retry-start-" + rt.task["id"][:8], daemon=True).start()

    def _sync_status(self, rt):
        """Derive execution availability from current intent while holding rt.lock."""
        task = rt.task
        if task["status"] in {"draft", "stopped"}:
            task["pause_reason"] = None
            return
        if task["status"] == "error":
            task["pause_reason"] = "error"
            return
        if task.get("end_requested"):
            task.update(status="paused", pause_reason="ending")
        elif task.get("manual_paused"):
            task.update(status="paused", pause_reason="manual")
        elif task.get("recovery_in_progress") or task["connection"]["status"] != "connected":
            task.update(status="paused", pause_reason="connection")
        else:
            task.update(status="running", pause_reason=None)

    def _start(self, rt, restoring=False, lifecycle=None):
        lifecycle = rt.lifecycle if lifecycle is None else lifecycle
        try:
            with rt.lock:
                if not self._is_current(rt, lifecycle) or rt.task["status"] == "stopped":
                    return
                config = rt.task["config"]
            server_now = self.client.server_time()
            filters = {k: float(v) for k, v in self.client.filters(config["symbol"]).items()
                       if k in {"tick_size", "qty_step", "min_qty", "min_notional", "max_qty"} and v is not None}
            with rt.lock:
                if not self._is_current(rt, lifecycle):
                    return
                initialized = rt.engine.state["initialized"]
            if not initialized:
                bars = [numeric_candle(bar) for bar in self.client.klines(config["symbol"], config["interval"], limit=601)]
                completed = [bar for bar in bars if bar["close_time_ms"] + 1 <= server_now]
                with rt.lock:
                    if not self._is_current(rt, lifecycle) or rt.task["status"] == "stopped":
                        return
                    events = rt.engine.bootstrap(completed, filters, server_now)
                    rt.chart_dirty += copy.deepcopy(rt.engine.state["bars"])
                    rt.partial = next((bar for bar in bars if bar["close_time_ms"] + 1 > server_now), None)
                    rt.task["last_bar_time_ms"] = rt.engine.state["last_bar_close_ms"]
                    rt.task["started_at_ms"] = rt.task["started_at_ms"] or server_now
                    rt.task["replay_cursor_ms"] = server_now
                    rt.task["replay_baseline_ms"] = server_now
                    self._save(rt, events)
            else:
                self._reconcile(rt, server_now, "后台重启或任务恢复", lifecycle=lifecycle, await_feed=True)
                with rt.lock:
                    if not self._is_current(rt, lifecycle) or rt.task["status"] == "stopped":
                        return
                    rt.engine.state["filters"] = filters
            with rt.lock:
                if not self._is_current(rt, lifecycle) or rt.task["status"] == "stopped":
                    return
                rt.task["recovery_in_progress"] = True
                rt.task["connection"] = {"status": "connecting", "message": "正在连接币安实时行情", "last_event_ms": None}
                self._sync_status(rt)
                self._save(rt, [self._event("restored" if restoring else "ready",
                    "运行状态已恢复；行情补齐后按手动暂停设置继续" if restoring else "预热完成，等待连接正常后的新信号")])
            self._attach(rt, lifecycle)
        except MarketDataError as exc:
            if not self.closed.is_set():
                archive_pending = isinstance(exc, TradeArchiveUnavailable)
                delay = ARCHIVE_RETRY_SECONDS if archive_pending else 5
                message = "等待币安历史成交归档" if archive_pending else "初始化或恢复行情暂时失败"
                with rt.lock:
                    if not self._is_current(rt, lifecycle) or rt.task["status"] in {"draft", "stopped"}:
                        return
                    if rt.task["manual_paused"]:
                        rt.task["recovery_in_progress"] = False
                        self._sync_status(rt)
                        self._save(rt)
                        return
                    rt.task["recovery_in_progress"] = True
                    rt.task["connection"] = {"status": "recovering", "message": f"{message}，{delay} 秒后自动重试。{exc}",
                                              "last_event_ms": now_ms()}
                    self._sync_status(rt)
                    self._save(rt, [self._event("start_retry", f"{message}，{delay} 秒后自动重试",
                                                {"error": str(exc), "checkpoint_ms": rt.task.get("replay_cursor_ms")})])
                self._schedule_start_retry(rt, restoring, lifecycle, delay)
        except Exception as exc:
            if not self.closed.is_set():
                self._fail(rt, str(exc), lifecycle)

    def _reconcile(self, rt, server_now=None, reason="实时行情断线恢复", lifecycle=None, *, await_feed=False):
        # Only one replay can own an account. HTTP controls remain responsive
        # while public history is fetched; they are queued with effective times.
        with rt.lock:
            lifecycle = rt.lifecycle if lifecycle is None else lifecycle
            if not self._is_current(rt, lifecycle):
                return
            replay_lock = rt.replay_lock
        with replay_lock:
            with rt.lock:
                if (not self._is_current(rt, lifecycle) or not rt.engine.state["initialized"] or
                        rt.task["status"] in {"draft", "stopped"} or rt.task["manual_paused"]):
                    return
                rt.task["recovery_in_progress"] = True
                self._sync_status(rt)
                self._save(rt)
                engine = PaperEngine(rt.task["config"], rt.engine.snapshot())
                cursor = rt.task.get("replay_cursor_ms") or rt.task.get("started_at_ms") or engine.state["last_bar_close_ms"]
                after_id = engine.state.get("last_trade_id")
                policy = copy.deepcopy(rt.task["execution_policy"])
                policy["strategy_error"] = rt.task["status"] == "error"
                controls = copy.deepcopy(rt.task["replay_controls"])
                generation = rt.replay_generation
            horizon = self.client.server_time() if server_now is None else server_now
            if horizon < cursor:
                raise MarketDataError("交易所时间早于账户恢复游标，等待时钟恢复")

            def replay_progress(stamp, count):
                return {"from_ms": cursor, "through_ms": stamp, "target_ms": horizon, "quotes": count}

            def progress(stamp, count):
                with rt.lock:
                    if self._is_current(rt, lifecycle) and generation == rt.replay_generation and not rt.task["manual_paused"]:
                        rt.task["replay_progress"] = replay_progress(stamp, count)

            def commit(result, *, complete=False):
                with rt.lock:
                    if not self._is_current(rt, lifecycle) or rt.task["status"] in {"draft", "stopped"}:
                        if complete:
                            return False
                        raise MarketDataError("任务状态已更新，保留上次已提交的账户状态")
                    if generation != rt.replay_generation or rt.task["manual_paused"]:
                        raise MarketDataError("暂停或恢复操作已更新，保留上次已提交的账户状态")
                    through_ms = result["through_ms"]
                    applied = set(result["applied_controls"])
                    remaining = [item for item in rt.task["replay_controls"] if item["id"] not in applied]
                    if any(item["time_ms"] <= (horizon if complete else through_ms) for item in remaining):
                        raise MarketDataError("恢复中新增操作落在本轮历史内，将按操作时点重新补算")
                    task = copy.deepcopy(rt.task)
                    task.update(execution_policy=copy.deepcopy(result["policy"]), replay_controls=remaining,
                                replay_cursor_ms=through_ms, last_bar_time_ms=engine.state["last_bar_close_ms"],
                                last_quote_time_ms=engine.state["last_quote_timestamp_ms"],
                                recovery_in_progress=not complete or await_feed,
                                replay_progress=None if complete else replay_progress(through_ms, result["quote_count"]))
                    events = list(result["events"])
                    if complete:
                        task["recovery_requires_review"] = False
                        task["last_replay"] = {"from_ms": cursor, "through_ms": through_ms,
                            "completed_at_ms": now_ms(), "quotes": result["quote_count"], "bars": result["bar_count"]}
                        if result["stopped"]:
                            self._mark_stopped(task)
                            task["connection"]["message"] = "历史补算已完成，任务已结束"
                        events.append(self._event("history_replayed", "历史成交与K线已补算，账户及交易记录已同步", task["last_replay"]))
                        if result["bar_count"]:
                            events.append(self._event("data_gap", "已按真实历史成交补齐%d根K线及对应账户变动" % result["bar_count"]))
                        if not await_feed and not task.get("end_requested") and task["status"] != "error":
                            events.append(self._event("auto_resumed", "历史账户已补齐，继续实时模拟"))
                    # Save the trade-ID cursor, account, logs and candles atomically.
                    # The private engine keeps running after an intermediate commit.
                    saved_engine = engine if complete else PaperEngine(task["config"], engine.state)
                    self.store.save(task, saved_engine.state, events, rt.chart_dirty + result["candles"])
                    rt.task, rt.engine = task, saved_engine
                    rt.chart_dirty = []
                    rt.last_save = time.monotonic()
                    if rt.partial and rt.partial["open_time_ms"] < saved_engine.state["last_bar_close_ms"]:
                        rt.partial = None
                    self._sync_status(rt)
                    return task["status"] == "stopped"

            result = replay(engine, self.client, cursor, horizon, after_id, policy, controls,
                            ReplayCancellation(self.closed, rt, generation), now_ms(), progress, commit)
            if commit(result, complete=True):
                self._detach(rt, lifecycle)

    def _attach(self, rt, lifecycle=None):
        key = (rt.task["symbol"], rt.task["interval"])
        with rt.lock:
            lifecycle = rt.lifecycle if lifecycle is None else lifecycle
            if not self._is_current(rt, lifecycle) or rt.task["status"] in {"stopped", "draft"}:
                return
            with self.lock:
                pair = self.feeds.get(key)
                new = pair is None
                if new:
                    token = object()
                    pair = {"tasks": {}, "token": token, "connection": {
                        "status": "connecting", "message": "正在连接公开行情", "last_event_ms": None},
                        "feed": self.feed_factory(*key, on_event=lambda k, d: self._feed_event(key, k, d, token),
                                                  client=self.client)}
                    self.feeds[key] = pair
                pair["tasks"][rt.task["id"]] = lifecycle
            if not new:
                rt.task["connection"] = copy.deepcopy(pair["connection"])
                rt.task["recovery_in_progress"] = True
                self._sync_status(rt)
                self._save(rt)
        if not new and pair["connection"]["status"] == "connected":
            if self._try_reconcile(rt, pair["connection"], lifecycle):
                with rt.lock:
                    if not self._is_current(rt, lifecycle) or rt.task["status"] == "stopped":
                        return
                    self._sync_status(rt)
                    self._save(rt)
        if new:
            pair["feed"].start()
            with self.lock:
                orphan = self.feeds.get(key) is not pair
            if orphan:
                pair["feed"].stop()

    def _detach(self, rt, lifecycle=None, background=False):
        key = (rt.task["symbol"], rt.task["interval"])
        stop = None
        with rt.lock:
            if lifecycle is not None and (rt.lifecycle != lifecycle or rt.task["status"] != "stopped"):
                return
            with self.lock:
                pair = self.feeds.get(key)
                if pair:
                    pair["tasks"].pop(rt.task["id"], None)
                    if not pair["tasks"]:
                        stop = self.feeds.pop(key)["feed"]
            if rt.task["status"] == "stopped":
                self._capture_final_bar(rt)
        if stop:
            if background:
                threading.Thread(target=stop.stop, daemon=True).start()
            else:
                stop.stop()

    def _fail(self, rt, message, lifecycle=None):
        with rt.lock:
            lifecycle = rt.lifecycle if lifecycle is None else lifecycle
            if not self._is_current(rt, lifecycle) or rt.task["status"] == "stopped":
                return
            rt.task["status"] = "error"
            rt.task["pause_reason"] = "error"
            rt.task["connection"] = {"status": "error", "message": message, "last_event_ms": now_ms()}
            events = rt.engine.cancel_setup("运行错误：取消未成交开仓")
            self._save(rt, events + [self._event("error", message)])
        # Existing positions still receive prices and protective exits even
        # when a candle/strategy operation failed. Start/retry can reconcile.
        if rt.engine.state["position"]:
            self._attach(rt, lifecycle)

    def _try_reconcile(self, rt, connection=None, lifecycle=None):
        lifecycle = rt.lifecycle if lifecycle is None else lifecycle
        with rt.lock:
            if rt.task["connection"].get("waiting_for_archive") and time.monotonic() < rt.recovery_retry_at:
                return False
        try:
            self._reconcile(rt, lifecycle=lifecycle)
            with rt.lock:
                return self._is_current(rt, lifecycle) and rt.task["status"] != "stopped"
        except MarketDataError as exc:
            # A working quote transport with a temporarily failing REST
            # backfill must keep retrying, rather than become a strategy error.
            with rt.lock:
                if not self._is_current(rt, lifecycle) or rt.task["status"] in {"draft", "stopped"}:
                    return False
                if rt.task["manual_paused"]:
                    rt.task["recovery_in_progress"] = False
                    self._sync_status(rt)
                    self._save(rt)
                    return False
                if connection is not None:
                    rt.task["connection"] = {"source": connection.get("source", "binance_ws"),
                                              "last_event_ms": connection.get("received_ms", now_ms())}
                archive_pending = isinstance(exc, TradeArchiveUnavailable)
                delay = ARCHIVE_RETRY_SECONDS if archive_pending else 5
                message = "等待币安历史成交归档" if archive_pending else "行情补齐请求暂时失败"
                rt.task["connection"].update(status="recovering", waiting_for_archive=archive_pending,
                                              message=f"{message}，{delay} 秒后自动重试。{exc}")
                rt.task["recovery_in_progress"] = True
                rt.recovery_retry_at = time.monotonic() + delay
                self._sync_status(rt)
                events = [self._event("recovery_retry", f"{message}，{delay} 秒后自动重试",
                                      {"error": str(exc), "checkpoint_ms": rt.task.get("replay_cursor_ms")})]
                self._save(rt, events)
            return False

    def _feed_event(self, key, kind, data, token=None):
        if self.closed.is_set():
            return
        if kind in {"bar", "partial"}:
            data = numeric_candle(data)
        with self.lock:
            pair = self.feeds.get(key)
            if not pair or (token is not None and pair["token"] is not token):
                return
            if pair and kind == "connection":
                pair["connection"] = {"status": data["status"], "message": data.get("message", ""),
                                      "last_event_ms": data.get("received_ms", now_ms()),
                                      "source": data.get("source", "binance_ws")}
            targets = [(self.tasks[i], lifecycle) for i, lifecycle in pair["tasks"].items() if i in self.tasks]
        for rt, lifecycle in targets:
            if not self.event_workers:
                self._deliver_feed_event(rt, kind, data, lifecycle)
                continue
            with rt.feed_condition:
                if not self._is_current(rt, lifecycle) or (rt.task["manual_paused"] and kind in {"quote", "bar"}):
                    continue
                if len(rt.feed_queue) >= 4000:
                    # A task falling behind replays the exchange history from
                    # its account checkpoint, without blocking other accounts.
                    rt.feed_queue.clear()
                    rt.feed_queue.append(("connection", {"status": "reconnecting", "message": "任务行情积压，补算历史", "received_ms": now_ms()}))
                    rt.feed_queue.append(("connection", {"status": "connected", "message": "正在补算历史积压", "received_ms": now_ms()}))
                rt.feed_queue.append((kind, copy.deepcopy(data)))
                if not rt.feed_worker_started:
                    rt.feed_worker_started = True
                    threading.Thread(target=self._task_feed_worker, args=(rt, lifecycle),
                                     name="account-" + rt.task["id"][:8], daemon=True).start()
                rt.feed_condition.notify()

    def _task_feed_worker(self, rt, lifecycle):
        while True:
            with rt.feed_condition:
                if not self._is_current(rt, lifecycle):
                    return
                if not rt.feed_queue:
                    rt.feed_condition.wait(.5)
                    continue
                kind, data = rt.feed_queue.popleft()
            self._deliver_feed_event(rt, kind, data, lifecycle)

    def _deliver_feed_event(self, rt, kind, data, lifecycle=None):
        with rt.lock:
            lifecycle = rt.lifecycle if lifecycle is None else lifecycle
            if not self._is_current(rt, lifecycle) or (rt.task["manual_paused"] and kind in {"quote", "bar"}):
                return
        try:
            if kind == "connection" and data.get("status") == "connected":
                if not self._try_reconcile(rt, data, lifecycle):
                    return
            elif kind in {"quote", "partial", "bar"}:
                with rt.lock:
                    retry = (rt.task.get("recovery_in_progress") and rt.task["connection"]["status"] == "recovering" and
                             rt.task["status"] in {"running", "paused"} and time.monotonic() >= rt.recovery_retry_at)
                if retry and self._try_reconcile(rt, lifecycle=lifecycle):
                    with rt.lock:
                        if self._is_current(rt, lifecycle) and rt.task["status"] not in {"draft", "stopped", "error"}:
                            rt.task["connection"].update(status="connected", message="历史成交、K线与账户已补齐，继续接收实时数据")
                            self._sync_status(rt)
                            events = [self._event("recovery_complete", "历史成交、指标与账户补算完成")]
                            if rt.task["status"] == "running":
                                events.append(self._event("auto_resumed", "历史补算完成，继续实时模拟"))
                            self._save(rt, events)
            if kind == "quote":
                # The gap may contain trades from before the close. Replay
                # those in exchange order before advancing a shared candle.
                with rt.lock:
                    if rt.task["recovery_in_progress"]:
                        return
                    previous_id = rt.engine.state.get("last_trade_id")
                    next_id = data.get("trade_id")
                    missing = (previous_id is not None and next_id is not None and
                               str(previous_id).isdigit() and str(next_id).isdigit() and
                               int(next_id) > int(previous_id) + 1)
                if missing and not self._try_reconcile(rt, lifecycle=lifecycle):
                    return
                # Quotes and confirmed candles arrive on distinct channels.
                # Hold the first post-close trade on this account worker only.
                before_quote = getattr(self.client, "before_quote", None)
                if before_quote is not None:
                    with rt.lock:
                        if rt.task["recovery_in_progress"]:
                            return
                        key = rt.task["symbol"], rt.task["interval"]
                        opened = rt.engine.state["last_bar_close_ms"]
                    if opened is not None and data["timestamp_ms"] >= opened + INTERVAL_MS[key[1]]:
                        pending = before_quote(key, opened)
                        if pending is not None and data["timestamp_ms"] < opened + 2 * INTERVAL_MS[key[1]]:
                            self._deliver_feed_event(rt, "bar", numeric_candle(pending), lifecycle)
                        elif not self._try_reconcile(rt, lifecycle=lifecycle):
                            return
                        with rt.lock:
                            if (not self._is_current(rt, lifecycle) or rt.task["recovery_in_progress"]
                                    or rt.engine.state["last_bar_close_ms"] <= opened):
                                return
            elif kind == "bar":
                with rt.lock:
                    if rt.task["recovery_in_progress"]:
                        return
                    missing = data["open_time_ms"] > (rt.engine.state["last_bar_close_ms"] or 0)
                if missing and not self._try_reconcile(rt, lifecycle=lifecycle):
                    return
            detach = False
            with rt.lock:
                if not self._is_current(rt, lifecycle):
                    return
                if rt.task["manual_paused"] and kind in {"quote", "bar"}:
                    return
                protective_error = rt.task["status"] == "error" and rt.engine.state["initialized"] and kind in {"quote", "partial", "connection"}
                if rt.task["status"] not in {"running", "paused"} and not protective_error:
                    return
                events = []
                if kind == "connection":
                    was_connection_paused = rt.task.get("pause_reason") == "connection"
                    rt.task["connection"] = {"status": data["status"], "message": data.get("message", ""),
                        "last_event_ms": data.get("received_ms", now_ms()), "source": data.get("source", "binance_ws")}
                    if data["status"] != "connected":
                        # The last account checkpoint is replayed intact.
                        rt.task["recovery_in_progress"] = True
                    else:
                        rt.task["recovery_in_progress"] = False
                    self._sync_status(rt)
                    if was_connection_paused and rt.task["status"] == "running":
                        events.append(self._event("auto_resumed", "历史成交与账户已补齐，继续实时模拟"))
                    events.append(self._event("connection", data.get("message", data["status"])))
                elif kind == "partial":
                    rt.partial = data
                elif kind == "quote":
                    if rt.task["recovery_in_progress"]:
                        return
                    events += self._consume_controls(rt, data["timestamp_ms"])
                    if rt.task["status"] == "stopped":
                        self._save(rt, events)
                        threading.Thread(target=self._detach, args=(rt, lifecycle), daemon=True).start()
                        return
                    events += rt.engine.on_quote(float(data["price"]), data["timestamp_ms"], data.get("trade_id"),
                                                max(data.get("received_ms", now_ms()), data["timestamp_ms"]))
                    rt.task["last_quote_time_ms"] = rt.engine.state["last_quote_timestamp_ms"]
                    rt.task["replay_cursor_ms"] = max(rt.task.get("replay_cursor_ms") or 0, data["timestamp_ms"])
                    rt.task["connection"]["last_event_ms"] = data.get("received_ms", now_ms())
                    if rt.task["execution_policy"].get("end_requested") and not rt.engine.state["position"]:
                        self._mark_stopped(rt.task)
                        detach = True
                        events.append(self._event("stopped", "持仓已结束，任务完成"))
                elif kind == "bar":
                    if (rt.task["recovery_in_progress"] or
                            data["open_time_ms"] < (rt.engine.state.get("last_bar_close_ms") or 0)):
                        return
                    events += self._consume_controls(rt, data["close_time_ms"] + 1)
                    if rt.task["status"] == "stopped":
                        self._save(rt, events)
                        threading.Thread(target=self._detach, args=(rt, lifecycle), daemon=True).start()
                        return
                    policy = rt.task["execution_policy"]
                    events += rt.engine.on_bar(data, max(data.get("event_time_ms", now_ms()), data["close_time_ms"] + 1),
                                               allow_entries=(rt.task["status"] != "error" and
                                                   not policy["manual_paused"] and not rt.task["recovery_in_progress"] and
                                                   not policy.get("end_requested") and rt.task["connection"]["status"] == "connected"))
                    rt.chart_dirty.append(copy.deepcopy(rt.engine.state["bars"][-1]))
                    rt.task["last_bar_time_ms"] = rt.engine.state["last_bar_close_ms"]
                    if rt.partial and rt.partial["open_time_ms"] <= data["open_time_ms"]:
                        rt.partial = None
                if events or kind in {"bar", "connection"} or time.monotonic() - rt.last_save > 5:
                    self._save(rt, events)
            if detach:
                self._detach(rt, lifecycle)
        except Exception as exc:
            self._fail(rt, str(exc), lifecycle)

    def delete(self, identifier):
        rt = self._get(identifier)
        with rt.lock:
            if rt.deleted:
                raise KeyError("任务不存在")
            if rt.task["status"] not in {"draft", "stopped"} or rt.engine.state["position"] or rt.engine.state["pending_order"]:
                raise ValueError("仅可删除无持仓的草稿或已结束任务")
            previous_status = rt.task["status"]
            rt.deleted = True
            rt.task["status"] = "deleted"
            try:
                self.store.delete(identifier)
            except Exception:
                rt.deleted = False
                rt.task["status"] = previous_status
                raise
            with self.lock:
                self.tasks.pop(identifier, None)
                pair = self.feeds.get((rt.task["symbol"], rt.task["interval"]))
                if pair:
                    pair["tasks"].pop(identifier, None)
        self._detach(rt)

    def shutdown(self):
        self.closed.set()
        with self.lock:
            feeds = [p["feed"] for p in self.feeds.values()]
            self.feeds.clear()
        for feed in feeds:
            feed.stop()
        for rt in list(self.tasks.values()):
            with rt.lock:
                self._save(rt)
