"""Persisted U-margined execution for a dedicated Binance subaccount."""

import copy
import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, DecimalException
from pathlib import Path

from . import request_limits
from .binance_execution import (
    BinanceExecution, ExchangeError, ExchangeRequestCancelled, STOP_WORKING_TYPE, TARGET_WORKING_TYPE,
    supports_execution,
)
from .engine import INTERVAL_MS, KELTNER_STRATEGY_ID
from .live_accounting import apply_reconciliations, close_amounts, trade_fills
from .live_feed import BOOK_MS, MARK_MS, MAX_ENTRY_TOLERANCE_BPS, LiveFeed, entry_boundary
from .live_user_feed import UserFeed
from .live_marks import MARK_CURSOR_KEY, MINUTE_MS, checked_marks, mark_cursor
from .live_recovery import RecoveryReads
from .live_reads import ReadPool, ReadTimeout, overdue, wait_reads
from .live_schedule import (
    AccountReads, ClosePreparation, RefreshSchedule, INCOME_MS, MODE_MS,
    POLL_MS, RISK_TTL_MS, URGENT_MS, due, next_delay, urgent,
)
from .live_credentials import CredentialVault
from .live_configuration import ConfigurationBlocked, sync_demo_contract, sync_demo_mode
from .live_signals import LiveSignals
from .service import now_ms, numeric_candle
from .wecom import live_event_message, live_trade_message, send_message, validate_webhook, WeComError

BEIJING = timezone(timedelta(hours=8))
MAX_READS = 8
MAX_ENTRIES = 3
ENTRY_SNAPSHOT_MS = 5_000
PROTECTION_TIMEOUT_MS = 8_000
CONNECTION_WARNING_MS = 90_000
CRITICAL_CONNECTION_ALERT_MS = 120_000
HEDGE_SIDES = {"LONG", "SHORT"}
INACTIVE_TASKS = {"draft", "stopped", "archived"}
FINISHING_TASKS = {"stopping", "closing"}
TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
RISK_FIELDS = {
    "margin": (0.01, 1_000_000),
    "leverage": (1, 5),
    "slippage_bps": (0, 500),
    "entry_tolerance_bps": (0, MAX_ENTRY_TOLERANCE_BPS),
    "max_loss": (0.01, 1_000_000),
    "signal_ttl_seconds": (1, 86_400),
}
MARGIN_MODES = {"ISOLATED": "逐仓", "CROSSED": "全仓"}
DEFAULT_MARGIN_MODE = "ISOLATED"
CROSS_ACCOUNT_FIELDS = ("availableBalance", "totalCrossWalletBalance", "totalCrossUnPnl", "totalMaintMargin")
LOGGER = logging.getLogger(__name__)
ENVIRONMENTS = ("demo", "production")
TRADE_NOTICES = {"entry_filled", "protection_confirmed", "closed"}
WECOM_CHANNELS = {"trades": "开仓与平仓通知", "alerts": "其他通知与告警"}
SHUTDOWN_TIMEOUT_SECONDS = 15
SHUTDOWN_DRAIN_SECONDS = 8
STALL_SECONDS = 30


class ControlChanged(Exception):
    """Abandon a read made before a pause, takeover or shutdown."""


class MarketUnavailable(Exception):
    """Missing public market evidence affects only this symbol."""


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


def target_working_type(record):
    # Prior versions submitted both legs against mark price. Never reinterpret
    # an existing trade or a saved IOC reservation using today's entry policy.
    return record.get("target_working_type", "MARK_PRICE")


def protection_working_type(trade, kind):
    return STOP_WORKING_TYPE if kind == "STOP_MARKET" else target_working_type(trade)


def opening_notice_details(trade):
    fields = ("side", "quantity", "entry_reference", "entry_fill", "stop", "target", "leverage", "entry_time_ms")
    return {
        "trade_id": trade["id"],
        "target_working_type": target_working_type(trade),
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
    config = bounded_fields(payload, RISK_FIELDS, {"entry_tolerance_bps": 0, **(saved or {})})
    margin_mode = payload.get("margin_mode", config.get("margin_mode", DEFAULT_MARGIN_MODE))
    if not isinstance(margin_mode, str) or margin_mode not in MARGIN_MODES:
        raise ValueError("保证金模式请选择逐仓或全仓")
    auto_add_margin = payload.get("auto_add_margin", config.get("auto_add_margin", False))
    if type(auto_add_margin) is not bool:
        raise ValueError("自动追加保证金请选择开启或关闭")
    config.update(margin_mode=margin_mode, auto_add_margin=auto_add_margin if margin_mode == "ISOLATED" else False)
    return config


class LiveService:
    def __init__(self, runtime, paper_service, *, environment=None, exchange=None, clock=now_ms, vault=None,
                 production_market=None):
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
        self._tick_lock = threading.Lock()
        self._entries = threading.BoundedSemaphore(MAX_ENTRIES)
        self._managing = set()
        self._controls = {}
        self._account_epoch = 0
        self._transport_epoch = 0
        self._mode_change = False
        self._demo_starts = set()
        self._preparation = ClosePreparation()
        self._refresh = RefreshSchedule()
        # No worker in the read pool ever waits on another read or touches SQLite.
        self._reads = ReadPool(MAX_READS, thread_name_prefix=self.environment + "-read")
        self._hot_reads = ReadPool(MAX_READS, thread_name_prefix=self.environment + "-entry")
        self._order_reads = ReadPool(MAX_ENTRIES, thread_name_prefix=self.environment + "-order-read")
        self._symbols = ThreadPoolExecutor(MAX_READS, thread_name_prefix=self.environment + "-symbol")
        self._warmers = ThreadPoolExecutor(2, thread_name_prefix=self.environment + "-prepare")
        self._checks = ReadPool(2, thread_name_prefix=self.environment + "-mark-check")
        self.draining = threading.Event()
        self._wake = threading.Event()
        self._recovery = RecoveryReads(self._wake)
        self.production_market = production_market if self.environment == "production" else None
        self.feed = LiveFeed(self.environment, self.clock, self._wake, production_market=self.production_market)
        self.user_feed = UserFeed(self.environment, self.clock, self._wake)
        # An injected exchange (offline replay, tests) must never open real streams.
        self._subscribe = exchange is None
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
        self._budget = request_limits.DEMO if self.environment == "demo" else request_limits.PRODUCTION
        self._limit_generation = 0
        self._retry_at = 0
        self._failures = 0
        self.hedge_mode = None
        self.position_mode_checked_ms = None
        self.account_positions = {}
        self.heartbeat_ms = None
        self._last_progress = None
        self._supervisor = None
        self._stalled = threading.Event()
        self.series = {}
        self.wecom_webhook_path = runtime / f"wecom-webhook-{self.environment}"
        self.wecom_webhook = self._load_webhook(self.wecom_webhook_path)
        # Keep the legacy destination for each group until explicitly replaced.
        self._wecom_routes = {}
        if self.environment == "production":
            for channel in WECOM_CHANNELS:
                webhook = self._load_webhook(self._webhook_path(channel))
                if webhook:
                    self._wecom_routes[channel] = webhook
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
            CREATE TABLE IF NOT EXISTS job_charts (
                task_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
                last_close_ms INTEGER NOT NULL, bars TEXT NOT NULL
            );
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
            CREATE INDEX IF NOT EXISTS events_pending ON events (id) WHERE delivery='pending';
        """)
        self.tasks = {}
        self._saved_charts = {}
        for row in self.db.execute("SELECT * FROM jobs"):
            task = json.loads(row["body"])
            if self._load_chart(self.db, task):
                self._saved_charts[row["id"]] = task["checkpoint"]["bars"]
            self.tasks[row["id"]] = task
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
        client = BinanceExecution(*credentials, environment, stop_event=self.closed, entry_stop_event=self.draining)
        if environment == "production":
            client.production_market = self.production_market
        # Only reuse a binding from this environment's own execution database.
        if (self.environment == environment == "demo"
                and self.settings.get("credential_id") == self._marker(credentials[0])):
            client.enable_demo_failover()
        return client

    def start(self):
        with self.lock:
            self.started = True
            self._start_workers()

    def _start_workers(self):
        if self.started and self.enabled and self.worker is None and not self.draining.is_set():
            self._share_sources(t for t in self.tasks.values() if t["control"] not in INACTIVE_TASKS)
            self._last_progress = time.monotonic()
            self.worker = threading.Thread(target=self._run, name=self.environment + "-execution", daemon=True)
            self.worker.start()
            self._supervisor = threading.Thread(target=self._supervise, name=self.environment + "-supervisor",
                                                daemon=True)
            self._supervisor.start()
            self.notifier = threading.Thread(target=self._deliver, name="execution-wecom", daemon=True)
            self.notifier.start()

    def _share_sources(self, jobs):
        if self.production_market is None:
            return
        try:
            sources = {}
            for task in jobs:
                key = task["symbol"], task["interval"]
                if task["control"] in FINISHING_TASKS or task["control"] == "blocked":
                    sources.setdefault(key, None)
                    continue
                # An interrupted SQLite transaction may leave an unsaved
                # checkpoint on the task. Only publish committed rows.
                bars = self._saved_charts.get(task["id"]) or []
                previous = sources.get(key)
                if not previous or (bars and bars[-1]["open_time_ms"] > previous[-1]["open_time_ms"]):
                    sources[key] = bars
            self.production_market.follow(sources)
        except Exception:
            LOGGER.exception("Cannot update public candle subscriptions for paper consumers")

    def _execution_health(self):
        last = self._last_progress
        age = max(0, time.monotonic() - last) if last is not None else 0
        return {"stalled": self._stalled.is_set() or age >= STALL_SECONDS, "age_seconds": int(age)}

    def _log_stall(self):
        # Only capture function names and line numbers from our own execution threads.
        # Never include request contents, arguments, source lines or local variables.
        stacks = {}
        frames = sys._current_frames()
        for worker in threading.enumerate():
            if worker is self._supervisor or not worker.name.startswith(self.environment + "-"):
                continue
            frame = frames.get(worker.ident)
            chain = []
            while frame:
                code = frame.f_code
                if os.path.basename(code.co_filename).startswith(("live", "binance_execution", "market")):
                    chain.append(f"{code.co_name}:{frame.f_lineno}")
                frame = frame.f_back
            if chain:
                stacks[worker.name] = chain
        LOGGER.error("%s live execution stalled, active calls %s", self.environment, stacks)

    def _supervise(self):
        # Independent from the trading lock. Never advance the execution heartbeat here.
        while not self.draining.wait(1):
            try:
                if self._execution_health()["stalled"] and not self._stalled.is_set():
                    self._stalled.set()
                    self._log_stall()
                client = self.exchange
                if self._subscribe and client is not None and not self._budget.snapshot()["cooldown_until_ms"]:
                    self.feed.validate_windows(self._checks, client)
            except Exception:
                LOGGER.exception("%s live supervision failed", self.environment)

    def heartbeat(self):
        return {"heartbeat_ms": self.heartbeat_ms, "configured": self.enabled, "environment": self.environment}

    def begin_shutdown(self):
        self.draining.set()
        self._recovery.close()
        self._wake.set()
        self.user_feed.stop()
        self.feed.stop()

    def close(self, *, deadline=None):
        self.begin_shutdown()
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS if deadline is None else deadline
        drain_until = deadline - (SHUTDOWN_TIMEOUT_SECONDS - SHUTDOWN_DRAIN_SECONDS)
        workers = tuple(worker for worker in (self.worker, self._supervisor, self.notifier) if worker)
        for worker in workers:
            worker.join(max(0, drain_until - time.monotonic()))
        self.closed.set()
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
        self.feed.join(deadline)
        self.user_feed.join(deadline)
        if any(worker.is_alive() for worker in workers):
            return False
        if not self._tick_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return False
        self._tick_lock.release()
        if self._subscribe and self.exchange is not None:
            self.exchange.close_transport(deadline)
        for pool in (self._symbols, self._warmers, self._checks, self._order_reads, self._hot_reads, self._reads):
            pool.shutdown(wait=False, cancel_futures=True)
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
        for task_id in self.tasks:
            self._recovery.discard(task_id)
        self.user_feed.sync(None)
        self._demo_starts.clear()
        if self._subscribe and self.exchange is not None and self.exchange is not client:
            self.exchange.close_transport(time.monotonic())
        self.exchange = client
        self._preparation = ClosePreparation()
        self._refresh = RefreshSchedule()
        self.position_mode_checked_ms = None
        self._account_epoch += 1
        self.enabled = self.execution_allowed
        self.connected = self.last_reconciled_ms = None
        self.connection_message = ""
        self._account_view = (None, None, None, "")
        self._wake.set()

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
                client.close_transport(time.monotonic())
                if save:
                    # A failing replacement leaves the saved connection status intact.
                    return self._api_status(environment, "unavailable", str(exc), checked=True)
                return self._set_api_status(environment, "unavailable", str(exc), checked=True)
            with self.lock:
                if self.draining.is_set():
                    client.close_transport(time.monotonic())
                    raise ValueError("交易服务正在关闭")
                if save:
                    self._check_key_replacement(environment, credentials[0])
                    self.vault.store(environment, *credentials)
                    if environment == self.environment:
                        # Existing tasks can only be resumed by starting the configured service.
                        if self.exchange is not None or all(task["control"] == "draft" for task in self.tasks.values()):
                            if environment == "demo":
                                # A new key must pass its first signed probe on the primary.
                                client.enable_demo_failover()
                            self._attach_exchange(credentials[0], client)
                            self._start_workers()
                if client is not self.exchange:
                    client.close_transport(time.monotonic())
                if (environment == self.environment and self.exchange is not None
                        and self.settings.get("entry_auth_blocked")
                        and self.settings.get("credential_id") == self._marker(credentials[0])):
                    self.exchange.reset_entry_auth()
                    self._setting("entry_auth_blocked", False)
                    self._wake.set()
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

    @staticmethod
    def _load_webhook(path):
        try:
            return path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None

    def _webhook_path(self, channel):
        if channel is None:
            return self.wecom_webhook_path
        if (self.environment != "production" or not isinstance(channel, str)
                or channel not in WECOM_CHANNELS):
            raise ValueError("请选择正式子账户的企微通知类型")
        return self.wecom_webhook_path.with_name(f"{self.wecom_webhook_path.name}-{channel}")

    def _wecom_settings(self):
        routes = self._wecom_routes
        result = {"wecom_configured": bool(self.wecom_webhook or routes)}
        if self.environment == "production":
            result["wecom_channels"] = {
                channel: "configured" if channel in routes else "legacy" if self.wecom_webhook else "unconfigured"
                for channel in WECOM_CHANNELS
            }
        return result

    def configure_wecom(self, webhook, channel=None):
        path = self._webhook_path(channel)
        if isinstance(webhook, str):
            webhook = webhook.strip().replace(r"https\://", "https://", 1)
        webhook = validate_webhook(webhook)
        with self.lock:
            if channel is None and self._wecom_routes:
                raise ValueError("请分别选择开平仓通知或其他通知与告警")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".wecom-", delete=False) as tmp:
                staged = Path(tmp.name)
                try:
                    tmp.write(webhook + "\n")
                    tmp.flush()
                    os.replace(staged, path)
                finally:
                    staged.unlink(missing_ok=True)
            if channel is None:
                self.wecom_webhook = webhook
            else:
                self._wecom_routes = {**self._wecom_routes, channel: webhook}
            return self._wecom_settings()

    def test_wecom(self, channel=None):
        self._webhook_path(channel)
        with self.lock:
            if channel is None and self._wecom_routes:
                raise ValueError("请先选择要测试的通知类型")
            webhook = self._wecom_routes.get(channel, self.wecom_webhook)
        if not webhook:
            raise ValueError("请先配置企业微信 Webhook")
        message = live_event_message(self.environment, "wecom_test", "", self.clock(), {}, {})
        if channel:
            message += f"\n通知类型：{WECOM_CHANNELS[channel]}"
        send_message(webhook, message)
        return {"sent": True}

    def _setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))
        self.settings[key] = value

    @staticmethod
    def _load_chart(db, task):
        checkpoint = task.get("checkpoint")
        if not checkpoint or checkpoint.get("bars") or not checkpoint.get("last_close_ms"):
            return False  # Older snapshots already contain all their bars.
        row = db.execute("SELECT bars FROM job_charts WHERE task_id=? AND last_close_ms=?",
                         (task["id"], checkpoint["last_close_ms"])).fetchone()
        if row is None:
            return False
        checkpoint["bars"] = json.loads(row[0])
        return True

    def _save(self, task, event=None):
        task["updated_ms"] = self.clock()
        checkpoint = task.get("checkpoint") or {}
        bars = checkpoint.get("bars")
        # A confirmed bar replaces the whole checkpoint. Its historical bars
        # are immutable, unlike the signal, order and trade in the job row.
        body = task
        write_chart = False
        if bars and checkpoint.get("last_close_ms"):
            body = dict(task, checkpoint=dict(checkpoint, bars=[]))
            write_chart = self._saved_charts.get(task["id"]) is not bars
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                            (task["id"], json.dumps(body, ensure_ascii=False, allow_nan=False)))
            if write_chart:
                self.db.execute("INSERT OR REPLACE INTO job_charts VALUES (?,?,?)",
                                (task["id"], checkpoint["last_close_ms"],
                                 json.dumps(bars, separators=(",", ":"), allow_nan=False)))
            if event:
                self._journal(task["id"], *event)
        if write_chart:
            self._saved_charts[task["id"]] = bars
            if self.production_market is not None and task["control"] not in INACTIVE_TASKS:
                try:
                    self.production_market.committed((task["symbol"], task["interval"]), bars)
                except Exception:
                    LOGGER.exception("Cannot publish committed public candles to paper consumers")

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
        view = {key: copy.deepcopy(task.get(key)) for key in fields}
        if view["config"] is not None:
            view["config"].setdefault("entry_tolerance_bps", 0)
        position = view["position"]
        if position and trade:
            position["target_working_type"] = target_working_type(trade)
            position["protection_pair_active"] = bool(trade.get("protection_pair_active"))
        if position and position.get("checked_ms"):
            mark = self.feed.mark(task["symbol"], position["checked_ms"])
            if mark:
                price = decimal(mark["markPrice"])
                quantity = decimal(position["quantity"]) * (1 if position["side"] == "long" else -1)
                # Only the UI gets a mark-to-market estimate. Preserve the exchange
                # snapshot for risk, accounting and fallback when the stream ages.
                position.update(mark_price=float(price), estimated=True,
                                unrealized_pnl=float((price - decimal(position["entry_price"])) * quantity))
        return {**view,
                "folder_id": membership["folder_id"] if membership else None,
                "has_open_trade": bool(trade),
                "has_pending_order": bool(task.get("order") or manual_close and not manual_close.get("final")),
                "can_retry_close": bool(task.get("control") == "closing" and manual_close.get("retryable"))}

    def snapshot(self):
        with self._read_snapshot() as db:
            reconciling = self.reconciling.is_set()
            reconciled, account, connected, message = self._account_view
            settings = {row["key"]: json.loads(row["body"]) for row in db.execute(
                "SELECT key,body FROM settings WHERE key IN ('paused','limits','entry_transport','entry_auth_blocked')")}
            tasks = db.execute("SELECT json_remove(body, '$.checkpoint', '$.trades') FROM jobs ORDER BY rowid")
            route = getattr(self.exchange, "rest_route", None) if self.environment == "demo" else None
            return {
                "environment": self.environment, "configured": self.exchange is not None, "enabled": self.enabled,
                **({"rest_route": route} if route in ("primary", "backup") else {}),
                "supports_entry_tolerance": True,
                "new_entry_triggers": {"stop": STOP_WORKING_TYPE, "target": TARGET_WORKING_TYPE},
                "supports_position_mode": True, "demo_contract_sync": self.environment == "demo",
                "entry_transport": self._transport_status(settings),
                "market_streams": self.feed.status(), "execution_health": self._execution_health(),
                **({"production_market": self.production_market.status()} if self.production_market else {}),
                "account_stream": self.user_feed.status(),
                "request_weight": self._weight_status(),
                "position_mode": ("hedge" if self.hedge_mode else "one_way") if self.hedge_mode is not None else None,
                "paused": settings.get("paused", False), "account": copy.deepcopy(account),
                "limits": settings.get("limits", {"max_notional": None, "daily_loss": None}),
                "connected": connected, "message": message, "last_reconciled_ms": reconciled,
                "reconciling": reconciling, "shutting_down": self.draining.is_set(),
                "api_connection": self.connection_status(), "api_connections": copy.deepcopy(self.api_connections),
                "notifications": self._wecom_settings(),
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
            self._load_chart(db, task)
            apply_reconciliations(db, task)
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
            if config != effective:
                invalidate = getattr(self.exchange, "invalidate_contract", None)
                if invalidate:
                    invalidate(task["symbol"])
                self._preparation.invalidate(task["symbol"])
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
            self._saved_charts.pop(identifier, None)
            self.series.pop(identifier, None)
        return {"deleted": True}

    def set_limits(self, payload):
        limits = bounded_fields(payload, {"max_notional": (0.01, 1_000_000_000), "daily_loss": (0.01, 1_000_000_000)})
        with self.lock:
            if self._mode_change:
                raise ValueError("账户正在切换持仓模式，请稍后再保存")
            previous = self.settings.get("limits", {}).get("position_mode", "follow")
            mode = payload.get("position_mode", previous)
            if mode not in ("follow", "one_way", "hedge"):
                raise ValueError("请选择跟随币安、单向持仓或双向持仓")
            if "position_mode" in payload and payload.get("environment") != self.environment:
                raise ValueError("持仓模式的账户环境不匹配")
            if mode != "follow":
                limits["position_mode"] = mode
            if mode == "follow" or (mode == previous and "position_mode" not in payload):
                self._setting("limits", limits)
                return limits
            if payload.get("confirm_mode_change") is not True:
                raise ValueError("请明确确认账户持仓模式")

        # A mode is account-wide. Serialize with entry/exit processing, but never
        # block ordinary risk-limit edits on a round of Binance reads.
        if not self._tick_lock.acquire(timeout=2):
            raise ValueError("正在核对账户或委托，请稍后重试切换持仓模式")
        try:
            with self.credentials_lock, self.lock:
                if self.settings.get("limits", {}).get("position_mode", "follow") != previous:
                    raise ValueError("持仓模式已被其他操作更新，请刷新页面重试")
                if not self.exchange or self.draining.is_set():
                    raise ValueError("账户连接不可用，无法核验持仓模式")
                self._mode_change = True
                try:
                    self._set_position_mode(mode)
                    self._setting("limits", limits)
                    with self.db:
                        self._journal(None, "position_mode", "已核验账户持仓模式", {"position_mode": mode})
                except ExchangeError as exc:
                    raise ValueError("无法核验账户持仓模式 · " + str(exc)) from None
                finally:
                    self._mode_change = False
                    self._wake.set()
                return limits
        finally:
            self._tick_lock.release()

    def _set_position_mode(self, mode):
        client = self.exchange
        target = mode == "hedge"
        actual = self._io(client.position_mode)
        self._accept_mode(actual, self.clock())
        if actual == target:
            return
        if self.environment != "demo":
            raise ValueError("请先在币安正式子账户手动调整持仓模式，工作台只核验正式账户")

        def safe():
            with self.lock:
                active = [t for t in self.tasks.values() if t["control"] not in INACTIVE_TASKS]
                return (not self.draining.is_set() and client is self.exchange and self._mode_change
                        and not any(t.get("trade") or t.get("position") or t.get("order") or t.get("signal")
                                    or t["control"] in FINISHING_TASKS for t in self.tasks.values())
                        and (target or len({t["symbol"] for t in active}) == len(active)))

        if not safe():
            raise ValueError("请先核对持仓、委托及待开仓信号。切换至单向前，同一合约只能保留一个活动任务")
        self._account_epoch += 1
        self._refresh.invalidate()
        self._refresh.audited.clear()
        self._startup_reconciliation = True
        self.hedge_mode = self.position_mode_checked_ms = None
        confirmed = self._io(sync_demo_mode, client, self._reads, target, safe)
        self._accept_mode(confirmed, self.clock())

    def _mode_matches(self):
        expected = self.settings.get("limits", {}).get("position_mode", "follow")
        return expected == "follow" or expected in ("one_way", "hedge") and self.hedge_mode is (expected == "hedge")

    def _request_contract_sync(self, task):
        self._demo_starts.discard(task["id"])
        if (self.environment == "demo" and getattr(self.exchange, "environment", None) == "demo"
                and not any(task.get(k) for k in ("order", "trade", "position", "signal"))):
            self._demo_starts.add(task["id"])

    def _sync_start_contract(self, task):
        identifier, client = task["id"], self.exchange
        config = task["config"]
        mode, auto_add = margin_settings(config)
        leverage = config["leverage"]
        epoch = self._controls.get(identifier), self._account_epoch

        def authorized():
            with self.lock:
                peers = self._same_symbol_tasks(task)
                return (self.environment == "demo" and not self.draining.is_set() and self.exchange is client
                        and not self.settings.get("paused") and not self._mode_change and self._mode_matches()
                        and task["control"] == "running" and task["config"] is config
                        and epoch == (self._controls.get(identifier), self._account_epoch)
                        and all(margin_settings(t["config"]) == (mode, auto_add)
                                and t["config"]["leverage"] == leverage
                                and not any(t.get(k) for k in ("order", "position", "trade", "signal"))
                                for t in [task, *peers]))

        self._demo_starts.discard(identifier)
        self._preparation.invalidate(task["symbol"])
        try:
            verified, changes = self._io(sync_demo_contract, client, self._reads, task["symbol"],
                                         mode, leverage, auto_add, authorized)
        except (ConfigurationBlocked, ExchangeError) as exc:
            if epoch == (self._controls.get(identifier), self._account_epoch) and task["control"] == "running":
                self._block(task, f"测试合约设置未确认 · {exc}")
            return None
        if epoch != (self._controls.get(identifier), self._account_epoch) or task["config"] is not config:
            raise ControlChanged()
        if changes:
            self._refresh.invalidate()
            self._save(task, ("contract_synced", f"测试合约已核对 · {MARGIN_MODES[mode]} {leverage} 倍",
                              {"changed": changes, "margin_mode": mode, "leverage": leverage}, False))
        return verified

    def _transport_status(self, settings):
        mode = "auto" if settings.get("entry_transport") == "auto" else "rest"
        status = {"state": "off", "ping_ms": None}
        if self._subscribe and self.exchange is not None:
            health = self.exchange.order_status()
            if isinstance(health, dict):
                status = health
        if settings.get("entry_auth_blocked"):
            status = {"state": "auth_failed", "ping_ms": None}
        route = "WS" if mode == "auto" and status["state"] == "ready" else "REST"
        return {"mode": mode, **status, "route": None if status["state"] == "auth_failed" else route}

    def _sync_transport(self):
        if self._subscribe and self.exchange is not None:
            active = (self.started and self.enabled and not self.draining.is_set()
                      and self.settings.get("entry_transport") == "auto"
                      and not self.settings.get("entry_auth_blocked")
                      and any(t["control"] == "running" for t in self.tasks.values()))
            try:
                self.exchange.trade_stream(active)
            except RuntimeError:
                # An optional stream must never interrupt position protection.
                LOGGER.warning("Order stream unavailable; continuing with REST")

    def set_entry_transport(self, payload):
        mode = payload.get("mode")
        if payload.get("environment") != self.environment or mode not in ("rest", "auto"):
            raise ValueError("请选择本账户的 REST 或自动开仓模式")
        if mode == "auto" and self.environment == "production" and payload.get("confirm_production") is not True:
            raise ValueError("请确认正式子账户启用自动开仓通道")
        with self.lock:
            if self.draining.is_set():
                raise ValueError("交易服务正在关闭")
            if mode != self.settings.get("entry_transport", "rest"):
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO settings VALUES ('entry_transport', ?)", (json.dumps(mode),))
                    self._journal(None, "entry_transport", "后续开仓通道已切换", {"mode": mode})
                self.settings["entry_transport"] = mode
                self._transport_epoch += 1
                self._sync_transport()
                self._wake.set()
            return self._transport_status(self.settings)

    def account_action(self, action):
        if action not in {"pause", "resume"}:
            raise ValueError("不支持的账户操作")
        with self.lock:
            self._setting("paused", action == "pause")
            self._refresh.invalidate()
            self._refresh.audited.clear()
            if action == "resume":
                self.position_mode_checked_ms = None
            self._wake.set()
            self._account_epoch += 1
            for task_id in self.tasks:
                self._recovery.discard(task_id)
            if action == "pause":
                for task in self.tasks.values():
                    if task.get("order"):
                        task["order"]["cancel_reentry"] = True
                        self._save(task)
                    elif task["control"] == "running":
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
            if action == "takeover" and identifier in self._managing:
                raise ValueError("正在核对成交或保护单，请稍后再接管")
            if action in {"start", "resume"}:
                if self._mode_change:
                    raise ValueError("持仓模式切换中，请稍后启动")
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
                        hedge = self._accept_mode(self.exchange.position_mode(), self.clock())
                    except ExchangeError as exc:
                        raise ValueError("暂时无法确认币安持仓模式，请重试") from exc
                    if not hedge:
                        raise ValueError("单向持仓下，同一合约只能运行一个实盘任务")
                    if any(other["config"]["leverage"] != task["config"]["leverage"] for other in others):
                        raise ValueError("同一合约的多空仓位共用杠杆，请将任务配置为相同倍数")
                    if any(margin_settings(other["config"]) != margin_settings(task["config"]) for other in others):
                        raise ValueError("同一合约的多空任务须使用相同保证金设置")
                else:
                    self.position_mode_checked_ms = None
                task.update(control="running", entry_after_ms=self.clock(), recheck_takeover=previous == "takeover",
                            validated=False)
                self._request_contract_sync(task)
                self._state(task, "recovering", "等待币安核对")
            elif action in {"pause", "takeover"}:
                if previous in INACTIVE_TASKS or previous in FINISHING_TASKS:
                    raise ValueError("当前状态不支持此操作")
                if previous == "takeover" and action == "pause":
                    raise ValueError("任务处于人工接管")
                task["control"] = "paused" if action == "pause" else "takeover"
                if task.get("order"):
                    task["order"]["cancel_reentry"] = True
                else:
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
            self._controls[identifier] = self._controls.get(identifier, 0) + 1
            self._recovery.discard(identifier)
            self._refresh.audited.pop(identifier, None)
            self._refresh.flat_reads.pop(identifier, None)
            self._refresh.follow_up.pop(identifier, None)
            self._refresh.flat_checks.pop(identifier, None)
            if action in {"start", "resume", "close", "stop"}:
                self._refresh.invalidate()
                if action in {"close", "stop"}:
                    self._retry_at = 0
            self._wake.set()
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
        if task.get("order"):
            task["order"]["cancel_reentry"] = True
        else:
            task["signal"] = None
        message = ("等待币安核对仓位并提交市价平仓" if action == "close"
                   else "已停止新开仓，等待持仓和委托全部退出")
        self._state(task, task["control"], message, "close_requested" if action == "close" else "stop_requested")

    def _same_symbol_tasks(self, task):
        return [
            other for other in self.tasks.values()
            if other["id"] != task["id"] and other["symbol"] == task["symbol"] and other["control"] not in INACTIVE_TASKS
        ]

    def _accept_mode(self, mode, started):
        if type(mode) is not bool:
            raise ExchangeError("持仓模式响应无效")
        self.hedge_mode, self.position_mode_checked_ms = mode, started
        return mode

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
                self._wake.clear()
                self._recovery.consume_wake()
                started = self.clock()
                if self.tick(scheduled=True):
                    if self._execution_health()["stalled"]:
                        with self.lock:
                            self._require_reconciliation()
                            self._stalled.clear()
                        LOGGER.warning("%s executor resumed, forcing full reconciliation", self.environment)
                    self.heartbeat_ms = self.clock()
                    self._last_progress = time.monotonic()
                delay = self._next_delay(started)
                if not self.draining.is_set():
                    self._wake.wait(delay)
            except Exception:
                LOGGER.exception("%s execution tick failed", self.environment)
                with self.lock:
                    self._require_reconciliation()
                self.draining.wait(1)

    def _next_delay(self, started):
        with self.lock:
            jobs = [t for t in self.tasks.values() if t["control"] == "running"]
            active = [t for t in self.tasks.values() if t["control"] not in INACTIVE_TASKS]
            now = self.clock()
            if active:
                until = self._budget.snapshot()["cooldown_until_ms"] or self._retry_at
                if until > now:
                    # Do not spin on pending pushes while the exchange cannot be queried.
                    return min(POLL_MS, until - now) / 1000
            delay = next_delay(jobs, started, now, streaming=self._refresh.streaming)
            if active and self.connected:
                delay = min(delay, self._refresh.delay(active, now, self._exposed(active)))
            elif active:
                retry_ms = URGENT_MS if any(map(urgent, active)) else POLL_MS
                delay = min(delay, retry_ms / 1000)
            checkpoints = {}
            for task in jobs:
                key = task["symbol"], task["interval"]
                stamp = (task.get("checkpoint") or {}).get("last_close_ms") or 0
                checkpoints[key] = min(stamp, checkpoints.get(key, stamp))
            self.feed.acknowledge(checkpoints)
            # A market acknowledgement can clear the shared wake flag even
            # when a private event arrived during REST or order processing.
            if (self._recovery.consume_wake() or self.user_feed.pending()) and active:
                self._wake.set()
            return delay

    def _weight_status(self):
        snapshot = self._budget.snapshot()
        snapshot.pop("generation")
        snapshot["retry_at_ms"] = self._retry_at if self._retry_at > self.clock() else None
        return snapshot

    def _defer_checks(self, jobs, scheduled):
        quota = self._budget.snapshot()
        self._refresh.factor = quota["factor"]
        if quota["generation"] != self._limit_generation:
            self._limit_generation = quota["generation"]
            self._require_reconciliation()
            self._retry_at = 0
            for task in jobs:
                self._preparation.invalidate(task["symbol"])
                self._recovery.discard(task["id"])
        if quota["cooldown_until_ms"]:
            code = quota["status"]
            reason = "IP 暂时封禁" if code == 418 else "请求限流"
            message = f"币安 HTTP {code} · {reason}，等待冷却" if code else "等待请求冷却"
            self._record_connection(message, jobs, None, {
                "error_type": "rate_limit", "http_status": code,
                "cooldown_until_ms": quota["cooldown_until_ms"],
                "used_weight_1m": quota["exchange_used"],
            }, deferred=True)
            return True
        return scheduled and self.clock() < self._retry_at

    def _exposed(self, jobs):
        return bool(self.last_open_order_margin or any(self.account_positions.values())
                    or any(t.get("trade") or t.get("order") or t.get("position") for t in jobs))

    def tick(self, *, scheduled=False):
        """The background loop respects due times. Explicit ticks request a full reconciliation."""
        # Only one coordinator per environment. Never queue a duplicate pass.
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            with self.lock:
                if not self.enabled or self.draining.is_set():
                    return
                jobs = [t for t in self.tasks.values() if t["control"] not in INACTIVE_TASKS]
                self.feed.clear_watches()
                self.feed.retain_signals(t["id"] for t in jobs if t.get("signal"))
                if self.started and self._subscribe:
                    self._sync_transport()
                    try:
                        self.user_feed.sync(self.exchange if jobs else None)
                    except Exception as exc:
                        LOGGER.warning("Private stream unavailable, using REST (%s)", type(exc).__name__)
                    try:
                        self._share_sources(jobs)
                        self.feed.sync((t["symbol"], t["interval"]) for t in jobs)
                    except Exception:
                        # A public-stream failure must never prevent order reconciliation.
                        LOGGER.exception("public subscription failed; using REST")
                if not jobs:
                    return True
                if self._defer_checks(jobs, scheduled):
                    return True
                self.reconciling.set()
                if not self.settings.get("paused") and self._refresh.factor < 4:
                    self._preparation.schedule(self._warmers, self.exchange, self.clock, self.draining, jobs)
            try:
                self._connection_supervised(jobs, scheduled)
            except ReadTimeout as exc:
                with self.lock:
                    self._require_reconciliation()
                    self._record_connection(str(exc), jobs, None, exc.diagnostics)
            return True
        finally:
            self.reconciling.clear()
            self._tick_lock.release()

    def _require_reconciliation(self):
        self._refresh.invalidate()
        self._startup_reconciliation = True
        self.position_mode_checked_ms = None

    @contextmanager
    def _outside_lock(self):
        # Worker methods enter with exactly one acquisition, outside DB transactions.
        self.lock.release()
        try:
            yield
        finally:
            self.lock.acquire()

    def _io(self, operation, *args, **kwargs):
        # A request already sent must always complete reconciliation, even on pause.
        with self._outside_lock():
            return operation(*args, **kwargs)

    def _audit_read(self, protected, operation, *args, **kwargs):
        if protected and isinstance(self.exchange, BinanceExecution):
            return self._reads.submit(self.exchange.protection_read, operation, *args, **kwargs)
        return self._reads.submit(operation, *args, **kwargs)

    def _order_read(self, operation, *args, **kwargs):
        # A pause must not suppress reconciliation of an already-submitted order.
        # No detached thread is allowed to mutate a task or send an order.
        if isinstance(self.exchange, BinanceExecution) and operation == self.exchange.position:
            future = self._order_reads.submit(self.exchange.protection_read, operation, *args, **kwargs)
        else:
            future = self._order_reads.submit(operation, *args, **kwargs)
        with self._outside_lock():
            wait_reads([future])
        return future.result()

    def _await_reads(self, task, *futures):
        epoch = self._controls.get(task["id"]), self._account_epoch
        try:
            with self._outside_lock():
                wait_reads(futures)
        finally:
            if self.draining.is_set() or epoch != (self._controls.get(task["id"]), self._account_epoch):
                raise ControlChanged()
        return [future.result() for future in futures]

    def _read(self, task, operation, *args, **kwargs):
        return self._await_reads(task, self._reads.submit(operation, *args, **kwargs))[0]

    def _priority(self, task):
        if (task.get("trade") or task.get("order") or task.get("position")
                or task["control"] in FINISHING_TASKS):
            return 0
        last = (task.get("checkpoint") or {}).get("last_close_ms")
        if last and self.clock() - last >= 2 * INTERVAL_MS[task["interval"]]:
            return 3
        if task.get("signal") and self.clock() - task["signal"]["close_ms"] > ENTRY_SNAPSHOT_MS:
            return 3 if task["status"] == "recovering" else 2
        return 1

    @staticmethod
    def _day_start(now):
        day = datetime.fromtimestamp(now / 1000, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        return int(day.timestamp() * 1000)

    def _read_snapshot_result(self, reads):
        if self._day_start(self.clock()) != reads.day:
            raise ExchangeError("已跨北京时间零点，等待重新核对当日流水")
        if reads.validated == reads.key:
            return reads.account
        if reads.mode is not None:
            self._accept_mode(reads.mode.result(), reads.observed)
        if reads.balances is None:
            return self._account_view[1]
        income = reads.income.result() if reads.income is not None else None
        if reads.income is not None and not isinstance(income, list):
            raise ExchangeError("账户流水响应无效")
        account = self._account_snapshot(reads.balances.result(), income)
        if reads.risk_deadline is not None:
            account["daily_checked_ms"] = reads.income_checked_ms
        reads.account, reads.validated = account, reads.key
        return account

    def _entry_account(self, task, reads, hedge):
        # Only an independently validated signed snapshot can seed the next
        # round. UI values and private-event payloads never authorize orders.
        reads.request_risk(self._refresh, self.clock(), self._exposed(self.tasks.values()))
        self._await_reads(task, *reads.futures())
        if (reads.revision != self._refresh.revision or self.exchange is not reads.client
                or self.user_feed.pending()):
            raise ControlChanged()
        reads.account = self._read_snapshot_result(reads)
        if hedge != self.hedge_mode:
            raise ExchangeError("币安持仓模式已变化，等待重新核对仓位")
        return reads.account

    def _connection_supervised(self, jobs, scheduled):
        ready = Future()
        with self.lock:
            started = self.clock()
            day = self._day_start(started)
            schedule = self._refresh
            if ((schedule.background and overdue(schedule.background.futures()))
                    or any(overdue(fs) for _, fs in schedule.flat_reads.values())):
                raise ReadTimeout("background")
            schedule.streaming, changes = self.user_feed.drain()
            if changes.full:
                # A stream has no replay cursor. Reconcile the entire account
                # after a gap before authorizing another entry.
                self._startup_reconciliation = True
            if changes.config:
                for symbol in {job["symbol"] for job in jobs}:
                    if changes.full or symbol in changes.symbols:
                        self._preparation.invalidate(symbol)
                        self.exchange.invalidate_contract(symbol)
            reads = AccountReads(self.exchange, self._hot_reads, started, day, schedule.revision)
            reads.pushed = changes.balance or changes.full
            force = not scheduled or self._startup_reconciliation or not self.connected or changes.full
            # With an account stream, use the 1s risk warmup instead of
            # fetching the same balance, income and mode 15s before close.
            prepare = (not schedule.streaming and schedule.factor == 1 and not self.settings.get("paused")
                       and schedule.preclose(jobs, started))
            rollover = schedule.income_ms is None or schedule.income_ms < day
            balance_period = schedule.balance_period(self._exposed(jobs))
            warm = scheduled and schedule.factor < 4 and not self.settings.get("paused") and schedule.warm_risk(jobs, started)
            if force or reads.pushed or rollover:
                schedule.clear_prefetch()
            background = self.started and scheduled and not (force or reads.pushed or rollover)
            requested = dict(
                balance=force or prepare or changes.balance or due(schedule.balance_ms, started, balance_period),
                income=force or prepare or changes.income or rollover or due(schedule.income_ms, started, INCOME_MS * schedule.factor),
                mode=prepare or changes.full or changes.config or not self.connected
                or due(self.position_mode_checked_ms, started, MODE_MS * schedule.factor))
            if warm:
                requested.update(balance=True, income=True, mode=True)
            if background:
                # Routine reads in flight never hold the coordinator across
                # a close. A signal always gets its own fresh read if needed.
                pending = schedule.background
                if pending and warm:
                    pending.cancel()
                    schedule.background = pending = None
                if pending and all(f.done() for f in pending.futures()):
                    schedule.background = None
                    reads.balances, reads.income, reads.mode = pending.key
                    reads.observed = pending.started
                    reads.risk_deadline = reads.observed + RISK_TTL_MS
                    reads.income_checked_ms = pending.started if reads.income else (
                        self._account_view[1] or {}).get("daily_checked_ms")
                elif pending is None and any(requested.values()):
                    pool = self._hot_reads if warm else self._reads
                    pending = AccountReads(self.exchange, pool, started, day, schedule.revision)
                    pending.request(**requested)
                    schedule.background = pending
                    for future in pending.futures():
                        future.add_done_callback(lambda _: self._wake.set())
            else:
                reads.request(**requested)
            groups = {}
            for task in sorted(jobs, key=self._priority):
                changed = schedule.changed(task, started, changes.symbols)
                audit = force or changed or schedule.audit_due(task, started)
                last = (task.get("checkpoint") or {}).get("last_close_ms")
                new_bar = last is not None and last + INTERVAL_MS[task["interval"]] <= started
                ordinary = (background and not changed and not task.get("recheck_takeover")
                            and task["control"] == "running" and task["status"] == "running"
                            and task.get("validated") and not self._owned_position_side(task)
                            and not task.get("position") and not task.get("signal"))
                if ordinary and audit and not new_bar:
                    completed = schedule.flat_audit(task, self._reads, self.exchange, self.hedge_mode, self._wake)
                    if completed is None:
                        continue
                    reads.flat[task["id"]] = (self.hedge_mode, completed)
                else:
                    schedule.flat_reads.pop(task["id"], None)
                    if ordinary and new_bar:
                        audit = False  # a qualifying signal reads its own position and both order lists
                if (audit or new_bar or task.get("signal") or task.get("recheck_takeover")
                        or task["status"] == "recovering" or task["control"] in FINISHING_TASKS):
                    groups.setdefault(task["symbol"], []).append((task, audit))
            if not groups and not reads.futures():
                return
            workers = [self._symbols.submit(self._process_symbol, group, ready, reads, reads.mode, scheduled)
                       for group in groups.values()]
        failure = None
        try:
            with self.lock:
                # Another worker may upgrade this round from balance only to
                # full risk checks. Do not wait for an upgraded read under lock.
                while any(not f.done() for f in reads.futures()):
                    self._io(wait_reads, reads.futures())
                if reads.client is self.exchange:
                    reads.account = self._read_snapshot_result(reads)
        except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
            failure = exc
        except Exception:
            LOGGER.exception("account snapshot failed")
            failure = ExchangeError("账户对账失败")
        finally:
            ready.set_result(None if failure else reads.account)
        # Only symbol workers may place orders. Do not detach one on a read timeout.
        # Recheck their completion even if a Future notification is missed.
        while any(not worker.done() for worker in workers):
            wait(workers, timeout=1)
        for worker in workers:
            error = worker.result()
            failure = error if isinstance(error, ReadTimeout) else failure or error
        with self.lock:
            if self.draining.is_set() or reads.client is not self.exchange:
                return
            # A fill, partial reduction or close supersedes every earlier snapshot.
            # Complete order protection first, then fetch once for all changed tasks.
            if reads.revision != schedule.revision and not failure:
                now = self.clock()
                reads = AccountReads(self.exchange, self._reads, now, self._day_start(now), schedule.revision)
                reads.request(income=True)
                self._io(wait_reads, reads.futures())
                if self.draining.is_set() or reads.client is not self.exchange:
                    return
                try:
                    reads.account = self._read_snapshot_result(reads)
                except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
                    failure = exc
            if failure:
                if isinstance(failure, ReadTimeout):
                    self._startup_reconciliation = True
                schedule.invalidate()
                self.position_mode_checked_ms = None
                self._record_connection(str(failure) or "对账未完成", jobs, None, getattr(failure, "diagnostics", None))
            elif (reads.balances is not None and reads.validated == reads.key
                  and reads.revision == schedule.revision):
                if reads.risk_source == "memory":
                    # Reading a previous snapshot is not a successful REST refresh.
                    return
                schedule.balance_ms = reads.observed
                if reads.income is not None:
                    schedule.income_ms = reads.observed
                if (schedule.streaming and reads.mode and reads.income and not self.user_feed.pending()
                        and not reads.pushed and reads.risk_source == "REST"
                        and 0 <= self.clock() - reads.observed < RISK_TTL_MS):
                    reads.risk_started = reads.observed
                    schedule.risk = reads
                else:
                    schedule.risk = None
                if schedule.background and schedule.background.started <= reads.started:
                    schedule.background.cancel()
                    schedule.background = None
                self._record_connection("", jobs, reads.account)

    def _process_symbol(self, tasks, ready, reads, initial_mode, scheduled):
        failure = None
        for task, audit in tasks:
            with self.lock:
                if self.draining.is_set() or reads.client is not self.exchange:
                    break
                if task["control"] in INACTIVE_TASKS:
                    continue
                try:
                    if initial_mode is not None and not self._owned_position_side(task):
                        mode, = self._await_reads(task, initial_mode)
                        self._accept_mode(mode, reads.observed)
                    self._tick_task(task, ready, reads, audit, scheduled)
                except (ControlChanged, ExchangeRequestCancelled):
                    continue
                except MarketUnavailable as exc:
                    if task["control"] == "running" and not (task.get("order") or task.get("trade")):
                        self._state(task, "recovering", str(exc))
                    else:
                        LOGGER.warning("%s %s: %s", self.environment, task["symbol"], exc)
                except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
                    failure = exc if isinstance(exc, ReadTimeout) else failure or exc
                    if task["control"] == "running":
                        self._state(task, "recovering", "对账或行情中断，暂停开仓")
                    elif task["control"] in FINISHING_TASKS:
                        self._state(task, task["control"], "等待交易连接恢复并完成仓位核对")
                except Exception:
                    failure = failure or ExchangeError("程序处理异常")
                    LOGGER.exception("execution task failed")
                    if task["control"] == "running":
                        self._state(task, "recovering", "程序处理异常，暂停开仓")
        return failure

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

    def _record_connection(self, message, jobs, account, diagnostics=None, *, deferred=False):
        connected = not message
        now = self.clock()
        started = self.connection_failed_since_ms
        elapsed = max(0, now - started) if started is not None else 0
        data = {"started_ms": started if started is not None else now, "elapsed_seconds": elapsed // 1000}
        if connected:
            self._failures = self._retry_at = 0
            if started is not None:
                with self.db:
                    self._journal(None, "connection", "交易连接已恢复并完成本轮对账",
                                  {**data, "severity": "recovered"}, self.connection_alert_level is not None)
            self.connection_failed_since_ms = None
            self.connection_alert_level = None
            self.last_reconciled_ms = now
            self._startup_reconciliation = False
        else:
            if not deferred:
                self._failures = min(self._failures + 1, 5)
                cap = URGENT_MS if any(map(urgent, jobs)) else 10_000 if self._exposed(jobs) else 30_000
                self._retry_at = now + min(cap, POLL_MS * (2 ** (self._failures - 1)))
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

    def _account_snapshot(self, account, income):
        if not isinstance(account.get("assets"), list) or not isinstance(account.get("positions"), list):
            raise ExchangeError("币安 U 本位账户响应无法核对")
        if (not self.settings.get("entry_auth_blocked")
                and self.api_connections[self.environment]["status"] != "available"):
            self._set_api_status(self.environment, "available", "U 本位账户只读连接可用", checked=True)
        self.account_positions = {
            (item.get("symbol"), item.get("positionSide", "BOTH")): abs(decimal(item["notional"]))
            for item in account["positions"]
        }
        notional = sum(self.account_positions.values(), Decimal(0))
        self.last_open_order_margin = decimal(account.get("totalOpenOrderInitialMargin", 0))
        if income is None:
            previous = self._account_view[1]
            if not previous:
                raise ExchangeError("等待首次核对账户流水")
            daily = previous["daily_pnl"]
            unknown_fee = not previous["daily_pnl_complete"]
            daily_checked_ms = previous.get("daily_checked_ms")
        else:
            relevant = [item for item in income if item["incomeType"] in {"REALIZED_PNL", "COMMISSION", "FUNDING_FEE"}]
            daily = sum((decimal(item["income"]) for item in relevant if item["asset"] == "USDT"), Decimal(0))
            unknown_fee = any(item["asset"] != "USDT" and decimal(item["income"]) for item in relevant)
            daily_checked_ms = self.clock()
        asset = usdt_asset(account)
        contract_account = {
            "available": float(decimal(asset["availableBalance"])),
            "equity": float(decimal(asset["marginBalance"])),
            "notional": float(notional), "daily_pnl": float(daily), "daily_pnl_complete": not unknown_fee,
            "daily_checked_ms": daily_checked_ms,
        }
        if all(account.get(key) is not None for key in CROSS_ACCOUNT_FIELDS):
            available, wallet, upnl, maintenance = (decimal(account[key]) for key in CROSS_ACCOUNT_FIELDS)
            if maintenance < 0:
                raise ValueError("币安全仓维持保证金无效")
            contract_account["cross"] = {"available": float(available), "equity": float(wallet + upnl),
                                         "maintenance": float(maintenance)}
        return contract_account

    @contextmanager
    def _managing_orders(self, task):
        self._managing.add(task["id"])
        try:
            yield
        finally:
            self._managing.discard(task["id"])

    def _tick_task(self, task, ready, reads, audit, scheduled):
        symbol = task["symbol"]
        owned_side = self._owned_position_side(task)
        hedge = owned_side in HEDGE_SIDES if owned_side else self.hedge_mode
        finishing = task["control"] in FINISHING_TASKS
        checked_mode, prepared = reads.flat.get(task["id"], (None, None))
        if checked_mode != hedge or owned_side or finishing:
            prepared = None
        if audit:
            self._refresh.audited[task["id"]] = reads.started
        if not audit and (owned_side or task.get("position")):
            if not finishing:
                self._load_signals(task, self._filters(task), allow_entries=False, background=scheduled)
            return
        if (hedge and owned_side is None) or (not audit and not finishing):
            position, orders, algos = {"positionAmt": "0"}, [], []
            if scheduled and audit and hedge and not finishing and (reads.pushed or not task.get("signal")):
                # A flat hedge task owns neither leg. An opposite position is
                # allowed. Check ownership only when the direction is known.
                positions, _, _ = self._await_reads(task, *prepared) if prepared else self._side_reads(task)
                if set(positions) - HEDGE_SIDES:
                    raise ExchangeError("币安持仓与已确认的双向模式不一致")
        else:
            position, orders, algos = self._await_reads(task, *prepared) if prepared else self._await_reads(
                task, self._audit_read(owned_side, self.exchange.position, symbol, **self._position_side_args(owned_side)),
                self._audit_read(owned_side, self.exchange.open_orders, symbol),
                self._audit_read(owned_side, self.exchange.open_algos, symbol))
            if hedge:
                orders = self._orders_for_position_side(orders, owned_side)
                algos = self._orders_for_position_side(algos, owned_side)
        amount = decimal(position["positionAmt"])
        if task["control"] == "takeover":
            self._position_view(task, position, algos)
            self._load_signals(task, self._filters(task), allow_entries=False, background=scheduled)
            return
        if task.get("order") and not task.get("trade"):
            identifier = task["order"]["id"]
            with self._managing_orders(task):
                self._reconcile_entry(task, amount, orders)
            if task.get("trade"):
                return
            if (scheduled and not task.get("order")
                    and any(row.get("clientOrderId") == identifier for row in orders)):
                # The list of orders predates the terminal response above.
                self._refresh.follow_up[task["id"]] = self.clock() + URGENT_MS
                self._state(task, "recovering", "开仓委托已结束，等待挂单列表更新")
                return
        if task.get("trade"):
            if scheduled and not self._refresh.confirm_flat(task, reads.started, amount, algos):
                self._state(task, "recovering", "币安仓位暂为空，保留保护单并复核")
                return
            with self._managing_orders(task):
                managed = self._manage_position(task, position, orders, algos)
            if managed:
                if not finishing:
                    self._load_signals(task, self._filters(task), allow_entries=False, background=scheduled)
                return
        self._position_view(task, position, algos)
        if task["control"] in FINISHING_TASKS:
            unassigned = hedge and owned_side is None and self._unassigned_hedge_activity(task)
            if not (task.get("order") or amount or orders or algos or unassigned):
                self._complete_stop(task)
            elif not task.get("order"):
                self._state(task, task["control"], "发现币安有未归属的仓位或委托，请核对后再结束")
            return
        if task["control"] == "paused" or self.settings.get("paused"):
            self._state(task, "paused", "已暂停新开仓")
            self._load_signals(task, self._filters(task), allow_entries=False, background=scheduled)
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
        if not hedge and self._same_symbol_tasks(task):
            self._block(task, "单向持仓下，同一合约只能运行一个实盘任务")
            return
        if not self._mode_matches():
            self._block(task, "币安持仓模式与账户风控不一致，请核对后恢复")
            return
        filters = self._filters(task)
        if not task.get("validated"):
            contract = self._preparation.get(symbol, self.clock(), "symbol_config")
            if task["id"] in self._demo_starts:
                if self._await_reads(task, ready)[0] is None:
                    self._state(task, "recovering", "等待账户核对后同步测试合约")
                    return
                contract = self._sync_start_contract(task)
                if contract is None:
                    return
            if self._symbol_config(task, contract) is None:
                return
            task["validated"] = True
            self._save(task)
        try:
            if not self._load_signals(task, filters, background=scheduled):
                return
        except (ValueError, KeyError, DecimalException) as exc:
            raise MarketUnavailable(f"等待有效的收盘 K 线 · {exc}") from exc
        signal = task.get("signal")
        if signal:
            if self.settings.get("entry_auth_blocked"):
                self._state(task, "recovering", "开仓认证失败，请重新验证 API")
                return
            try:
                self._consider_entry(task, signal, filters, reads, audit and not prepared, ready,
                                     hedge=hedge, background=scheduled)
            except EntryRejected as exc:
                self._discard_signal(task, str(exc), rejected=True)
        elif self._await_reads(task, ready)[0] is None:
            self._state(task, "recovering", "账户对账未完成")
        elif task["status"] != "running" or task.get("message") != "等待确认收盘信号":
            self._state(task, "running", "等待确认收盘信号")

    def _unassigned_hedge_activity(self, task):
        assigned = {self._owned_position_side(other) for other in self._same_symbol_tasks(task)}
        assigned.discard(None)
        positions, orders, algos = self._side_reads(task)
        return (any(side not in assigned and decimal(row["positionAmt"]) for side, row in positions.items())
                or any(row.get("positionSide") not in assigned for row in orders + algos))

    def _side_reads(self, task):
        return self._await_reads(task, *(self._reads.submit(fn, task["symbol"]) for fn in
                                        (self.exchange.positions, self.exchange.open_orders, self.exchange.open_algos)))

    def _complete_stop(self, task):
        task.update(control="stopped", signal=None, validated=False)
        self._state(task, "stopped", "币安仓位及相关委托已核对，任务已停止")

    def _market_read(self, task, fn, *args, **kwargs):
        try:
            return self._read(task, fn, *args, **kwargs)
        except (ExchangeError, ValueError) as exc:
            raise MarketUnavailable(f"行情暂不可用，等待重试 · {exc}") from exc

    def _filters(self, task):
        symbol = task["symbol"]
        data = self._preparation.get(symbol, self.clock(), "filters")
        if data is None:
            data = self._market_read(task, self.exchange.filters, symbol)
        if not supports_execution(data, symbol):
            raise MarketUnavailable("该环境的合约类型、交易状态或委托类型不满足执行要求")
        return {item["filterType"]: item for item in data["filters"]}

    @staticmethod
    def _advance_candles(engine, candles, current, entry_after, ttl):
        if not engine.last_close_ms:
            engine.bootstrap([numeric_candle(bar) for bar in candles], current)
            return None
        candidate = None
        for candle in candles:
            close = candle["close_time_ms"] + 1
            if close <= engine.last_close_ms:
                continue
            entries = candidate is None and entry_after is not None and close >= entry_after
            intent = engine.on_bar(numeric_candle(candle), current, allow_entries=entries)
            if intent and intent.close_ms + ttl > current:
                candidate = (intent, "WS" if candle.get("source") == "binance_ws" else "REST")
        return candidate

    @classmethod
    def _recover_series(cls, exchange, source, tick, checkpoint, options, current, entry_after, ttl):
        # Work on a private copy. A pause, client change or invalid gap can
        # discard this result without changing the saved strategy state.
        engine = LiveSignals(source, tick, state=checkpoint)
        candles = exchange.klines(source["symbol"], source["interval"], **options)
        candidate = cls._advance_candles(engine, candles, current, entry_after, ttl)
        if engine.last_close_ms != options["end_ms"] + 1:
            raise MarketUnavailable("等待币安确认最新 K 线")
        return engine, candidate

    def _load_signals(self, task, filters, *, allow_entries=True, background=False):
        current = self.clock()
        tick_size = filters["PRICE_FILTER"]["tickSize"]
        checkpoint = task.get("checkpoint")
        engine = self.series.get(task["id"])
        if engine is None:
            # Restoring hundreds of candles can fault in swapped pages. Do not
            # hold up other symbols or install a result after a control change.
            engine = self._read(task, LiveSignals, task["source_config"], tick_size, state=checkpoint)
            self.series[task["id"]] = engine
        last = engine.last_close_ms
        interval = task["interval"]
        step = INTERVAL_MS[interval]
        latest_expected = current // step * step
        if last == latest_expected:
            return True
        if last and latest_expected - last > 1499 * step:
            # A waiting signal has long since expired. Rebuild the indicators from history.
            engine = LiveSignals(task["source_config"], tick_size)
            self.series[task["id"]] = engine
            last = None
        entry_after = task["entry_after_ms"] if allow_entries and not task.get("signal") else None
        ttl = task["config"]["signal_ttl_seconds"] * 1000
        backlog = not last or latest_expected - last > step or current - latest_expected > ENTRY_SNAPSHOT_MS
        options = dict(limit=min(1500, (latest_expected - last) // step + 1),
                       start_ms=last) if last else dict(limit=1200)
        options["end_ms"] = latest_expected - 1
        if background and backlog:
            key = ("candles", last, latest_expected, tick_size, entry_after, ttl)
            future = self._recovery.poll(task["id"], key, self._recover_series, self.exchange,
                                         task["source_config"], tick_size, checkpoint if last else None,
                                         options, current, entry_after, ttl)
            if future is None:
                if allow_entries and task.get("message") != "正在补齐策略 K 线":
                    self._state(task, "recovering", "正在补齐策略 K 线")
                return False
            try:
                engine, candidate = future.result()
            except (ExchangeError, ValueError) as exc:
                raise MarketUnavailable(f"等待补齐收盘 K 线 · {exc}") from exc
            self.series[task["id"]] = engine
        else:
            def request():
                return self._reads.submit(self.exchange.klines, task["symbol"], interval, **options)
            epoch = self._controls.get(task["id"]), self._account_epoch
            try:
                if not last:
                    candles = self._await_reads(task, request())[0]
                else:
                    candles = self._io(self.feed.candles, task["symbol"], interval, last, latest_expected, request)
            except (ExchangeError, ValueError) as exc:
                raise MarketUnavailable(f"等待收盘 K 线 · {exc}") from exc
            if self.draining.is_set() or epoch != (self._controls.get(task["id"]), self._account_epoch):
                raise ControlChanged()
            candidate = self._advance_candles(engine, candles, current, entry_after, ttl)
        if candidate:
            intent, source = candidate
            expiry = intent.close_ms + ttl
            if expiry > self.clock():
                task["signal"] = {**asdict(intent), "expiry_ms": expiry, "status": "waiting",
                                  "config": copy.deepcopy(task["config"]), "attempt": 0,
                                  "detected_ms": self.clock(), "candle_source": source}
        if last != engine.last_close_ms:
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
            self._recovery.discard(task["id"], "marks")
            task["signal"] = None
            self._save(task, ("rejected" if rejected else "signal_closed", why,
                              {"signal_time_ms": signal["close_ms"], "side": signal["side"]}, rejected))

    def _round_reached_exit(self, signal, mark, history):
        low = min(decimal(signal["stop"]), decimal(signal["target"]))
        high = max(decimal(signal["stop"]), decimal(signal["target"]))
        return (mark is not None and not low < mark < high) or any(
            decimal(row[3]) <= low or decimal(row[2]) >= high for row in history)

    def _check_exit(self, task, signal, mark, history):
        if (self.feed.exit_hit(task["id"], signal)
                or self._round_reached_exit(signal, mark, history)):
            self._discard_signal(task, "本轮已触及原止盈或止损，信号结束")
            return True
        return False

    def _recover_marks(self, task, signal, cursor, end):
        # Only closed minutes go to the recovery pool. Always read the last,
        # still changing minute in the admission round before any submission.
        key = ("marks", signal["close_ms"], signal["stop"], signal["target"], cursor)
        def fetch(exchange, symbol, evidence):
            rows = checked_marks(exchange, symbol, evidence, end)
            return rows, evidence.get(MARK_CURSOR_KEY, cursor)

        future = self._recovery.poll(task["id"], key, fetch, self.exchange, task["symbol"], dict(signal))
        if future is None:
            if task.get("message") != "正在补齐标记价格历史":
                self._state(task, "recovering", "正在补齐标记价格历史")
            return False
        try:
            history, checked = future.result()
        except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
            raise MarketUnavailable(f"标记价格待核验 · {exc}") from exc
        if self._check_exit(task, signal, None, history):
            return False
        signal[MARK_CURSOR_KEY] = checked
        self._save(task)
        return checked >= end

    def _entry_reads(self, task, hedge, audit):
        symbol = task["symbol"]
        config = self._hot_reads.submit(self.exchange.symbol_config, symbol)
        brackets = self._preparation.get(symbol, self.clock(), "brackets")
        if brackets is None:
            brackets = self._hot_reads.submit(self.exchange.brackets, symbol)
        sides = None
        if hedge or not audit:
            sides = [self._hot_reads.submit(fn, symbol) for fn in (
                self.exchange.positions if hedge else self.exchange.position,
                self.exchange.open_orders, self.exchange.open_algos)]
        return config, brackets, sides

    def _consider_entry(self, task, signal, filters, reads, audit, ready, *, hedge, background):
        now = self.clock()
        timings = {"attempt_ms": now, "signal_ms": signal.get("detected_ms"),
                   "candle_source": signal.get("candle_source")}
        if now >= signal["expiry_ms"]:
            self._discard_signal(task, "开仓信号已过期")
            return
        symbol = task["symbol"]
        state = self.feed.monitor(task["id"], symbol, signal)
        if state == "hit":
            self._discard_signal(task, "本轮已触及原止盈或止损，信号结束")
            return
        # An expired IOC produces its own order update. Reconcile it promptly,
        # but do not turn that notification into a tight resubmission loop.
        if reads.pushed and 0 <= now - signal.get("last_submit_ms", -POLL_MS) < POLL_MS:
            return
        since = signal["close_ms"]
        if not self._startup_reconciliation and 0 <= now - since < 1000 and not self.feed.mark(symbol, since):
            epoch = self._controls.get(task["id"]), self._account_epoch
            self._io(self.feed.await_first_mark, symbol, since)
            if (self.draining.is_set() or epoch != (self._controls.get(task["id"]), self._account_epoch)
                    or task.get("signal") is not signal):
                raise ControlChanged()
            now = self.clock()
        minute = now // MINUTE_MS * MINUTE_MS
        cursor = mark_cursor(signal, now)
        if background and minute - cursor >= 2 * MINUTE_MS:
            if not self._recover_marks(task, signal, cursor, minute):
                return
            cursor = mark_cursor(signal, now)
        mark_data = self.feed.mark(symbol, since)
        book = self.feed.book(symbol, since)
        ws_mark, ws_book = mark_data is not None, book is not None
        first = "first_book_ms" not in signal
        boundary = entry_boundary(signal)
        long = signal["side"] == "long"
        best = decimal(book["asks" if long else "bids"][0][0]) if ws_book else None
        favorable = ws_book and (best <= boundary if long else best >= boundary)
        online = ws_book and ws_mark and not self._startup_reconciliation
        waiting = (online and not first and not favorable and state == "live"
                   and task["status"] == "waiting" and self.connected)
        # Never enter from the cheap waiting path. If the quote moves during the
        # read, wake for another round that includes the unfinished minute.
        evidence = dict(signal)
        # Closed minutes still require REST. Replace only the current partial
        # minute when every second is present, including ticks before monitor().
        window = self.feed.mark_window(symbol) if online and since <= minute else None
        if window and window[0] != minute:
            window = None
        end = minute if waiting or window else now
        history_read = None
        if not (waiting or window) or cursor < end:
            history_read = self._hot_reads.submit(checked_marks, self.exchange, symbol, evidence, end)
        if not ws_mark:
            mark_read = self._hot_reads.submit(self.exchange.mark, symbol)
        if not self._startup_reconciliation and not ws_book:
            quote = self._hot_reads.submit(self.exchange.book, symbol)
        private = None
        if online and favorable:
            # Read-only speculation. The entry gate below verifies each result,
            # the history and a fresh quote before reserving any account funds.
            reads.request_risk(self._refresh, self.clock(), self._exposed(self.tasks.values()))
            private_started = self.clock()
            private = self._entry_reads(task, hedge, audit)
        try:
            history = self._await_reads(task, history_read)[0] if history_read is not None else []
            if ws_mark:
                mark_data = self.feed.mark(symbol, since)
                ws_mark = mark_data is not None
                if not ws_mark:
                    mark_data = self._read(task, self.exchange.mark, symbol)
            else:
                mark_data, = self._await_reads(task, mark_read)
            if abs(self.clock() - int(mark_data["time"])) > 10_000:
                raise ValueError("币安标记价延迟")
            mark = decimal(mark_data["markPrice"])
        except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
            raise MarketUnavailable(f"标记价格待核验 · {exc}") from exc
        timings.update(mark_checked_ms=self.clock(), mark_source="WS" if window else "REST")
        if window:
            history = [*history, [minute, None, window[1], window[2]]]
        if self._check_exit(task, signal, mark, history):
            return
        if signal.get(MARK_CURSOR_KEY) != evidence.get(MARK_CURSOR_KEY):
            signal[MARK_CURSOR_KEY] = evidence.get(MARK_CURSOR_KEY)
            self._save(task)
        account, = self._await_reads(task, ready)
        if account is None:
            self._state(task, "recovering", "账户对账未完成")
            return
        if self._startup_reconciliation or self.draining.is_set():
            return
        if waiting:
            self.feed.watch(task["id"], symbol, signal, best)
            return
        try:
            if ws_book:
                book = self.feed.book(symbol, since)
                ws_book = book is not None
                if not ws_book:
                    book = self._read(task, self.exchange.book, symbol)
            else:
                book, = self._await_reads(task, quote)
            stamp = int(book.get("T", book.get("E")))
            if abs(self.clock() - stamp) > 5_000:
                raise ValueError("盘口数据延迟")
        except (ExchangeError, TypeError, ValueError) as exc:
            raise MarketUnavailable(f"盘口待核验 · {exc}") from exc

        rows = book["asks" if signal["side"] == "long" else "bids"]
        if not rows:
            raise MarketUnavailable("币安盘口没有报价")
        best = decimal(rows[0][0])
        acceptable = best <= boundary if long else best >= boundary
        timings.update(book_checked_ms=self.clock(), book_source="WS" if ws_book else "REST")
        parallel_check = private is not None
        sizing = None
        if acceptable:
            if private is None:
                private_started = self.clock()
                private = self._entry_reads(task, hedge, audit)
            account = self._entry_account(task, reads, hedge)
            limits = self.settings["limits"]
            if not account["daily_pnl_complete"] or account["daily_pnl"] <= -limits["daily_loss"]:
                self._discard_signal(task, "触及账户日亏损上限或损益待核对", rejected=True)
                return
            sizing = self._size_order(task, signal, filters, book, account, limits)
        if "first_book_ms" not in signal:
            signal["first_book_ms"] = timings["book_checked_ms"]
            delay = signal["first_book_ms"] - signal["close_ms"]
            source = "WS" if ws_book else "REST"
            parallel = " · 并行核验" if parallel_check else ""
            reference = decimal(signal["reference"])
            deviation = (best - reference) * (10_000 if long else -10_000) / reference
            self._save(task, ("entry_quote", f"首次盘口判断 · {source}{parallel} · 收盘后 {delay / 1000:.3f} 秒",
                              {"signal_time_ms": signal["close_ms"], "elapsed_ms": delay,
                               "entry_reference": str(reference), "best_price": str(best),
                               "adverse_bps": float(deviation), "side": signal["side"],
                               "entry_tolerance_bps": signal["config"].get("entry_tolerance_bps", 0),
                               "price_ok": acceptable,
                               "parallel_entry": parallel_check, "timing": timings,
                               "book_source": source, "candle_source": signal.get("candle_source"),
                               "price_and_depth_ok": sizing is not None}, False))
        if sizing is None:
            best = decimal(book["asks" if signal["side"] == "long" else "bids"][0][0])
            self.feed.watch(task["id"], symbol, signal, best)
            self._state(task, "waiting", "等待盘口价格和深度满足开仓限制")
            return

        # Account-specific settings may change on Binance after prefetch.
        config_read, brackets, sides = private
        position_side = signal["side"].upper() if hedge else "BOTH"
        if not hedge and not audit:
            position, orders, algos = self._await_reads(task, *sides)
            if decimal(position["positionAmt"]) or orders or algos:
                self._block(task, "币安存在未归属的仓位或委托")
                return
        other_notional, symbol_occupied = self._check_hedge_entry(task, signal, position_side, sides) if hedge else (Decimal(0), False)
        config = self._symbol_config(task, self._await_reads(task, config_read)[0])
        if config is None:
            return
        if isinstance(brackets, Future):
            brackets, = self._await_reads(task, brackets)
        timings.update(risk_checked_ms=self.clock(), risk_source=reads.risk_source,
                       first_book_ms=signal["first_book_ms"])

        # Admission, sizing and durable reservation are one critical section.
        # Never wait for a free submission slot while holding the state lock.
        epoch = self._account_epoch
        with self._outside_lock():
            self._entries.acquire()
        try:
            now = self.clock()
            if (self.draining.is_set() or self._execution_health()["stalled"]
                    or self.settings.get("paused") or self._startup_reconciliation
                    or epoch != self._account_epoch or reads.revision != self._refresh.revision
                    or self.user_feed.pending()
                    or task["control"] != "running" or task.get("signal") is not signal
                    or task.get("order") or task.get("trade") or now >= signal["expiry_ms"]):
                return
            # Newer push data may have arrived during the private risk checks.
            # Do not use an invalidated or stale streamed quote for submission.
            if ws_book:
                book = self.feed.book(symbol, since)
                if book is None:
                    self._state(task, "waiting", "等待刷新盘口数据")
                    return
                stamp = book["T"]
            if self.feed.exit_hit(task["id"], signal):
                self._discard_signal(task, "本轮已触及原止盈或止损，信号结束")
                return
            if ws_mark:
                mark_data = self.feed.mark(symbol, since)
                if (mark_data is None or self.feed.exit_gap(task["id"], signal)
                        or window and (self.feed.mark_window(symbol) or (None,))[0] != minute):
                    self._state(task, "waiting", "等待刷新标记价")
                    return
                if self._round_reached_exit(signal, decimal(mark_data["markPrice"]), []):
                    self._discard_signal(task, "本轮已触及原止盈或止损，信号结束")
                    return
            # Audit reads made before this attempt also bound its age in one-way mode.
            started = min(reads.risk_started, private_started, reads.started if audit and not hedge else now)
            deadline = min(started + ENTRY_SNAPSHOT_MS, reads.risk_deadline or signal["expiry_ms"],
                           stamp + (BOOK_MS if ws_book else 5_000),
                           int(mark_data["time"]) + (MARK_MS if ws_mark else 10_000), signal["expiry_ms"] - 1)
            if (not signal["close_ms"] <= now <= deadline or not started <= now
                    or datetime.fromtimestamp(started / 1000, BEIJING).date()
                    != datetime.fromtimestamp(now / 1000, BEIJING).date()):
                self._state(task, "waiting", "等待刷新账户与盘口数据",
                            data={"signal_time_ms": signal["close_ms"], "timing": timings,
                                  "deadline_ms": deadline, "account_age_ms": now - started,
                                  "book_age_ms": now - stamp, "mark_age_ms": now - int(mark_data["time"])})
                return
            limits = self.settings["limits"]
            if account["daily_pnl"] <= -limits["daily_loss"]:
                raise EntryRejected("触及账户日亏损上限")
            sizing = self._size_order(task, signal, filters, book, account, limits)
            if sizing is None:
                best = decimal(book["asks" if signal["side"] == "long" else "bids"][0][0])
                self.feed.watch(task["id"], symbol, signal, best)
                self._state(task, "waiting", "盘口已变化，等待价格和深度满足开仓限制")
                return
            quantity, price, budget = sizing
            leverage = signal["config"]["leverage"]
            if int(config["leverage"]) != leverage:
                if symbol_occupied:
                    raise EntryRejected("合约已有仓位或委托，暂不能调整共用杠杆")
                self._preparation.invalidate(symbol)
                self._io(self.exchange.change_leverage, symbol, leverage)
                config = self._read(task, self.exchange.symbol_config, symbol)
                if int(config["leverage"]) != leverage:
                    self._block(task, "币安杠杆回读与配置不一致")
                return
            worst_price = max(decimal(book["bids"][0][0]), price) if signal["side"] == "short" else price
            cross_stress = self._check_liquidation(signal, worst_price, quantity, config, other_notional,
                                                   account, brackets)
            with self._managing_orders(task):
                self._submit_entry(task, signal, quantity, price, budget, position_side, deadline, cross_stress,
                                   ws_mark, window_minute=minute if window else None, timings=timings)
        finally:
            self._entries.release()

    def _check_hedge_entry(self, task, signal, position_side, sides):
        others = self._same_symbol_tasks(task)
        if any(self._owned_position_side(other) in {position_side, "BOTH"} for other in others):
            raise EntryRejected("同一合约的该方向已有任务管理")
        if any(other["config"]["leverage"] != signal["config"]["leverage"] for other in others):
            raise EntryRejected("同一合约的多空仓位共用杠杆，请统一任务配置")
        if any(margin_settings(other["config"]) != margin_settings(signal["config"]) for other in others):
            raise EntryRejected("同一合约的多空任务须使用相同保证金设置")

        positions, orders, algos = self._await_reads(task, *sides)
        if set(positions) - HEDGE_SIDES:
            raise ValueError("币安持仓与已确认的双向模式不一致")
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

    def _symbol_config(self, task, config=None):
        if config is None:
            config = self._read(task, self.exchange.symbol_config, task["symbol"])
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
        boundary = entry_boundary(signal)
        if (long and best > boundary) or (not long and best < boundary):
            return None
        config = signal["config"]
        price_filter, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
        step = decimal(price_filter["tickSize"])
        slippage = decimal(config["slippage_bps"]) / 10000
        # Both bounds apply independently. Never add slippage to the signal bound.
        limit = min(boundary, best * (1 + slippage)) if long else max(boundary, best * (1 - slippage))
        limit = rounded(limit, step, ROUND_FLOOR if long else ROUND_CEILING)
        if (long and limit < best) or (not long and limit > best):
            return None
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
        if budget / config["leverage"] + reserve_margin + (budget + reserve) * Decimal("0.001") > decimal(balance["available"]):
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

    def _check_liquidation(self, signal, price, quantity, config, other_notional, account, raw):
        notional = price * quantity + other_notional
        if notional > decimal(config["maxNotionalValue"]):
            raise EntryRejected("超过币安当前杠杆的名义金额")
        cross = config["marginType"] == "CROSSED"
        stop = decimal(signal["stop"])
        buffer = price * Decimal("0.005")
        stress_price = max(Decimal(0), stop - buffer) if signal["side"] == "long" else stop + buffer
        if cross:
            notional = max(notional, stress_price * quantity + other_notional)
        bracket = next((item for item in raw["brackets"] if decimal(item["notionalCap"]) >= notional), None)
        if bracket is None:
            raise ValueError("无法核对维持保证金档位")
        mmr = decimal(bracket["maintMarginRatio"])
        if cross:
            cross_balance = account["cross"]
            new_loss = quantity * (abs(price - stress_price) + (price + stress_price) * Decimal("0.001"))
            stress = new_loss + mmr * stress_price * quantity
            # Two simultaneous entries cannot both spend the same cross buffer.
            # Once a fill appears in the exchange snapshot its margin is accounted for.
            reserved = Decimal(0)
            for other in self.tasks.values():
                exposure = other.get("order") or other.get("trade")
                if exposure and exposure.get("cross_stress"):
                    key = (other["symbol"], exposure.get("position_side", "BOTH"))
                    if other.get("order") or not self.account_positions.get(key):
                        reserved += decimal(exposure["cross_stress"])
            if decimal(cross_balance["equity"]) <= decimal(cross_balance["maintenance"]) + stress + reserved:
                raise EntryRejected("按止损压力估算，全仓账户保证金缓冲不足")
            return str(stress)
        margin_ratio = Decimal(1) / signal["config"]["leverage"] - Decimal("0.002")
        if signal["side"] == "long":
            liquidation = price * (1 - margin_ratio) / (1 - mmr)
            safe = stop - liquidation >= buffer
        else:
            liquidation = price * (1 + margin_ratio) / (1 + mmr)
            safe = liquidation - stop >= buffer
        if not safe:
            raise EntryRejected("原止损与估算强平价间的缓冲不足")

    def _release_unfilled(self, task):
        order = task["order"]
        task["order"] = None
        if (order.get("cancel_reentry") or task["control"] != "running" or self.settings.get("paused")
                or not task.get("signal") or self.clock() >= task["signal"]["expiry_ms"]):
            task["signal"] = None
            self._save(task)
            return False
        return True

    def _submit_entry(self, task, signal, quantity, price, budget, position_side, deadline, cross_stress, ws_mark,
                      *, window_minute=None, timings=None):
        if self.draining.is_set():
            return
        side = "BUY" if signal["side"] == "long" else "SELL"
        signal["attempt"] += 1
        client_id = "qe" + uuid.uuid4().hex
        task["order"] = {"id": client_id, "budget": str(budget), "position_side": position_side,
                         "target_working_type": TARGET_WORKING_TYPE,
                         "margin": str(budget / signal["config"]["leverage"]), "sent_ms": self.clock()}
        if cross_stress:
            task["order"]["cross_stress"] = cross_stress
        # SQLite commit precedes sending. An unknown result retains the reservation.
        self._save(task)
        limits = self.settings["limits"]
        client = self.exchange
        request = task["order"]
        request["timing"] = dict(timings or {}, reserved_ms=self.clock())
        revision = self._refresh.revision
        transport_epoch = self._transport_epoch

        def before_send():
            with self.lock:
                now = self.clock()
                if (self.draining.is_set() or self._execution_health()["stalled"]
                        or self._budget.snapshot()["generation"] != self._limit_generation
                        or task["control"] != "running" or self.settings.get("paused")
                        or request.get("cancel_reentry") or client is not self.exchange
                        or not self._mode_matches() or self._mode_change
                        or self.settings.get("entry_auth_blocked") or transport_epoch != self._transport_epoch
                        or revision != self._refresh.revision or self.user_feed.pending()
                        or (price > entry_boundary(signal) if side == "BUY" else price < entry_boundary(signal))
                        or self.feed.exit_hit(task["id"], signal)
                        or (ws_mark and self.feed.exit_gap(task["id"], signal))
                        or (window_minute is not None and
                            (self.feed.mark_window(task["symbol"]) or (None,))[0] != window_minute)
                        or self.settings["limits"] is not limits or not request["sent_ms"] <= now <= deadline):
                    return False
                request["sent_ms"] = now
                channel = "WS" if getattr(client, "sending_via", None) == "WS" else "REST"
                request["timing"].update(submit_ms=now, transport=channel)
                signal["last_submit_ms"] = now
                delay = now - signal["close_ms"]
                details = {
                    "signal_time_ms": signal["close_ms"], "elapsed_ms": delay, "timing": request["timing"],
                    "client_id": client_id, "attempt": signal["attempt"], "limit_price": str(price),
                    "entry_reference": str(signal["reference"]),
                    "entry_tolerance_bps": signal["config"].get("entry_tolerance_bps", 0),
                    "slippage_bps": signal["config"]["slippage_bps"],
                }
                self._save(task, ("entry_submit", f"发起限价开仓请求 · 收盘后 {delay / 1000:.3f} 秒", details, False))
                return True

        try:
            options = self._position_side_args(position_side)
            if isinstance(client, BinanceExecution):
                options["before_send"] = before_send
            elif not before_send():
                raise ExchangeRequestCancelled()
            order = self._io(client.ioc, task["symbol"], side, quantity, price, client_id, **options)
        except ExchangeRequestCancelled:
            signal["attempt"] -= 1
            if self._release_unfilled(task):
                self._save(task)
            return
        except ExchangeError as exc:
            self._preparation.invalidate(task["symbol"])
            if (client is self.exchange and self._subscribe
                    and client.order_status()["state"] == "auth_failed"):
                self._setting("entry_auth_blocked", True)
                self._sync_transport()
                self._set_api_status(self.environment, "unavailable", "开仓认证失败，请重新验证 API")
            if exc.code == -4061:
                self.position_mode_checked_ms = None
            if exc.uncertain:
                self._state(task, "recovering", "提交结果待核对，暂停开仓", "order_uncertain", notify=True)
            else:
                task["order"] = None
                self._discard_signal(task, str(exc), rejected=True)
            return
        request["timing"]["response_ms"] = self.clock()
        self._record_order(task, order)
        if task.get("order") and not task.get("trade"):
            # The immediate result can omit fill fields while the order query includes them.
            confirmed = self._order_read(self.exchange.query_order, task["symbol"], client_id)
            if confirmed is not None:
                self._record_order(task, confirmed)

    def _reconcile_entry(self, task, amount, orders):
        order = self._order_read(self.exchange.query_order, task["symbol"], task["order"]["id"])
        if order is None:
            if amount or orders:
                self._block(task, "开仓请求结果不明，发现未确认的持仓或委托")
            else:
                if self.clock() - task["order"]["sent_ms"] >= PROTECTION_TIMEOUT_MS:
                    self._block(task, "开仓请求结果仍未确认，请在币安核对委托")
                else:
                    self._state(task, "recovering", "开仓请求结果待核对")
            return
        if task["order"].get("timing"):
            task["order"]["timing"]["reconciled_ms"] = self.clock()
        self._record_order(task, order)

    def _record_order(self, task, order):
        timing = task["order"].get("timing")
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
                    "target_working_type": target_working_type(task["order"]),
                    "protection_deadline": self.clock() + PROTECTION_TIMEOUT_MS,
                    "stop_id": "qs" + identifier[2:], "target_id": "qt" + identifier[2:], "leverage": signal["config"]["leverage"],
                    "entry_order_id": order["orderId"],
                }
                if task["order"].get("cross_stress"):
                    trade["cross_stress"] = task["order"]["cross_stress"]
                task["trade"] = trade
            if decimal(task["trade"].get("exact_quantity", 0)) != quantity:
                self._refresh.invalidate()
            task["trade"].update(quantity=float(quantity), exact_quantity=str(quantity), entry_fill=float(entry))
            trade = task["trade"]
            if order["status"] in TERMINAL:
                task["order"] = None
                task["signal"] = None
            initial_fill = not trade.get("entry_notified")
            trade["entry_notified"] = True
            entry_data = opening_notice_details(trade) if initial_fill else None
            if entry_data is not None and timing:
                entry_data.update(timing=dict(timing, fill_ms=trade["entry_time_ms"]), signal_time_ms=signal["close_ms"])
            self._state(task, "protecting", "开仓已成交，确认止盈止损", "entry_filled" if initial_fill else None,
                        entry_data, initial_fill)
            position = self._order_read(self.exchange.position, task["symbol"], **self._position_side_args(position_side))
            amount = decimal(position["positionAmt"])
            if amount and (amount > 0) == (trade["side"] == "long") and abs(amount) <= quantity:
                confirmed = self._ensure_protection(task, task["trade"], [])
                if confirmed and all(k in position for k in ("entryPrice", "markPrice", "liquidationPrice", "unRealizedProfit")):
                    self._position_view(task, position, confirmed)
        elif order["status"] in TERMINAL and self._release_unfilled(task):
            self._state(task, "waiting", "开仓限价单未成交，等待下一次报价",
                        data={"signal_time_ms": task["signal"]["close_ms"], "timing": timing} if timing else None)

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
        expected = protection_working_type(trade, kind)
        return (kind in ("STOP_MARKET", "TAKE_PROFIT_MARKET") and expected in ("MARK_PRICE", "CONTRACT_PRICE")
                and row.get("positionSide", "BOTH") == position_side
                and row.get("side") == expected_side and row.get("orderType", row.get("type")) == kind
                and row.get("workingType") == expected and str(row.get("closePosition")).lower() == "true"
                and decimal(row.get("triggerPrice", 0)) == decimal(price))

    def _ensure_protection(self, task, trade, algos):
        if task["control"] == "takeover":
            return
        # Historical confirmation IDs also prevent duplicate submissions. Keep
        # current alert eligibility separate when either order stops matching.
        was_active = trade.get("protection_pair_active")
        trade["protection_pair_active"] = False
        symbol = task["symbol"]
        close_side = "SELL" if trade["side"] == "long" else "BUY"
        active = {row["clientAlgoId"]: row for row in algos}
        already_confirmed = trade.get("stop_id_confirmed") and trade.get("target_id_confirmed")
        for id_field, price_field, kind in (("stop_id", "stop", "STOP_MARKET"),
                                            ("target_id", "target", "TAKE_PROFIT_MARKET")):
            client_id = trade[id_field]
            try:
                existing = active.get(client_id) or self._order_read(self.exchange.query_algo, symbol, client_id)
                submission = id_field + "_submitted"
                if existing is None and not trade.get(id_field + "_confirmed") and not trade.get(submission):
                    trade[submission] = True
                    self._save(task)
                    try:
                        existing = self._io(self.exchange.protect,
                            symbol, close_side, None, decimal(trade[price_field]), kind, client_id,
                            working_type=protection_working_type(trade, kind),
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
                active[client_id] = existing
                if not trade.get(id_field + "_confirmed"):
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
        # _position_view already committed the fresh position and pair. Keep
        # checking both orders every audit, without two more FULL commits.
        if (already_confirmed and was_active and task["status"] == task["control"]
                and task.get("message") == message):
            return list(active.values())
        details = opening_notice_details(trade) if not already_confirmed else None
        if task["control"] not in FINISHING_TASKS:
            self._state(task, task["control"], message, None if already_confirmed else "protection_confirmed",
                        details, not already_confirmed)
        elif not already_confirmed:
            self._save(task, ("protection_confirmed", message, details, True))
        return list(active.values())

    def _manage_position(self, task, position, orders, algos):
        trade = task["trade"]
        amount = decimal(position["positionAmt"])
        symbol = task["symbol"]
        self._position_view(task, position, algos)
        if task.get("order"):
            order = self._order_read(self.exchange.query_order, symbol, task["order"]["id"])
            if order is None or order["status"] not in TERMINAL:
                if amount:
                    self._ensure_protection(task, trade, algos)
                    if self.clock() >= trade["protection_deadline"] and not trade.get("stop_id_confirmed"):
                        self._block(task, "开仓委托未确认终态，持仓缺少止损，请核对币安", "protection_missing")
                return True
            self._record_order(task, order)
            return True
        if trade.get("emergency_id"):
            emergency = self._order_read(self.exchange.query_order, symbol, trade["emergency_id"])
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
                    self._io(self.exchange.cancel_algo, symbol, algo["clientAlgoId"])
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
                existing = self._order_read(self.exchange.query_algo, symbol, trade[field])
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
            self._io(self.exchange.reduce_market,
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
        order = self._order_read(self.exchange.query_order, symbol, attempt["id"])
        if order is None or order["status"] not in TERMINAL:
            if self.clock() - attempt["sent_ms"] >= PROTECTION_TIMEOUT_MS:
                self._block(task, "平仓委托仍待确认，请核对币安委托", "close_uncertain")
            return
        position_side = trade.get("position_side", "BOTH")
        if order.get("positionSide", "BOTH") != position_side:
            self._block(task, "平仓委托方向与任务持仓不一致，请核对币安", "close_uncertain")
            return
        position = self._order_read(self.exchange.position, symbol, **self._position_side_args(position_side))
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
        amount = decimal(self._order_read(self.exchange.position, task["symbol"], **side_args)["positionAmt"])
        if not amount or (amount > 0) != (trade["side"] == "long") or abs(amount) > decimal(trade["exact_quantity"]):
            return
        client_id = "qx" + uuid.uuid4().hex
        trade["emergency_id"] = client_id
        self._block(task, "止损异常，尝试应急减仓", "protection_failed")
        try:
            self._io(self.exchange.reduce_market, task["symbol"], "SELL" if amount > 0 else "BUY", abs(amount), client_id, **side_args)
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
        rows = self._order_read(self.exchange.trades, task["symbol"], max(0, trade["signal_time_ms"] - 1))
        positions, exits = trade_fills(trade, rows)
        quantity = sum((decimal(row["qty"]) for row in exits), Decimal(0))
        entered = sum((decimal(row["qty"]) for row in positions), Decimal(0))
        if not positions or quantity != decimal(trade["exact_quantity"]) or entered != quantity:
            self._state(task, "recovering", "空仓，等待实际成交明细对账")
            return
        exit_stamp = max(int(row["time"]) for row in exits)
        income = self._order_read(self.exchange.income, min(int(row["time"]) for row in positions))
        amounts = self._order_read(close_amounts, self.exchange, task["symbol"], dict(trade, exit_time_ms=exit_stamp),
                           positions, exits, income)
        trade.update(status="closed", exit_time_ms=exit_stamp,
                     exit_fill=float(sum((decimal(row["price"]) * decimal(row["qty"]) for row in exits), Decimal(0)) / quantity),
                     **amounts)
        self._refresh.invalidate()
        task["trades"].append(trade)
        task["trade"] = None
        task["order"] = None
        task["signal"] = None
        task["entry_after_ms"] = self.clock()
        close_data = {key: trade[key] for key in ("side", "quantity", "exact_quantity", "entry_fill", "exit_fill",
                                                 "entry_time_ms", "exit_time_ms")}
        close_data.update(amounts, trade_id=trade["id"])
        self._state(task, task["control"], "平仓成交已核对", "closed", close_data, notify=True)
        if task["control"] in FINISHING_TASKS:
            self._complete_stop(task)

    def _position_view(self, task, position, algos):
        amount = decimal(position["positionAmt"])
        trade = task.get("trade") or {}
        if not amount and not trade and task.get("position") is None:
            return
        previous = task.get("position") or {}
        if previous and decimal(previous["quantity"]) != abs(amount):
            self._refresh.invalidate()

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
            "checked_ms": self.clock(),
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

    def _pending_notice(self):
        # A missing destination must not block the other group or redirect its
        # messages. Pending rows keep their original type through retries.
        trades = self._wecom_routes.get("trades", self.wecom_webhook)
        alerts = self._wecom_routes.get("alerts", self.wecom_webhook)
        if not trades and not alerts:
            return None, None
        query = "SELECT * FROM events WHERE delivery='pending' AND retry_ms<=?"
        args = [self.clock()]
        if not trades or not alerts:
            membership = "IN" if trades else "NOT IN"
            query += f" AND type {membership} ({','.join('?' for _ in TRADE_NOTICES)})"
            args.extend(TRADE_NOTICES)
        row = self.db.execute(query + " ORDER BY id LIMIT 1", args).fetchone()
        return row, trades if row and row["type"] in TRADE_NOTICES else alerts

    def _deliver(self):
        while not self.draining.is_set():
            with self.lock:
                if self.draining.is_set():
                    return
                row, webhook = self._pending_notice()
                task = self.tasks.get(row["task_id"]) if row else None
                task_view = {key: task[key] for key in ("name", "symbol", "interval")} if task else {}
                exchange = self.exchange
            if not row:
                self.draining.wait(2)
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
