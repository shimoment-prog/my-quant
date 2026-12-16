"""Persisted U-margined execution for a dedicated Binance subaccount."""

import copy
import hashlib
import json
import logging
import math
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, DecimalException
from pathlib import Path

from .binance_execution import BinanceExecution, ExchangeError, ExchangeRequestCancelled
from .engine import KELTNER_STRATEGY_ID
from .live_credentials import CredentialVault
from .live_signals import LiveSignals
from .service import now_ms, numeric_candle
from .wecom import live_event_message, live_trade_message, send_message, validate_webhook, WeComError

BEIJING = timezone(timedelta(hours=8))
HOUR_MS = 3_600_000
PROTECTION_TIMEOUT_MS = 8_000
CONNECTION_WARNING_MS = 90_000
CRITICAL_CONNECTION_ALERT_MS = 120_000
POSITION_MODE_REFRESH_MS = 30_000
HEDGE_SIDES = {"LONG", "SHORT"}
INACTIVE_TASKS = {"draft", "stopped", "archived"}
FINISHING_TASKS = {"stopping", "closing"}
TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
RISK_FIELDS = {
    "margin": (0.01, 1_000_000),
    "leverage": (1, 5),
    "slippage_bps": (0, 500),
    "max_loss": (0.01, 1_000_000),
    "signal_ttl_seconds": (1, 86_400),
}
MARGIN_MODES = {"ISOLATED": "逐仓", "CROSSED": "全仓"}
DEFAULT_MARGIN_MODE = "ISOLATED"
CROSS_ACCOUNT_FIELDS = ("availableBalance", "totalCrossWalletBalance", "totalCrossUnPnl", "totalMaintMargin")
LOGGER = logging.getLogger(__name__)
ENVIRONMENTS = ("demo", "production")
TRADE_NOTICES = {"entry_filled", "protection_confirmed", "closed"}
SHUTDOWN_TIMEOUT_SECONDS = 15
SHUTDOWN_DRAIN_SECONDS = 8


class EntryRejected(ValueError):
    """A confirmed risk-limit rejection that invalidates the signal."""


def decimal(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("币安返回非有限数值")
    return number


def rounded(value, step, rounding=ROUND_FLOOR):
    return (value / step).to_integral_value(rounding=rounding) * step


def bounded_fields(payload, spec, saved=None):
    values = dict(saved or {})
    for field, (low, high) in spec.items():
        raw = payload.get(field, values.get(field))
        if type(raw) not in (int, float) or not low <= raw <= high or not math.isfinite(raw):
            raise ValueError(f"{field} 须在 {low} 至 {high} 之间")
        if field in {"leverage", "signal_ttl_seconds"}:
            if raw != int(raw):
                raise ValueError(f"{field} 须为整数")
            raw = int(raw)
        values[field] = raw
    return values


def margin_settings(config):
    mode = config.get("margin_mode", DEFAULT_MARGIN_MODE)
    return mode, config.get("auto_add_margin", False) if mode == "ISOLATED" else False


def opening_notice_details(trade):
    fields = ("side", "quantity", "entry_reference", "entry_fill", "stop", "target", "leverage", "entry_time_ms")
    return {
        "trade_id": trade["id"],
        **{field: trade[field] for field in fields},
        "exact_quantity": trade.get("exact_quantity", trade["quantity"]),
        "margin": trade.get("margin"),
        "margin_mode": MARGIN_MODES.get(trade.get("margin_mode")),
    }


def usdt_asset(account):
    assets = account.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if isinstance(asset, dict) and asset.get("asset") == "USDT":
                return asset
    raise ValueError("未查到 U 本位账户余额")


def entry_config(payload, saved=None):
    config = bounded_fields(payload, RISK_FIELDS, saved)
    margin_mode = payload.get("margin_mode", config.get("margin_mode", DEFAULT_MARGIN_MODE))
    if not isinstance(margin_mode, str) or margin_mode not in MARGIN_MODES:
        raise ValueError("保证金模式请选择逐仓或全仓")
    auto_add_margin = payload.get("auto_add_margin", config.get("auto_add_margin", False))
    if type(auto_add_margin) is not bool:
        raise ValueError("自动追加保证金请选择开启或关闭")
    config.update(margin_mode=margin_mode, auto_add_margin=auto_add_margin if margin_mode == "ISOLATED" else False)
    return config


class LiveService:
    def __init__(self, runtime, paper_service, *, environment=None, exchange=None, clock=now_ms, vault=None):
        self.paper = paper_service
        self.clock = clock
        startup_environment = os.getenv("QUANT_LIVE_ENV", "demo")
        if startup_environment not in ENVIRONMENTS:
            raise ValueError("QUANT_LIVE_ENV 须为 demo 或 production")
        self.environment = startup_environment if environment is None else environment
        if self.environment not in ENVIRONMENTS:
            raise ValueError("请选择合约测试或正式子账户")
        key = os.getenv("QUANT_LIVE_API_KEY")
        secret = os.getenv("QUANT_LIVE_API_SECRET")
        self.uses_env = self.environment == startup_environment and bool(key or secret)
        self.vault = vault if vault is not None else CredentialVault(runtime)
        self.credentials_lock = threading.Lock()
        self.exchange = exchange
        self.execution_allowed = self.environment == "demo" or (
            startup_environment == "production" and os.getenv("QUANT_LIVE_ENABLE") == "1")
        self.enabled = exchange is not None and self.execution_allowed
        self.lock = threading.RLock()
        self.draining = threading.Event()
        self.closed = threading.Event()
        self.reconciling = threading.Event()
        self.started = False
        self.worker = None
        self.notifier = None
        self.connected = None
        self.last_reconciled_ms = None
        self._account_view = (None, None, None, "")
        self.last_open_order_margin = None
        self.connection_failed_since_ms = None
        self.connection_alert_level = None
        self.hedge_mode = None
        self.position_mode_checked_ms = None
        self.account_positions = {}
        self.heartbeat_ms = None
        self.series = {}
        self.contracts = {}
        self.wecom_webhook_path = runtime / f"wecom-webhook-{self.environment}"
        try:
            self.wecom_webhook = self.wecom_webhook_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            self.wecom_webhook = None
        database_path = (runtime / f"execution-{self.environment}.sqlite3").resolve()
        self._read_uri = database_path.as_uri() + "?mode=ro"
        self.db = sqlite3.connect(database_path, check_same_thread=False)
        self._db_closed = False
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS task_folders (
                id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE
            );
            CREATE TABLE IF NOT EXISTS task_folder_memberships (
                task_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
                folder_id TEXT NOT NULL REFERENCES task_folders(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS task_folder_memberships_folder ON task_folder_memberships(folder_id);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, task_id TEXT, time_ms INTEGER NOT NULL, type TEXT NOT NULL,
                message TEXT NOT NULL, data TEXT NOT NULL, delivery TEXT, attempts INTEGER DEFAULT 0,
                retry_ms INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS events_task ON events (task_id, id);
        """)
        self.tasks = {row["id"]: json.loads(row["body"]) for row in self.db.execute("SELECT * FROM jobs")}
        # An interrupted outage still needs its escalation or recovery after restart.
        latest = self.db.execute("SELECT data FROM events WHERE type='connection' ORDER BY id DESC LIMIT 1").fetchone()
        if latest:
            incident = json.loads(latest["data"])
            level = incident.get("severity")
            if level in ("log", "warning", "critical") and type(incident.get("started_ms")) is int:
                self.connection_failed_since_ms = incident["started_ms"]
                self.connection_alert_level = None if level == "log" else level
        self._startup_reconciliation = any(
            task.get("control", task.get("status", "draft")) not in INACTIVE_TASKS for task in self.tasks.values())
        self.settings = {row["key"]: json.loads(row["body"]) for row in self.db.execute("SELECT * FROM settings")}
        self.connection_message = ""
        self.api_connections = {}
        for environment in ENVIRONMENTS:
            try:
                credentials = self._load_credentials(environment)
                if environment == self.environment and credentials and exchange is None:
                    self._attach_exchange(credentials[0], self._execution_client(credentials, environment))
                self.api_connections[environment] = self._api_status(
                    environment, "unchecked" if credentials else "unconfigured",
                    "已保存，等待验证" if credentials else "请配置币安 API")
            except ValueError as exc:
                self.api_connections[environment] = self._api_status(environment, "unavailable", str(exc))
                if environment == self.environment:
                    self.connection_message = str(exc)
            if environment == self.environment and exchange is not None:
                self.api_connections[environment] = self._api_status(environment, "unchecked", "等待验证")
        self._account_view = (None, None, None, self.connection_message)

    def _execution_client(self, credentials, environment):
        return BinanceExecution(*credentials, environment, stop_event=self.closed, entry_stop_event=self.draining)

    def start(self):
        with self.lock:
            self.started = True
            self._start_workers()

    def _start_workers(self):
        if self.started and self.enabled and self.worker is None and not self.draining.is_set():
            self.worker = threading.Thread(target=self._run, name="binance-execution", daemon=True)
            self.worker.start()
            self.notifier = threading.Thread(target=self._deliver, name="execution-wecom", daemon=True)
            self.notifier.start()

    def heartbeat(self):
        return {"heartbeat_ms": self.heartbeat_ms, "configured": self.enabled, "environment": self.environment}

    def begin_shutdown(self):
        self.draining.set()

    def close(self, *, deadline=None):
        self.begin_shutdown()
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS if deadline is None else deadline
        drain_until = deadline - (SHUTDOWN_TIMEOUT_SECONDS - SHUTDOWN_DRAIN_SECONDS)
        workers = tuple(worker for worker in (self.worker, self.notifier) if worker)
        for worker in workers:
            worker.join(max(0, drain_until - time.monotonic()))
        self.closed.set()
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
        if any(worker.is_alive() for worker in workers):
            return False
        if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return False
        try:
            if not self._db_closed:
                self.db.close()
                self._db_closed = True
            return True
        finally:
            self.lock.release()

    def _credential_source(self, environment):
        if environment == self.environment and self.uses_env:
            return "environment"
        return "keychain" if self.vault.supported else None

    def _load_credentials(self, environment):
        source = self._credential_source(environment)
        if source == "environment":
            key, secret = os.getenv("QUANT_LIVE_API_KEY"), os.getenv("QUANT_LIVE_API_SECRET")
            if not key or not secret:
                raise ValueError("服务端 API 配置缺少 Key 或 Secret")
            return key, secret
        return self.vault.load(environment) if source == "keychain" else None

    @staticmethod
    def _marker(key):
        return hashlib.sha256(key.encode()).hexdigest()

    def _attach_exchange(self, key, client):
        marker = self._marker(key)
        if self.settings.get("credential_id") not in (None, marker):
            raise ValueError("当前运行目录绑定了另一 API Key，请核对账户")
        self._setting("credential_id", marker)
        self.exchange = client
        self.enabled = self.execution_allowed
        self.connected = self.last_reconciled_ms = None
        self.connection_message = ""
        self._account_view = (None, None, None, "")

    def _api_status(self, environment, status, message, *, checked=False):
        source = self._credential_source(environment)
        return {
            "environment": environment, "status": status, "message": message,
            "checked_ms": self.clock() if checked else None,
            "can_configure": source == "keychain", "source": source if status != "unconfigured" else None,
        }

    @staticmethod
    def _probe(client):
        account = client.account()
        if not isinstance(account.get("assets"), list) or not isinstance(account.get("positions"), list):
            raise ExchangeError("币安 U 本位账户响应无法核对")

    def api_connection(self, payload, *, save=False):
        environment = payload.get("environment", self.environment)
        if environment not in ENVIRONMENTS:
            raise ValueError("请选择合约测试或正式子账户")
        with self.credentials_lock:
            if save:
                if self._credential_source(environment) != "keychain":
                    raise ValueError("此环境的凭据由服务端配置")
                credentials = (payload.get("api_key"), payload.get("api_secret"))
                if any(not isinstance(value, str) or not 1 <= len(value) <= 256 for value in credentials):
                    raise ValueError("请填写 API Key 和 API Secret")
                client = self._execution_client(credentials, environment)
                with self.lock:
                    self._check_key_replacement(environment, credentials[0])
            else:
                try:
                    credentials = self._load_credentials(environment)
                except ValueError as exc:
                    return self._set_api_status(environment, "unavailable", str(exc))
                if credentials is None:
                    return self._set_api_status(environment, "unconfigured", "请配置币安 API")
                client = self._execution_client(credentials, environment)
            try:
                self._probe(client)
            except ExchangeError as exc:
                if save:
                    # A failing replacement leaves the saved connection status intact.
                    return self._api_status(environment, "unavailable", str(exc), checked=True)
                return self._set_api_status(environment, "unavailable", str(exc), checked=True)
            with self.lock:
                if self.draining.is_set():
                    raise ValueError("交易服务正在关闭")
                if save:
                    self._check_key_replacement(environment, credentials[0])
                    self.vault.store(environment, *credentials)
                    if environment == self.environment:
                        # Existing tasks can only be resumed by starting the configured service.
                        if self.exchange is not None or all(task["control"] == "draft" for task in self.tasks.values()):
                            self._attach_exchange(credentials[0], client)
                            self._start_workers()
                return self._set_api_status(environment, "available", "U 本位账户只读连接可用", checked=True)

    def _check_key_replacement(self, environment, key):
        if environment != self.environment:
            saved = self.vault.load(environment)
            if saved and saved[0] != key:
                raise ValueError("此环境已绑定 API Key，请先核对已有部署")
            return
        marker = self.settings.get("credential_id")
        if marker not in (None, self._marker(key)):
            raise ValueError("当前运行目录绑定了另一 API Key，请核对账户")

    def _set_api_status(self, environment, status, message, *, checked=False):
        with self.lock:
            result = self._api_status(environment, status, message, checked=checked)
            self.api_connections[environment] = result
            return result

    def connection_status(self):
        return copy.deepcopy(self.api_connections[self.environment])

    def configure_wecom(self, webhook):
        if isinstance(webhook, str):
            webhook = webhook.strip().replace(r"https\://", "https://", 1)
        webhook = validate_webhook(webhook)
        with self.lock:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.wecom_webhook_path.parent,
                                             prefix=".wecom-", delete=False) as tmp:
                staged = Path(tmp.name)
                try:
                    tmp.write(webhook + "\n")
                    tmp.flush()
                    os.replace(staged, self.wecom_webhook_path)
                finally:
                    staged.unlink(missing_ok=True)
            self.wecom_webhook = webhook
        return {"wecom_configured": True}

    def test_wecom(self):
        with self.lock:
            webhook = self.wecom_webhook
        if not webhook:
            raise ValueError("请先配置企业微信 Webhook")
        message = live_event_message(self.environment, "wecom_test", "", self.clock(), {}, {})
        send_message(webhook, message)
        return {"sent": True}

    def _setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))
        self.settings[key] = value

    def _save(self, task, event=None):
        task["updated_ms"] = self.clock()
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                            (task["id"], json.dumps(task, ensure_ascii=False, allow_nan=False)))
            if event:
                self._journal(task["id"], *event)

    def _journal(self, task_id, kind, message, data=None, notify=False):
        task = self.tasks.get(task_id) if notify and kind not in TRADE_NOTICES else None
        if task:
            context = task.get("trade") or task.get("signal") or {}
            if context.get("side"):
                data = {"side": context["side"], **(data or {})}
        self.db.execute(
            "INSERT INTO events(task_id,time_ms,type,message,data,delivery) VALUES (?,?,?,?,?,?)",
            (task_id, self.clock(), kind, message, json.dumps(data or {}, ensure_ascii=False),
             "pending" if notify else None))

    def _state(self, task, status, message, kind=None, data=None, notify=False):
        if task.get("control") in FINISHING_TASKS and status != task["control"]:
            status = task["control"]
        previous = task["status"], task.get("message")
        task.update(status=status, message=message)
        if (status, message) != previous or kind:
            event = (kind or status, message, data, notify)
            self._save(task, event)
        else:
            self._save(task)

    def _get(self, identifier):
        try:
            return self.tasks[identifier]
        except KeyError:
            raise KeyError("实盘任务不存在") from None

    @contextmanager
    def _read_snapshot(self):
        # A WAL reader sees committed data without waiting for the execution lock.
        with closing(sqlite3.connect(self._read_uri, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            yield db

    def _public(self, task, *, db=None):
        fields = ("id", "source_task_id", "name", "symbol", "interval", "status", "config", "position",
                  "signal", "message", "updated_ms", "strategy", "control")
        db = self.db if db is None else db
        membership = db.execute("SELECT folder_id FROM task_folder_memberships WHERE task_id=?",
                                (task["id"],)).fetchone()
        trade = task.get("trade") or {}
        manual_close = trade.get("manual_close") or {}
        return {**{key: copy.deepcopy(task.get(key)) for key in fields},
                "folder_id": membership["folder_id"] if membership else None,
                "has_open_trade": bool(trade),
                "has_pending_order": bool(task.get("order") or manual_close and not manual_close.get("final")),
                "can_retry_close": bool(task.get("control") == "closing" and manual_close.get("retryable"))}

    def snapshot(self):
        with self._read_snapshot() as db:
            reconciling = self.reconciling.is_set()
            reconciled, account, connected, message = self._account_view
            settings = {row["key"]: json.loads(row["body"]) for row in db.execute(
                "SELECT key,body FROM settings WHERE key IN ('paused','limits')")}
            tasks = db.execute("SELECT json_remove(body, '$.checkpoint', '$.trades') FROM jobs ORDER BY rowid")
            return {
                "environment": self.environment, "configured": self.exchange is not None, "enabled": self.enabled,
                "position_mode": ("hedge" if self.hedge_mode else "one_way") if self.hedge_mode is not None else None,
                "paused": settings.get("paused", False), "account": copy.deepcopy(account),
                "limits": settings.get("limits", {"max_notional": None, "daily_loss": None}),
                "connected": connected, "message": message, "last_reconciled_ms": reconciled,
                "reconciling": reconciling, "shutting_down": self.draining.is_set(),
                "api_connection": self.connection_status(), "api_connections": copy.deepcopy(self.api_connections),
                "notifications": {"wecom_configured": bool(self.wecom_webhook)},
                "tasks": [self._public(json.loads(row[0]), db=db) for row in tasks],
                "folders": [dict(row) for row in db.execute("SELECT id,name FROM task_folders ORDER BY rowid")],
            }

    def save_task_folder(self, name, identifier=None):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
            raise ValueError("文件夹名称需要 1 至 40 个字符")
        name = name.strip()
        if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in name):
            raise ValueError("文件夹名称不能包含控制字符")
        with self.lock, self.db:
            try:
                if identifier is None:
                    identifier = uuid.uuid4().hex
                    self.db.execute("INSERT INTO task_folders(id,name) VALUES(?,?)", (identifier, name))
                elif self.db.execute("UPDATE task_folders SET name=? WHERE id=?", (name, identifier)).rowcount == 0:
                    raise KeyError("文件夹不存在")
            except sqlite3.IntegrityError as exc:
                raise ValueError("文件夹名称已存在") from exc
        return {"folder": {"id": identifier, "name": name}}

    def delete_task_folder(self, identifier):
        with self.lock, self.db:
            if self.db.execute("DELETE FROM task_folders WHERE id=?", (identifier,)).rowcount == 0:
                raise KeyError("文件夹不存在")
        return {"deleted": True}

    def move_task_to_folder(self, identifier, folder_id):
        if folder_id is not None and (not isinstance(folder_id, str) or not folder_id):
            raise ValueError("文件夹 ID 无效")
        with self.lock, self.db:
            self._get(identifier)
            if folder_id is None:
                self.db.execute("DELETE FROM task_folder_memberships WHERE task_id=?", (identifier,))
            elif self.db.execute(
                "INSERT INTO task_folder_memberships(task_id,folder_id) "
                "SELECT ?,id FROM task_folders WHERE id=? "
                "ON CONFLICT(task_id) DO UPDATE SET folder_id=excluded.folder_id",
                (identifier, folder_id),
            ).rowcount == 0:
                raise KeyError("文件夹不存在")
        return {"id": identifier, "folder_id": folder_id}

    def detail(self, identifier):
        with self._read_snapshot() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError("实盘任务不存在")
            task = json.loads(row["body"])
            chart = LiveSignals.saved_chart(task.get("checkpoint"))
            events = db.execute("SELECT * FROM events WHERE task_id=? OR task_id IS NULL ORDER BY id DESC LIMIT 150",
                                (identifier,))
            return {
                "task": self._public(task, db=db), "bars": chart["candles"], "indicators": chart["indicators"],
                "trades": task["trades"] + ([task["trade"]] if task.get("trade") else []),
                "events": [{"time_ms": row["time_ms"], "type": row["type"], "message": row["message"],
                            "data": json.loads(row["data"])} for row in events],
            }

    def create(self, payload):
        source_id = payload.get("source_task_id")
        if not isinstance(source_id, str) or not source_id:
            raise ValueError("请选择已经验证的模拟任务")
        rt = self.paper._get(source_id)
        with rt.lock:
            source = copy.deepcopy(rt.task)
        source_config = source["config"]
        strategy = source_config["strategy"]
        if source.get("status") == "draft" or source["interval"] != "1h" or strategy["id"] != KELTNER_STRATEGY_ID:
            raise ValueError("首版支持已启动过的 1 小时双肯特纳通道 + DMI 模拟任务")
        config = entry_config(payload)
        with self.lock:
            task = {
                "id": uuid.uuid4().hex, "source_task_id": source_id, "name": source["name"],
                "symbol": source["symbol"], "interval": "1h", "strategy": strategy, "source_config": source_config,
                "status": "draft", "control": "draft", "config": config, "signal": None, "position": None,
                "trade": None, "trades": [], "order": None, "checkpoint": None,
            }
            self._state(task, "draft", "等待启动")
            self.tasks[task["id"]] = task
            return self._public(task)

    def configure(self, identifier, payload):
        with self.lock:
            task = self._get(identifier)
            effective = task["config"]
            config = entry_config(payload, effective)
            if margin_settings(config) != margin_settings(effective):
                if task["control"] not in {"draft", "paused", "blocked", "stopped"} or any(
                    task.get(field) for field in ("position", "trade", "order")
                ):
                    raise ValueError("请先暂停任务并核对本任务的仓位和订单已清空，再调整保证金设置")
                task.update(signal=None, validated=False)
                if task["status"] == "blocked":
                    task["message"] = "保证金设置已保存，恢复后重新核对币安设置"
            task["config"] = config
            self._save(task, ("config", "已保存开仓配置，下一个信号使用新参数", None, False))
            return self._public(task)

    def delete_task(self, identifier):
        with self.lock:
            task = self._get(identifier)
            if task["control"] != "draft" or any(task.get(key) for key in ("order", "trade", "position", "trades")):
                raise ValueError("只有空草稿可以删除，已启动的任务请停止后归档")
            with self.db:
                self.db.execute("DELETE FROM events WHERE task_id=?", (identifier,))
                self.db.execute("DELETE FROM jobs WHERE id=?", (identifier,))
            del self.tasks[identifier]
            self.series.pop(identifier, None)
        return {"deleted": True}

    def set_limits(self, payload):
        limits = bounded_fields(payload, {"max_notional": (0.01, 1_000_000_000), "daily_loss": (0.01, 1_000_000_000)})
        with self.lock:
            self._setting("limits", limits)
        return limits

    def account_action(self, action):
        if action not in {"pause", "resume"}:
            raise ValueError("不支持的账户操作")
        with self.lock:
            self._setting("paused", action == "pause")
            if action == "pause":
                for task in self.tasks.values():
                    if task["control"] == "running" and not task.get("order"):
                        self._discard_signal(task, "账户已暂停开仓")
            else:
                for task in self.tasks.values():
                    if task["control"] == "running":
                        task["entry_after_ms"] = self.clock()
                        self._save(task)
        return self.snapshot()

    def task_action(self, identifier, action):
        with self.lock:
            task = self._get(identifier)
            previous = task["control"]
            if action in {"start", "resume"}:
                if not self.enabled:
                    raise ValueError(self.connection_message or "请先在服务端配置币安交易连接")
                if not self.settings.get("limits"):
                    raise ValueError("请先保存账户总敞口与日亏损上限")
                if (action == "start" and previous != "draft") or (
                    action == "resume" and previous not in {"paused", "takeover", "blocked", "stopped", "running"}
                ):
                    raise ValueError("当前状态不支持此操作")
                if previous == "running":
                    raise ValueError("任务正在运行")
                others = self._same_symbol_tasks(task)
                if others:
                    try:
                        hedge = self._read_hedge_mode()
                    except ExchangeError as exc:
                        raise ValueError("暂时无法确认币安持仓模式，请重试") from exc
                    if not hedge:
                        raise ValueError("单向持仓下，同一合约只能运行一个实盘任务")
                    if any(other["config"]["leverage"] != task["config"]["leverage"] for other in others):
                        raise ValueError("同一合约的多空仓位共用杠杆，请将任务配置为相同倍数")
                    if any(margin_settings(other["config"]) != margin_settings(task["config"]) for other in others):
                        raise ValueError("同一合约的多空任务须使用相同保证金设置")
                task.update(control="running", entry_after_ms=self.clock(), recheck_takeover=previous == "takeover",
                            validated=False)
                self._state(task, "recovering", "等待币安核对")
            elif action in {"pause", "takeover"}:
                if previous in INACTIVE_TASKS or previous in FINISHING_TASKS:
                    raise ValueError("当前状态不支持此操作")
                if previous == "takeover" and action == "pause":
                    raise ValueError("任务处于人工接管")
                task["control"] = "paused" if action == "pause" else "takeover"
                if not task.get("order"):
                    task["signal"] = None
                self._state(task, task["control"], "已暂停新开仓" if action == "pause" else "人工管理仓位及保护单")
            elif action in {"stop", "close"}:
                self._request_task_finish(task, action)
            elif action == "archive" and previous == "stopped":
                task["control"] = "archived"
                self._state(task, "archived", "任务已归档")
            elif action == "restore" and previous == "archived":
                task["control"] = "stopped"
                self._state(task, "stopped", "已从归档恢复")
            else:
                raise ValueError("不支持的实盘任务操作")
            return self._public(task)

    def _request_task_finish(self, task, action):
        previous = task["control"]
        if previous in INACTIVE_TASKS:
            raise ValueError("当前状态不支持此操作")
        if action == "stop" and previous in FINISHING_TASKS:
            return
        if action == "close":
            trade = task.get("trade")
            if not trade and not task.get("order"):
                raise ValueError("该任务没有可核对的仓位或开仓委托")
            if previous == "closing":
                attempt = (trade or {}).get("manual_close") or {}
                if not attempt.get("retryable"):
                    return
                del trade["manual_close"]
        task["control"] = "closing" if action == "close" else "stopping"
        task.pop("recheck_takeover", None)
        if not task.get("order"):
            task["signal"] = None
        message = ("等待币安核对仓位并提交市价平仓" if action == "close"
                   else "已停止新开仓，等待持仓和委托全部退出")
        self._state(task, task["control"], message, "close_requested" if action == "close" else "stop_requested")

    def _same_symbol_tasks(self, task):
        return [
            other for other in self.tasks.values()
            if other["id"] != task["id"] and other["symbol"] == task["symbol"] and other["control"] not in INACTIVE_TASKS
        ]

    def _read_hedge_mode(self):
        now = self.clock()
        if self.position_mode_checked_ms is None or now - self.position_mode_checked_ms >= POSITION_MODE_REFRESH_MS:
            self.hedge_mode = self.exchange.position_mode()
            self.position_mode_checked_ms = now
        return self.hedge_mode

    @staticmethod
    def _owned_position_side(task):
        exposure = task.get("trade") or task.get("order")
        return exposure.get("position_side", "BOTH") if exposure else None

    @staticmethod
    def _position_side_args(position_side):
        return {"position_side": position_side} if position_side in HEDGE_SIDES else {}

    @staticmethod
    def _orders_for_position_side(orders, position_side):
        if any(row.get("positionSide") not in HEDGE_SIDES for row in orders):
            raise ValueError("币安双向订单缺少可核对的持仓方向")
        return [row for row in orders if row["positionSide"] == position_side]

    def _run(self):
        while not self.draining.is_set():
            try:
                self.tick()
                self.heartbeat_ms = self.clock()
            except Exception:
                LOGGER.exception("execution tick failed")
            self.draining.wait(3)

    def tick(self):
        with self.lock:
            if not self.enabled or self.draining.is_set():
                return
            jobs = [task for task in self.tasks.values() if task["control"] not in INACTIVE_TASKS]
            if not jobs:
                return
            self.reconciling.set()
            try:
                self._connection_supervised(jobs)
            finally:
                self.reconciling.clear()

    def _connection_supervised(self, jobs):
        failure = None
        try:
            account = self._account_snapshot()
        except ExchangeRequestCancelled:
            return
        except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
            failure = exc
            account = None
        for task in jobs:
            if self.draining.is_set():
                return
            try:
                self._tick_task(task, account)
            except ExchangeRequestCancelled:
                return
            except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
                failure = failure or exc
                if task["control"] == "running":
                    self._state(task, "recovering", "对账或行情中断，暂停开仓")
                elif task["control"] in FINISHING_TASKS:
                    self._state(task, task["control"], "等待交易连接恢复并完成仓位核对")
            except Exception:
                failure = failure or ExchangeError("程序处理异常")
                LOGGER.exception("execution task failed")
                if task["control"] == "running":
                    self._state(task, "recovering", "程序处理异常，暂停开仓")
        if not self.draining.is_set():
            message = (str(failure) or "对账未完成") if failure is not None else ""
            self._record_connection(message, jobs, account, getattr(failure, "diagnostics", None))

    def _connection_alert_delay(self, jobs):
        """Only defer alerts when all known exposure is accounted for and protected."""
        protected = set()
        for task in jobs:
            trade = task.get("trade") or {}
            close = trade.get("manual_close")
            if task.get("order") or trade.get("emergency_id") or (close and not close.get("final")):
                return 0, "开仓或平仓结果待确认"
            position = task.get("position")
            if not trade and not position:
                continue
            if (task["control"] in {"closing", "blocked", "takeover"} or task.get("recheck_takeover")
                    or not trade.get("stop_id_confirmed") or not trade.get("target_id_confirmed")
                    or not trade.get("protection_pair_active")):
                return 0, "持仓或止盈止损状态待核对"
            protected.add((task["symbol"], trade.get("position_side", "BOTH")))
        if self.last_open_order_margin is None:
            return 0, "账户仓位和委托尚未核对"
        if self.last_open_order_margin:
            return 0, "账户存在占用保证金的挂单"
        if any(value and key not in protected for key, value in self.account_positions.items()):
            return 0, "账户存在未核对保护单的仓位"
        reason = "持仓的止盈止损已确认" if protected else "账户空仓且无待处理委托"
        return CONNECTION_WARNING_MS, reason

    def _record_connection(self, message, jobs, account, diagnostics=None):
        connected = not message
        now = self.clock()
        started = self.connection_failed_since_ms
        elapsed = max(0, now - started) if started is not None else 0
        data = {"started_ms": started if started is not None else now, "elapsed_seconds": elapsed // 1000}
        if connected:
            if started is not None:
                with self.db:
                    self._journal(None, "connection", "交易连接已恢复并完成本轮对账",
                                  {**data, "severity": "recovered"}, self.connection_alert_level is not None)
            self.connection_failed_since_ms = None
            self.connection_alert_level = None
            self.last_reconciled_ms = now
            self._startup_reconciliation = False
        else:
            delay, reason = self._connection_alert_delay(jobs)
            level = None
            if not delay or elapsed >= CRITICAL_CONNECTION_ALERT_MS:
                level = "critical"
            elif elapsed >= delay:
                level = "warning"
            # Never downgrade or repeat a notification within one outage.
            notify = level is not None and self.connection_alert_level not in (level, "critical")
            if started is None or notify:
                data.update(detail=message, severity=level or "log", risk_reason=reason)
                if diagnostics:
                    data["diagnostics"] = diagnostics
                with self.db:
                    self._journal(None, "connection", "交易连接异常，正在重试", data, notify)
                self.connection_failed_since_ms = data["started_ms"]
            if notify:
                self.connection_alert_level = level
        self.connected = connected
        self.connection_message = message
        previous_account = self._account_view[1]
        self._account_view = (self.last_reconciled_ms, account if connected else previous_account, connected, message)

    def _account_snapshot(self):
        account = self.exchange.account()
        if not isinstance(account.get("assets"), list) or not isinstance(account.get("positions"), list):
            raise ExchangeError("币安 U 本位账户响应无法核对")
        if self.api_connections[self.environment]["status"] != "available":
            self._set_api_status(self.environment, "available", "U 本位账户只读连接可用", checked=True)
        self.account_positions = {
            (item.get("symbol"), item.get("positionSide", "BOTH")): abs(decimal(item["notional"]))
            for item in account["positions"]
        }
        notional = sum(self.account_positions.values(), Decimal(0))
        self.last_open_order_margin = decimal(account.get("totalOpenOrderInitialMargin", 0))
        day = datetime.fromtimestamp(self.clock() / 1000, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        income = self.exchange.income(int(day.timestamp() * 1000))
        relevant = [item for item in income if item["incomeType"] in {"REALIZED_PNL", "COMMISSION", "FUNDING_FEE"}]
        daily = sum((decimal(item["income"]) for item in relevant if item["asset"] == "USDT"), Decimal(0))
        unknown_fee = any(item["asset"] != "USDT" and decimal(item["income"]) for item in relevant)
        asset = usdt_asset(account)
        contract_account = {
            "available": float(decimal(asset["availableBalance"])),
            "equity": float(decimal(asset["marginBalance"])),
            "notional": float(notional), "daily_pnl": float(daily), "daily_pnl_complete": not unknown_fee,
        }
        if all(account.get(key) is not None for key in CROSS_ACCOUNT_FIELDS):
            available, wallet, upnl, maintenance = (decimal(account[key]) for key in CROSS_ACCOUNT_FIELDS)
            if maintenance < 0:
                raise ValueError("币安全仓维持保证金无效")
            contract_account["cross"] = {"available": float(available), "equity": float(wallet + upnl),
                                         "maintenance": float(maintenance)}
        return contract_account

    def _tick_task(self, task, account):
        symbol = task["symbol"]
        owned_side = self._owned_position_side(task)
        hedge = owned_side in HEDGE_SIDES if owned_side else self._read_hedge_mode()
        finishing = task["control"] in FINISHING_TASKS
        if hedge and owned_side is None:
            position, orders, algos = {"positionAmt": "0"}, [], []
        else:
            position = self.exchange.position(symbol, **self._position_side_args(owned_side))
            orders = self.exchange.open_orders(symbol)
            algos = self.exchange.open_algos(symbol)
            if hedge:
                orders = self._orders_for_position_side(orders, owned_side)
                algos = self._orders_for_position_side(algos, owned_side)
        amount = decimal(position["positionAmt"])
        if task["control"] == "takeover":
            self._position_view(task, position, algos)
            self._load_signals(task, self._filters(symbol), allow_entries=False)
            return
        if task.get("order") and not task.get("trade"):
            self._reconcile_entry(task, amount, orders)
            if task.get("trade"):
                return
        if task.get("trade"):
            if self._manage_position(task, position, orders, algos):
                if not finishing:
                    self._load_signals(task, self._filters(symbol), allow_entries=False)
                return
        self._position_view(task, position, algos)
        if finishing:
            unassigned = hedge and owned_side is None and self._unassigned_hedge_activity(task)
            if not (task.get("order") or amount or orders or algos or unassigned):
                self._complete_stop(task)
            elif not task.get("order"):
                self._state(task, task["control"], "发现币安有未归属的仓位或委托，请核对后再结束")
            return
        if task["control"] == "paused" or self.settings.get("paused"):
            self._state(task, "paused", "已暂停新开仓")
            self._load_signals(task, self._filters(symbol), allow_entries=False)
            return
        if task["control"] == "blocked":
            return
        if task.pop("recheck_takeover", False):
            self._save(task)
        if amount or orders or algos:
            if task.get("order") and all(row.get("clientOrderId") == task["order"]["id"] for row in orders) and not algos:
                self._state(task, "recovering", "等待开仓委托终态")
            else:
                self._block(task, "币安存在未归属的仓位或委托")
            return
        if task.get("order"):
            return
        if self.draining.is_set():
            return
        if account is None:
            self._state(task, "recovering", "账户对账未完成")
            return
        if not hedge and self._same_symbol_tasks(task):
            self._block(task, "单向持仓下，同一合约只能运行一个实盘任务")
            return
        filters = self._filters(symbol)
        if not task.get("validated"):
            if self._symbol_config(task) is None:
                return
            task["validated"] = True
            self._save(task)
        if not self._load_signals(task, filters):
            return
        signal = task.get("signal")
        if signal:
            try:
                self._consider_entry(task, signal, filters, hedge=hedge)
            except EntryRejected as exc:
                self._discard_signal(task, str(exc), rejected=True)
        else:
            self._state(task, "running", "等待确认收盘信号")

    def _unassigned_hedge_activity(self, task):
        symbol = task["symbol"]
        assigned = {self._owned_position_side(other) for other in self._same_symbol_tasks(task)}
        assigned.discard(None)
        positions = self.exchange.positions(symbol)
        return (any(side not in assigned and decimal(row["positionAmt"]) for side, row in positions.items())
                or any(row.get("positionSide") not in assigned
                       for row in self.exchange.open_orders(symbol) + self.exchange.open_algos(symbol)))

    def _complete_stop(self, task):
        task.update(control="stopped", signal=None, validated=False)
        self._state(task, "stopped", "币安仓位及相关委托已核对，任务已停止")

    def _filters(self, symbol):
        if symbol not in self.contracts:
            data = self.exchange.filters(symbol)
            if data["status"] != "TRADING" or data["marginAsset"] != "USDT" or data["contractType"] != "PERPETUAL":
                raise ValueError("该合约不属于可交易的 USDT 永续")
            self.contracts[symbol] = {item["filterType"]: item for item in data["filters"]}
        return self.contracts[symbol]

    def _load_signals(self, task, filters, *, allow_entries=True):
        current = self.clock()
        tick_size = filters["PRICE_FILTER"]["tickSize"]
        checkpoint = task.get("checkpoint")
        engine = self.series.get(task["id"])
        if engine is None:
            engine = LiveSignals(task["source_config"], tick_size, state=checkpoint)
            self.series[task["id"]] = engine
        last = engine.last_close_ms
        latest_expected = current // HOUR_MS * HOUR_MS
        if last == latest_expected:
            return True
        if last and latest_expected - last > 1499 * HOUR_MS:
            # A waiting signal has long since expired. Rebuild the indicators from history.
            engine = LiveSignals(task["source_config"], tick_size)
            self.series[task["id"]] = engine
            last = None
        if not last:
            candles = self.exchange.klines(task["symbol"], "1h", limit=1200)
            engine.bootstrap([numeric_candle(bar) for bar in candles], current)
            task["checkpoint"] = engine.snapshot()
            self._save(task)
            return engine.last_close_ms == latest_expected
        candles = self.exchange.klines(task["symbol"], "1h", limit=min(1500, (latest_expected-last)//HOUR_MS + 1),
                                     start_ms=last)
        for candle in candles:
            if candle["close_time_ms"] + 1 <= engine.last_close_ms:
                continue
            entries = (allow_entries and task.get("signal") is None
                       and candle["close_time_ms"] + 1 >= task["entry_after_ms"])
            intent = engine.on_bar(numeric_candle(candle), current, allow_entries=entries)
            if intent and intent.close_ms >= task["entry_after_ms"]:
                expiry = intent.close_ms + task["config"]["signal_ttl_seconds"] * 1000
                if expiry > current:
                    task["signal"] = {**asdict(intent), "expiry_ms": expiry, "status": "waiting",
                                      "config": copy.deepcopy(task["config"]), "attempt": 0}
            task["checkpoint"] = engine.snapshot()
            self._save(task)
        if engine.last_close_ms < latest_expected:
            if allow_entries:
                self._state(task, "recovering", "等待币安确认最新 K 线")
            return False
        return True

    def _discard_signal(self, task, why, rejected=False):
        signal = task.get("signal")
        if signal:
            task["signal"] = None
            self._save(task, ("rejected" if rejected else "signal_closed", why,
                              {"signal_time_ms": signal["close_ms"], "side": signal["side"]}, rejected))

    def _round_reached_exit(self, signal, mark, history):
        low = min(decimal(signal["stop"]), decimal(signal["target"]))
        high = max(decimal(signal["stop"]), decimal(signal["target"]))
        return not low < mark < high or any(decimal(row[3]) <= low or decimal(row[2]) >= high for row in history)

    def _consider_entry(self, task, signal, filters, *, hedge):
        now = self.clock()
        if now >= signal["expiry_ms"]:
            self._discard_signal(task, "开仓信号已过期")
            return
        symbol = task["symbol"]
        history = self.exchange.mark_history(symbol, signal["close_ms"], now)
        mark_data = self.exchange.mark(symbol)
        if abs(self.clock() - int(mark_data["time"])) > 10_000:
            raise ValueError("币安标记价延迟")
        mark = decimal(mark_data["markPrice"])
        if self._round_reached_exit(signal, mark, history):
            self._discard_signal(task, "本轮已触及原止盈或止损，信号结束")
            return
        if self._startup_reconciliation or self.draining.is_set():
            return
        limits = self.settings["limits"]
        account = self._account_snapshot()
        if not account["daily_pnl_complete"] or account["daily_pnl"] <= -limits["daily_loss"]:
            self._discard_signal(task, "触及账户日亏损上限或损益待核对", rejected=True)
            return
        position_side = signal["side"].upper() if hedge else "BOTH"
        other_notional, symbol_occupied = self._check_hedge_entry(task, signal, position_side) if hedge else (Decimal(0), False)
        book = self.exchange.book(symbol)
        stamp = book.get("T", book.get("E"))
        if stamp is None or abs(self.clock() - int(stamp)) > 5_000:
            raise ValueError("盘口数据延迟")
        sizing = self._size_order(task, signal, filters, book, account, limits)
        if sizing is None:
            self._state(task, "waiting", "等待原开仓价或更优的盘口")
            return
        quantity, price, budget = sizing
        config = self._symbol_config(task)
        if config is None:
            return
        leverage = signal["config"]["leverage"]
        if int(config["leverage"]) != leverage:
            if symbol_occupied:
                raise EntryRejected("合约已有仓位或委托，暂不能调整共用杠杆")
            self.exchange.change_leverage(symbol, leverage)
            config = self.exchange.symbol_config(symbol)
            if int(config["leverage"]) != leverage:
                self._block(task, "币安杠杆回读与配置不一致")
                return
            # Price may have moved while changing leverage. Refresh on the next cycle.
            return
        worst_price = max(decimal(book["bids"][0][0]), price) if signal["side"] == "short" else price
        self._check_liquidation(task, signal, worst_price, quantity, config, other_notional, account)
        if self.clock() >= signal["expiry_ms"] or self.clock() - int(stamp) > 5_000:
            return
        self._submit_entry(task, signal, quantity, price, budget, position_side)

    def _check_hedge_entry(self, task, signal, position_side):
        symbol = task["symbol"]
        others = self._same_symbol_tasks(task)
        if any(self._owned_position_side(other) in {position_side, "BOTH"} for other in others):
            raise EntryRejected("同一合约的该方向已有任务管理")
        if any(other["config"]["leverage"] != signal["config"]["leverage"] for other in others):
            raise EntryRejected("同一合约的多空仓位共用杠杆，请统一任务配置")
        if any(margin_settings(other["config"]) != margin_settings(signal["config"]) for other in others):
            raise EntryRejected("同一合约的多空任务须使用相同保证金设置")

        positions = self.exchange.positions(symbol)
        if set(positions) - HEDGE_SIDES:
            raise ValueError("币安持仓与已确认的双向模式不一致")
        orders = self.exchange.open_orders(symbol)
        algos = self.exchange.open_algos(symbol)
        local_side = positions.get(position_side, {})
        if (decimal(local_side.get("positionAmt", 0)) or self._orders_for_position_side(orders, position_side)
                or self._orders_for_position_side(algos, position_side)):
            raise EntryRejected("币安该方向存在未归属的仓位或委托")

        other_side = "SHORT" if position_side == "LONG" else "LONG"
        other_position = positions.get(other_side, {})
        amount = abs(decimal(other_position.get("positionAmt", 0)))
        other_notional = amount * decimal(other_position["markPrice"]) if amount else Decimal(0)
        other_owners = [other for other in others if self._owned_position_side(other) == other_side]
        other_close_side = "SELL" if other_side == "LONG" else "BUY"
        known_entries = {owner["order"]["id"] for owner in other_owners if owner.get("order")}
        if any(row["positionSide"] == other_side and row.get("side") != other_close_side
               and row.get("clientOrderId") not in known_entries for row in orders):
            raise EntryRejected("反向持仓有未归属的开仓委托，无法核对合约总敞口")
        if any(row["positionSide"] == other_side and row.get("side") != other_close_side for row in algos):
            raise EntryRejected("反向持仓有未归属的开仓条件单，无法核对合约总敞口")
        for owner in other_owners:
            if owner.get("order"):
                other_notional += decimal(owner["order"]["budget"])
            elif owner.get("trade"):
                trade = owner["trade"]
                other_notional = max(other_notional, decimal(trade["entry_fill"]) * decimal(trade["exact_quantity"]))
        return other_notional, bool(amount or orders or algos or other_owners)

    def _symbol_config(self, task):
        config = self.exchange.symbol_config(task["symbol"])
        expected, auto_add_margin = margin_settings(task["config"])
        required = []
        if config.get("marginType") != expected:
            required.append(f'{task["symbol"]} 须在币安切换为{MARGIN_MODES[expected]}')
        if expected == config.get("marginType") == "ISOLATED":
            expected_auto_add = "true" if auto_add_margin else "false"
            if str(config.get("isAutoAddMargin")).lower() != expected_auto_add:
                action = "开启" if auto_add_margin else "关闭"
                required.append(f"须在币安{action}自动追加保证金")
        if required:
            self._block(task, "，".join(required))
            return None
        return config

    def _size_order(self, task, signal, filters, book, account, limits):
        long = signal["side"] == "long"
        rows = book["asks" if long else "bids"]
        if not rows:
            raise ValueError("币安盘口没有报价")
        best = decimal(rows[0][0])
        reference = decimal(signal["reference"])
        if (long and best > reference) or (not long and best < reference):
            return None
        config = signal["config"]
        price_filter, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
        step = decimal(price_filter["tickSize"])
        slippage = decimal(config["slippage_bps"]) / 10000
        limit = min(reference, best * (1 + slippage)) if long else max(reference, best * (1 - slippage))
        limit = rounded(limit, step, ROUND_FLOOR if long else ROUND_CEILING)
        stop, target = decimal(signal["stop"]), decimal(signal["target"])
        if not min(stop, target) < limit < max(stop, target) or not min(stop, target) < best < max(stop, target):
            raise EntryRejected("盘口开仓价不在原止盈和止损之间")
        reserve = sum((decimal(other["order"]["budget"]) for other in self.tasks.values() if other.get("order")), Decimal(0))
        reserve_margin = sum((decimal(other["order"]["margin"]) for other in self.tasks.values()
                              if other.get("order")), Decimal(0))
        for other in self.tasks.values():
            trade = other.get("trade")
            if not trade or other.get("order"):
                continue
            key = (other["symbol"], trade.get("position_side", "BOTH"))
            if not self.account_positions.get(key):
                # A confirmed fill can precede its appearance in the account snapshot.
                filled = decimal(trade["entry_fill"]) * decimal(trade["exact_quantity"])
                reserve += filled
                reserve_margin += filled / decimal(trade["leverage"])
        budget = decimal(config["margin"]) * config["leverage"]
        if budget + reserve + decimal(account["notional"]) > decimal(limits["max_notional"]):
            raise EntryRejected("超过账户总敞口上限")
        balance = account
        if config.get("margin_mode", DEFAULT_MARGIN_MODE) == "CROSSED":
            balance = account.get("cross")
            if balance is None:
                raise ValueError("币安账户缺少全仓保证金数据，暂不能开仓")
        if budget / config["leverage"] + reserve_margin + budget * Decimal("0.001") > decimal(balance["available"]):
            raise EntryRejected("账户可用保证金不足")
        quantity = rounded(budget / max(limit, best), decimal(lot["stepSize"]))
        if not decimal(lot["minQty"]) <= quantity <= decimal(lot["maxQty"]):
            raise EntryRejected("数量超出合约下单范围")
        if quantity * min(limit, best) < decimal(filters["MIN_NOTIONAL"]["notional"]):
            raise EntryRejected("未达到合约最小名义金额")
        depth = sum((decimal(size) for raw_price, size in rows
                     if ((decimal(raw_price) <= limit) if long else (decimal(raw_price) >= limit))
                     and min(stop, target) < decimal(raw_price) < max(stop, target)), Decimal(0))
        if depth < quantity:
            return None
        maximum_loss = quantity * (abs(limit - stop) + (max(limit, best) + stop) * Decimal("0.001")
                                   + stop * slippage)
        if maximum_loss > decimal(config["max_loss"]):
            raise EntryRejected("超过单笔计划亏损上限")
        return quantity, limit, budget

    def _check_liquidation(self, task, signal, price, quantity, config, other_notional, account):
        notional = price * quantity + other_notional
        if notional > decimal(config["maxNotionalValue"]):
            raise EntryRejected("超过币安当前杠杆的名义金额")
        cross = config["marginType"] == "CROSSED"
        stop = decimal(signal["stop"])
        buffer = price * Decimal("0.005")
        stress_price = max(Decimal(0), stop - buffer) if signal["side"] == "long" else stop + buffer
        if cross:
            notional = max(notional, stress_price * quantity + other_notional)
        raw = self.exchange.brackets(task["symbol"])
        bracket = next((item for item in raw["brackets"] if decimal(item["notionalCap"]) >= notional), None)
        if bracket is None:
            raise ValueError("无法核对维持保证金档位")
        mmr = decimal(bracket["maintMarginRatio"])
        if cross:
            cross_balance = account["cross"]
            new_loss = quantity * (abs(price - stress_price) + (price + stress_price) * Decimal("0.001"))
            remaining_equity = decimal(cross_balance["equity"]) - new_loss
            maintenance = decimal(cross_balance["maintenance"]) + mmr * stress_price * quantity
            if remaining_equity <= maintenance:
                raise EntryRejected("按止损压力估算，全仓账户保证金缓冲不足")
            return
        margin_ratio = Decimal(1) / signal["config"]["leverage"] - Decimal("0.002")
        if signal["side"] == "long":
            liquidation = price * (1 - margin_ratio) / (1 - mmr)
            safe = stop - liquidation >= buffer
        else:
            liquidation = price * (1 + margin_ratio) / (1 + mmr)
            safe = liquidation - stop >= buffer
        if not safe:
            raise EntryRejected("原止损与估算强平价间的缓冲不足")

    def _submit_entry(self, task, signal, quantity, price, budget, position_side):
        if self.draining.is_set():
            return
        side = "BUY" if signal["side"] == "long" else "SELL"
        signal["attempt"] += 1
        client_id = "qe" + uuid.uuid4().hex
        task["order"] = {"id": client_id, "budget": str(budget), "position_side": position_side,
                         "margin": str(budget / signal["config"]["leverage"]), "sent_ms": self.clock()}
        self._save(task)
        try:
            if self.draining.is_set():
                raise ExchangeRequestCancelled()
            order = self.exchange.ioc(task["symbol"], side, quantity, price, client_id,
                                      **self._position_side_args(position_side))
        except ExchangeRequestCancelled:
            task["order"] = None
            signal["attempt"] -= 1
            self._save(task)
            return
        except ExchangeError as exc:
            if exc.uncertain:
                self._state(task, "recovering", "提交结果待核对，暂停开仓", "order_uncertain", notify=True)
            else:
                task["order"] = None
                self._discard_signal(task, str(exc), rejected=True)
            return
        self._record_order(task, order)
        if task.get("order") and not task.get("trade"):
            # The immediate result can omit fill fields while the order query includes them.
            confirmed = self.exchange.query_order(task["symbol"], client_id)
            if confirmed is not None:
                self._record_order(task, confirmed)

    def _reconcile_entry(self, task, amount, orders):
        order = self.exchange.query_order(task["symbol"], task["order"]["id"])
        if order is None:
            if amount or orders:
                self._block(task, "开仓请求结果不明，发现未确认的持仓或委托")
            else:
                if self.clock() - task["order"]["sent_ms"] >= PROTECTION_TIMEOUT_MS:
                    self._block(task, "开仓请求结果仍未确认，请在币安核对委托")
                else:
                    self._state(task, "recovering", "开仓请求结果待核对")
            return
        self._record_order(task, order)

    def _record_order(self, task, order):
        position_side = self._owned_position_side(task)
        if position_side in HEDGE_SIDES:
            actual_side = order.get("positionSide")
            if actual_side is None:
                self._state(task, "recovering", "等待币安确认开仓持仓方向")
                return
            if actual_side != position_side:
                raise ValueError("币安开仓成交的持仓方向与任务不一致")
        if order.get("executedQty") in (None, ""):
            self._state(task, "recovering", "等待币安确认开仓成交数量")
            return
        quantity = decimal(order["executedQty"])
        if quantity:
            signal = task["signal"]
            entry = decimal(order.get("avgPrice") or 0)
            if entry <= 0:
                entry = decimal(order.get("cumQuote") or 0) / quantity
            if entry <= 0 or not order.get("orderId"):
                self._state(task, "recovering", "等待币安确认开仓成交明细")
                return
            identifier = task["order"]["id"]
            if not task.get("trade"):
                trade = {
                    "id": identifier, "status": "open", "side": signal["side"], "signal_time_ms": signal["close_ms"],
                    "position_side": position_side,
                    "entry_time_ms": int(order.get("updateTime") or self.clock()), "entry_reference": signal["reference"],
                    "margin": signal["config"]["margin"], "margin_mode": margin_settings(signal["config"])[0],
                    "initial_stop": signal["stop"], "stop": signal["stop"], "target": signal["target"],
                    "protection_deadline": self.clock() + PROTECTION_TIMEOUT_MS,
                    "stop_id": "qs" + identifier[2:], "target_id": "qt" + identifier[2:], "leverage": signal["config"]["leverage"],
                    "entry_order_id": order["orderId"],
                }
                task["trade"] = trade
            task["trade"].update(quantity=float(quantity), exact_quantity=str(quantity), entry_fill=float(entry))
            trade = task["trade"]
            if order["status"] in TERMINAL:
                task["order"] = None
                task["signal"] = None
            initial_fill = not trade.get("entry_notified")
            trade["entry_notified"] = True
            entry_data = opening_notice_details(trade) if initial_fill else None
            self._state(task, "protecting", "开仓已成交，确认止盈止损", "entry_filled" if initial_fill else None,
                        entry_data, initial_fill)
            position = self.exchange.position(task["symbol"], **self._position_side_args(position_side))
            amount = decimal(position["positionAmt"])
            if amount and (amount > 0) == (trade["side"] == "long") and abs(amount) <= quantity:
                self._ensure_protection(task, task["trade"], [])
        elif order["status"] in TERMINAL:
            task["order"] = None
            # Allow the still-valid signal to wait for the next suitable quote.
            if task["signal"]:
                self._state(task, "waiting", "开仓限价单未成交，等待下一次报价")
            else:
                self._save(task)

    def _block(self, task, reason, kind="blocked"):
        status = task["control"] if task["control"] in FINISHING_TASKS else "blocked"
        notify = (task["status"], task["message"]) != (status, reason)
        task["control"] = status
        self._state(task, status, reason, kind if notify else None, notify=notify)

    @staticmethod
    def _algo_ids(algos):
        return {row["clientAlgoId"] for row in algos if row.get("algoStatus", "NEW") in {"NEW", "ACCEPTED"}}

    @staticmethod
    def _matching_protection(row, trade, kind, price):
        expected_side = "SELL" if trade["side"] == "long" else "BUY"
        position_side = trade.get("position_side", "BOTH")
        return (row.get("positionSide", "BOTH") == position_side
                and row.get("side") == expected_side and row.get("orderType", row.get("type")) == kind
                and row.get("workingType") == "MARK_PRICE" and str(row.get("closePosition")).lower() == "true"
                and decimal(row.get("triggerPrice", 0)) == decimal(price))

    def _ensure_protection(self, task, trade, algos):
        if task["control"] == "takeover":
            return
        # Historical confirmation IDs also prevent duplicate submissions. Keep
        # current alert eligibility separate when either order stops matching.
        trade["protection_pair_active"] = False
        symbol = task["symbol"]
        close_side = "SELL" if trade["side"] == "long" else "BUY"
        active = {row["clientAlgoId"]: row for row in algos}
        already_confirmed = trade.get("stop_id_confirmed") and trade.get("target_id_confirmed")
        for id_field, price_field, kind in (("stop_id", "stop", "STOP_MARKET"),
                                            ("target_id", "target", "TAKE_PROFIT_MARKET")):
            client_id = trade[id_field]
            try:
                existing = active.get(client_id) or self.exchange.query_algo(symbol, client_id)
                submission = id_field + "_submitted"
                if existing is None and not trade.get(id_field + "_confirmed") and not trade.get(submission):
                    trade[submission] = True
                    self._save(task)
                    try:
                        existing = self.exchange.protect(
                            symbol, close_side, None, decimal(trade[price_field]), kind, client_id,
                            **self._position_side_args(trade.get("position_side")),
                        )
                    except ExchangeError as exc:
                        if not exc.uncertain:
                            trade.pop(submission)
                            self._save(task)
                        raise
                if not existing or existing.get("algoStatus") not in {"NEW", "ACCEPTED"}:
                    if trade.get(id_field + "_confirmed"):
                        # A trigger and a manual cancellation both require a fresh position read.
                        return
                    raise ValueError("币安尚未确认保护单")
                if not self._matching_protection(existing, trade, kind, trade[price_field]):
                    self._block(task, "币安保护单与原计划不一致，请核对持仓", "protection_missing")
                    return
                trade[id_field + "_confirmed"] = True
                if id_field == "stop_id":
                    self._save(task)
            except ExchangeRequestCancelled:
                raise
            except (ExchangeError, ValueError):
                if not trade.get("protection_alert"):
                    trade["protection_alert"] = True
                    self._state(task, "protecting", "保护单等待币安确认", "protection_failed", notify=True)
                if self.clock() >= trade["protection_deadline"] and not trade.get("stop_id_confirmed"):
                    self._emergency_exit(task)
                return
        # Persist the initial confirmation of both orders with its notification.
        trade["protection_pair_active"] = True
        message = "止盈止损保护单已确认"
        details = opening_notice_details(trade) if not already_confirmed else None
        if task["control"] not in FINISHING_TASKS:
            self._state(task, task["control"], message, None if already_confirmed else "protection_confirmed",
                        details, not already_confirmed)
        elif not already_confirmed:
            self._save(task, ("protection_confirmed", message, details, True))

    def _manage_position(self, task, position, orders, algos):
        trade = task["trade"]
        amount = decimal(position["positionAmt"])
        symbol = task["symbol"]
        self._position_view(task, position, algos)
        if task.get("order"):
            order = self.exchange.query_order(symbol, task["order"]["id"])
            if order is None or order["status"] not in TERMINAL:
                if amount:
                    self._ensure_protection(task, trade, algos)
                    if self.clock() >= trade["protection_deadline"] and not trade.get("stop_id_confirmed"):
                        self._block(task, "开仓委托未确认终态，持仓缺少止损，请核对币安", "protection_missing")
                return True
            self._record_order(task, order)
            return True
        if trade.get("emergency_id"):
            emergency = self.exchange.query_order(symbol, trade["emergency_id"])
            if (amount or task["control"] in FINISHING_TASKS) and (
                emergency is None or emergency["status"] not in TERMINAL
            ):
                return True
            if amount and not trade.get("emergency_residual"):
                trade["emergency_residual"] = True
                self._save(task, ("residual", "应急减仓后仍有持仓，请到币安子账户处理",
                                  {"quantity": float(abs(amount))}, True))
        attempt = trade.get("manual_close")
        if attempt and not attempt.get("final"):
            self._reconcile_manual_close(task, attempt)
            return True
        if not amount:
            # Clear each leftover condition before allowing the next entry.
            for algo in algos:
                if algo["clientAlgoId"] in {trade["stop_id"], trade["target_id"]}:
                    self.exchange.cancel_algo(symbol, algo["clientAlgoId"])
            if orders or algos:
                return True
            self._record_close(task)
            return True
        expected = decimal(trade["exact_quantity"])
        if (amount > 0) != (trade["side"] == "long") or abs(amount) > expected:
            self._block(task, "实际仓位超出归属范围，等待人工核对")
            return True
        if task["control"] == "closing" and not attempt:
            if orders:
                self._state(task, "closing", "等待币安现有平仓或委托确认")
            else:
                self._submit_manual_close(task, amount)
            return True
        if abs(amount) < expected and trade.get("last_residual") != str(abs(amount)):
            trade["last_residual"] = str(abs(amount))
            self._save(task, ("residual", "平仓后仍有剩余仓位，请核对保护单",
                              {"quantity": float(abs(amount))}, True))
        open_ids = self._algo_ids(algos)
        for field in ("stop_id", "target_id"):
            if trade.get(field + "_confirmed") and trade[field] not in open_ids:
                existing = self.exchange.query_algo(symbol, trade[field])
                if not existing or existing.get("algoStatus") in {"CANCELED", "CANCELLED", "REJECTED", "EXPIRED"}:
                    self._block(task, "币安保护单已撤销或失效，请核对持仓", "protection_missing")
                    return True
                if existing.get("algoStatus") in {"TRIGGERING", "TRIGGERED", "FINISHED"}:
                    if field == "stop_id" or abs(amount) < expected:
                        self._state(task, "protecting", "保护单已触发，等待退出成交对账")
                    if field == "target_id" and "stop_id_confirmed" not in trade:
                        self._ensure_protection(task, trade, algos)
                    if field == "stop_id" and self.clock() > int(existing.get("updateTime", self.clock())) + PROTECTION_TIMEOUT_MS:
                        self._emergency_exit(task)
                    return True
        self._ensure_protection(task, trade, algos)
        if task.get("recheck_takeover") and trade["stop_id"] in open_ids and trade["target_id"] in open_ids:
            task.pop("recheck_takeover", None)
            self._state(task, "running", "人工接管结束，保护单已核对")
        return True

    def _submit_manual_close(self, task, amount):
        trade = task["trade"]
        identifier = "qm" + uuid.uuid4().hex
        attempt = {"id": identifier, "sent_ms": self.clock()}
        trade["manual_close"] = attempt
        self._state(task, "closing", "等待币安确认市价平仓委托", "close_submitted",
                    {"quantity": float(abs(amount)), "client_id": identifier})
        try:
            self.exchange.reduce_market(
                task["symbol"], "SELL" if amount > 0 else "BUY", abs(amount), identifier,
                **self._position_side_args(trade.get("position_side")),
            )
        except ExchangeRequestCancelled:
            del trade["manual_close"]
            self._state(task, "closing", "等待恢复后提交市价平仓")
            raise
        except ExchangeError as exc:
            if exc.uncertain:
                self._state(task, "closing", "平仓委托结果待核对", "close_uncertain", notify=True)
            else:
                attempt.update(final=True, retryable=True)
                self._state(task, "closing", "币安拒绝市价平仓，可核对后重试", "close_failed",
                            {"detail": str(exc)}, True)

    def _reconcile_manual_close(self, task, attempt):
        trade = task["trade"]
        symbol = task["symbol"]
        order = self.exchange.query_order(symbol, attempt["id"])
        if order is None or order["status"] not in TERMINAL:
            if self.clock() - attempt["sent_ms"] >= PROTECTION_TIMEOUT_MS:
                self._block(task, "平仓委托仍待确认，请核对币安委托", "close_uncertain")
            return
        position_side = trade.get("position_side", "BOTH")
        if order.get("positionSide", "BOTH") != position_side:
            self._block(task, "平仓委托方向与任务持仓不一致，请核对币安", "close_uncertain")
            return
        position = self.exchange.position(symbol, **self._position_side_args(position_side))
        remaining = decimal(position["positionAmt"])
        attempt["final"] = True
        if remaining:
            attempt["retryable"] = True
            self._state(task, "closing", "市价平仓后仍有剩余仓位，可核对后重试", "residual",
                        {"quantity": float(abs(remaining))}, True)
        else:
            self._state(task, "closing", "币安已确认空仓，正在清理保护单和记录成交")

    def _emergency_exit(self, task):
        trade = task["trade"]
        if trade.get("emergency_id") or task.get("order") or task["control"] == "takeover":
            return
        side_args = self._position_side_args(trade.get("position_side"))
        amount = decimal(self.exchange.position(task["symbol"], **side_args)["positionAmt"])
        if not amount or (amount > 0) != (trade["side"] == "long") or abs(amount) > decimal(trade["exact_quantity"]):
            return
        client_id = "qx" + uuid.uuid4().hex
        trade["emergency_id"] = client_id
        self._block(task, "止损异常，尝试应急减仓", "protection_failed")
        try:
            self.exchange.reduce_market(task["symbol"], "SELL" if amount > 0 else "BUY", abs(amount), client_id, **side_args)
        except ExchangeRequestCancelled:
            del trade["emergency_id"]
            self._save(task)
            raise
        except ExchangeError as exc:
            if not exc.uncertain:
                trade.pop("emergency_id", None)
                trade["protection_deadline"] = self.clock() + PROTECTION_TIMEOUT_MS
            self._save(task, ("residual", "应急平仓委托异常，请核对币安仓位", {"detail": str(exc)}, True))

    def _record_close(self, task):
        trade = task["trade"]
        position_side = trade.get("position_side", "BOTH")
        rows = self.exchange.trades(task["symbol"], max(0, trade["signal_time_ms"] - 1))
        positions = []
        exits = []
        for row in rows:
            if position_side in HEDGE_SIDES and row.get("positionSide") != position_side:
                continue
            if int(row["orderId"]) == int(trade["entry_order_id"]):
                positions.append(row)
            elif int(row["time"]) >= trade["entry_time_ms"] - 2000 and row["side"] != ("BUY" if trade["side"] == "long" else "SELL"):
                exits.append(row)
        quantity = sum((decimal(row["qty"]) for row in exits), Decimal(0))
        if not positions or quantity != decimal(trade["exact_quantity"]):
            self._state(task, "recovering", "空仓，等待实际成交明细对账")
            return
        pnl = sum((decimal(row["realizedPnl"]) for row in exits), Decimal(0))
        fee_rows = positions + exits
        fees = sum((decimal(row["commission"]) for row in fee_rows if row["commissionAsset"] == "USDT"), Decimal(0))
        exit_stamp = max(int(row["time"]) for row in exits)
        funding = [row for row in self.exchange.income(trade["entry_time_ms"])
                   if row.get("symbol") == task["symbol"] and row["incomeType"] == "FUNDING_FEE"
                   and int(row["time"]) <= exit_stamp]
        funding_unallocated = position_side in HEDGE_SIDES and any(row.get("positionSide") not in HEDGE_SIDES for row in funding)
        if position_side in HEDGE_SIDES:
            funding = [row for row in funding if row.get("positionSide") == position_side]
        complete = all(row["commissionAsset"] == "USDT" for row in fee_rows) and all(row["asset"] == "USDT" for row in funding)
        funding_sum = sum((decimal(row["income"]) for row in funding if row["asset"] == "USDT"), Decimal(0))
        trade.update(status="closed", exit_time_ms=exit_stamp,
                     exit_fill=float(sum((decimal(row["price"]) * decimal(row["qty"]) for row in exits), Decimal(0)) / quantity),
                     entry_fee=float(sum((decimal(row["commission"]) for row in positions if row["commissionAsset"] == "USDT"), Decimal(0))),
                     exit_fee=float(sum((decimal(row["commission"]) for row in exits if row["commissionAsset"] == "USDT"), Decimal(0))),
                     gross_pnl=float(pnl), funding=None if funding_unallocated else float(funding_sum),
                     funding_unallocated=funding_unallocated,
                     net_pnl=float(pnl - fees + funding_sum) if complete and not funding_unallocated else None)
        task["trades"].append(trade)
        task["trade"] = None
        task["order"] = None
        task["signal"] = None
        task["entry_after_ms"] = self.clock()
        close_data = {key: trade[key] for key in ("side", "quantity", "exact_quantity", "entry_fill", "exit_fill",
                                                 "net_pnl", "entry_time_ms", "exit_time_ms")}
        self._state(task, task["control"], "平仓成交已核对", "closed", close_data, notify=True)
        if task["control"] in FINISHING_TASKS:
            self._complete_stop(task)

    def _position_view(self, task, position, algos):
        amount = decimal(position["positionAmt"])
        trade = task.get("trade") or {}

        def active(identifier, kind, price):
            try:
                return any(row.get("clientAlgoId") == trade[identifier] and
                           row.get("algoStatus") in {"NEW", "ACCEPTED"} and
                           self._matching_protection(row, trade, kind, trade[price]) for row in algos)
            except (KeyError, ValueError, TypeError, DecimalException):
                # Incomplete protection evidence must not interrupt an outstanding close.
                return False

        stop_active = bool(amount and trade and active("stop_id", "STOP_MARKET", "stop"))
        if trade:
            trade["protection_pair_active"] = stop_active and active("target_id", "TAKE_PROFIT_MARKET", "target")
        task["position"] = {
            "quantity": float(abs(amount)), "side": "long" if amount > 0 else "short",
            "entry_price": float(decimal(position["entryPrice"])), "mark_price": float(decimal(position["markPrice"])),
            "stop": trade.get("stop"), "target": trade.get("target"),
            "liquidation_price": float(decimal(position["liquidationPrice"])),
            "unrealized_pnl": float(decimal(position["unRealizedProfit"])),
            "protected": stop_active,
        } if amount else None
        self._save(task)

    def _notice_equity(self, row, details, exchange):
        if "account_equity" in details or exchange is None:
            return
        # Fetch after the trading event is committed, outside the execution lock.
        try:
            asset = usdt_asset(exchange.account())
            equity = decimal(asset["marginBalance"])
        except (ExchangeError, ValueError, KeyError, DecimalException):
            return
        details["account_equity"] = str(equity)
        with self.lock, self.db:
            self.db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(details, ensure_ascii=False), row["id"]))

    def _deliver(self):
        while not self.draining.is_set():
            with self.lock:
                if self.draining.is_set():
                    return
                row = self.db.execute(
                    "SELECT * FROM events WHERE delivery='pending' AND retry_ms<=? ORDER BY id LIMIT 1", (self.clock(),)
                ).fetchone()
                task = self.tasks.get(row["task_id"]) if row else None
                task_view = {key: task[key] for key in ("name", "symbol", "interval")} if task else {}
                exchange = self.exchange
                webhook = self.wecom_webhook
            if not row:
                self.draining.wait(2)
                continue
            if not webhook:
                self.draining.wait(10)
                continue
            details = json.loads(row["data"])
            if row["type"] in TRADE_NOTICES:
                self._notice_equity(row, details, exchange)
                message = live_trade_message(self.environment, row["type"], task_view, details)
            else:
                message = live_event_message(self.environment, row["type"], row["message"], row["time_ms"],
                                             task_view, details)
            if self.draining.is_set():
                return
            try:
                send_message(webhook, message)
            except WeComError:
                with self.lock, self.db:
                    self.db.execute("UPDATE events SET attempts=attempts+1,retry_ms=? WHERE id=?",
                                    (self.clock() + min(300, 2 ** min(8, row["attempts"] + 3)) * 1000, row["id"]))
            else:
                with self.lock, self.db:
                    self.db.execute("UPDATE events SET delivery='sent' WHERE id=?", (row["id"],))
                    if row["type"] == "connection" and details.get("started_ms") is not None:
                        # Never retry an older warning after delivering its escalation or recovery.
                        self.db.execute(
                            "UPDATE events SET delivery='superseded' WHERE type='connection' "
                            "AND delivery='pending' AND id<? AND json_extract(data,'$.started_ms')=?",
                            (row["id"], details["started_ms"]),
                        )
                    if row["type"] == "protection_confirmed" and details.get("trade_id"):
                        # Do not retry an outdated pending notice after delivering the confirmed status.
                        self.db.execute(
                            "UPDATE events SET delivery='superseded' WHERE task_id=? AND type='entry_filled' "
                            "AND delivery='pending' AND id<? AND json_extract(data,'$.trade_id')=?",
                            (row["task_id"], row["id"], details["trade_id"]),
                        )
