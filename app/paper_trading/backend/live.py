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
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, DecimalException
from pathlib import Path

from .binance_execution import BinanceExecution, ExchangeError
from .engine import KELTNER_STRATEGY_ID
from .live_credentials import CredentialVault
from .live_signals import LiveSignals
from .service import now_ms, numeric_candle
from .wecom import send_message, validate_webhook, WeComError

BEIJING = timezone(timedelta(hours=8))
HOUR_MS = 3_600_000
PROTECTION_TIMEOUT_MS = 8_000
TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
RISK_FIELDS = {
    "margin": (0.01, 1_000_000),
    "leverage": (1, 5),
    "slippage_bps": (0, 500),
    "max_loss": (0.01, 1_000_000),
    "signal_ttl_seconds": (1, 3600),
}
LOGGER = logging.getLogger(__name__)
ENVIRONMENTS = ("demo", "production")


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
        self.closed = threading.Event()
        self.started = False
        self.worker = None
        self.notifier = None
        self.account = None
        self.connected = None
        self.heartbeat_ms = None
        self.series = {}
        self.contracts = {}
        self.wecom_webhook_path = runtime / f"wecom-webhook-{self.environment}"
        try:
            self.wecom_webhook = self.wecom_webhook_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            self.wecom_webhook = None
        self.db = sqlite3.connect(runtime / f"execution-{self.environment}.sqlite3", check_same_thread=False)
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
        self.settings = {row["key"]: json.loads(row["body"]) for row in self.db.execute("SELECT * FROM settings")}
        self.connection_message = ""
        self.api_connections = {}
        for environment in ENVIRONMENTS:
            try:
                credentials = self._load_credentials(environment)
                if environment == self.environment and credentials and exchange is None:
                    self._attach_exchange(credentials[0], BinanceExecution(*credentials, environment))
                self.api_connections[environment] = self._api_status(
                    environment, "unchecked" if credentials else "unconfigured",
                    "已保存，等待验证" if credentials else "请配置币安 API")
            except ValueError as exc:
                self.api_connections[environment] = self._api_status(environment, "unavailable", str(exc))
                if environment == self.environment:
                    self.connection_message = str(exc)
            if environment == self.environment and exchange is not None:
                self.api_connections[environment] = self._api_status(environment, "unchecked", "等待验证")

    def start(self):
        with self.lock:
            self.started = True
            self._start_workers()

    def _start_workers(self):
        if self.started and self.enabled and self.worker is None and not self.closed.is_set():
            self.worker = threading.Thread(target=self._run, name="binance-execution", daemon=True)
            self.worker.start()
            self.notifier = threading.Thread(target=self._deliver, name="execution-wecom", daemon=True)
            self.notifier.start()

    def heartbeat(self):
        return {"heartbeat_ms": self.heartbeat_ms, "configured": self.enabled, "environment": self.environment}

    def close(self):
        with self.lock:
            self.closed.set()
        for worker in (self.worker, self.notifier):
            if worker:
                worker.join()
        with self.lock:
            self.db.close()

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
        self.connection_message = ""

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
                client = BinanceExecution(*credentials, environment)
                with self.lock:
                    self._check_key_replacement(environment, credentials[0])
            else:
                try:
                    credentials = self._load_credentials(environment)
                except ValueError as exc:
                    return self._set_api_status(environment, "unavailable", str(exc))
                if credentials is None:
                    return self._set_api_status(environment, "unconfigured", "请配置币安 API")
                client = BinanceExecution(*credentials, environment)
            try:
                self._probe(client)
            except ExchangeError as exc:
                if save:
                    # A failing replacement leaves the saved connection status intact.
                    return self._api_status(environment, "unavailable", str(exc), checked=True)
                return self._set_api_status(environment, "unavailable", str(exc), checked=True)
            with self.lock:
                if self.closed.is_set():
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
        with self.lock:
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
        environment_label = "正式子账户" if self.environment == "production" else "合约测试"
        send_message(webhook, f"实盘交易提醒 · {environment_label}\n企业微信消息推送已连通。")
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
        self.db.execute(
            "INSERT INTO events(task_id,time_ms,type,message,data,delivery) VALUES (?,?,?,?,?,?)",
            (task_id, self.clock(), kind, message, json.dumps(data or {}, ensure_ascii=False),
             "pending" if notify else None))

    def _state(self, task, status, message, kind=None, data=None, notify=False):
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

    def _public(self, task):
        fields = ("id", "source_task_id", "name", "symbol", "interval", "status", "config", "position",
                  "signal", "message", "updated_ms", "strategy")
        membership = self.db.execute("SELECT folder_id FROM task_folder_memberships WHERE task_id=?",
                                     (task["id"],)).fetchone()
        return {**{key: copy.deepcopy(task.get(key)) for key in fields},
                "folder_id": membership["folder_id"] if membership else None}

    def snapshot(self):
        with self.lock:
            return {
                "environment": self.environment, "configured": self.exchange is not None, "enabled": self.enabled,
                "paused": self.settings.get("paused", False), "account": copy.deepcopy(self.account),
                "limits": self.settings.get("limits", {"max_notional": None, "daily_loss": None}),
                "connected": self.connected, "message": self.connection_message,
                "api_connection": copy.deepcopy(self.api_connections[self.environment]),
                "api_connections": copy.deepcopy(self.api_connections),
                "notifications": {"wecom_configured": bool(self.wecom_webhook)},
                "tasks": [self._public(task) for task in self.tasks.values()],
                "folders": [dict(row) for row in self.db.execute("SELECT id,name FROM task_folders ORDER BY rowid")],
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
        with self.lock:
            task = self._get(identifier)
            signal_engine = self.series.get(identifier)
            chart = signal_engine.chart() if signal_engine else {"candles": [], "indicators": []}
            events = self.db.execute("SELECT * FROM events WHERE task_id=? OR task_id IS NULL ORDER BY id DESC LIMIT 150",
                                     (identifier,))
            return {
                "task": self._public(task), "bars": chart["candles"], "indicators": chart["indicators"],
                "trades": copy.deepcopy(task["trades"] + ([task["trade"]] if task.get("trade") else [])),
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
        config = bounded_fields(payload, RISK_FIELDS)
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
            task["config"] = bounded_fields(payload, RISK_FIELDS, effective)
            self._save(task, ("config", "已保存开仓配置，下一个信号使用新参数", None, False))
            return self._public(task)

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
                if (action == "start" and previous != "draft") or (action == "resume" and previous == "draft"):
                    raise ValueError("当前状态不支持此操作")
                if previous == "running":
                    raise ValueError("任务正在运行")
                if any(other["id"] != identifier and other["symbol"] == task["symbol"]
                       and other["control"] != "draft" for other in self.tasks.values()):
                    raise ValueError("同一合约已经绑定一个实盘任务")
                task.update(control="running", entry_after_ms=self.clock(), recheck_takeover=previous == "takeover",
                            validated=False)
                self._state(task, "recovering", "等待币安核对")
            elif action in {"pause", "takeover"}:
                if previous == "draft":
                    raise ValueError("先启动任务")
                if previous == "takeover" and action == "pause":
                    raise ValueError("任务处于人工接管")
                task["control"] = "paused" if action == "pause" else "takeover"
                if not task.get("order"):
                    task["signal"] = None
                self._state(task, task["control"], "已暂停新开仓" if action == "pause" else "人工管理仓位及保护单")
            else:
                raise ValueError("不支持的实盘任务操作")
            return self._public(task)

    def _run(self):
        while not self.closed.is_set():
            try:
                self.tick()
                self.heartbeat_ms = self.clock()
            except Exception:
                LOGGER.exception("execution tick failed")
            self.closed.wait(3)

    def tick(self):
        with self.lock:
            if not self.enabled:
                return
            jobs = [task for task in self.tasks.values() if task["control"] != "draft"]
            if not jobs:
                return
            self._connection_supervised(jobs)

    def _connection_supervised(self, jobs):
        account_error = None
        try:
            account = self._account_snapshot()
        except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
            account_error = str(exc)
            account = None
            self.account = None
        task_errors = []
        for task in jobs:
            if self.closed.is_set():
                return
            try:
                self._tick_task(task, account)
            except (ExchangeError, ValueError, KeyError, DecimalException) as exc:
                task_errors.append(str(exc))
                if task["control"] == "running":
                    self._state(task, "recovering", "对账或行情中断，暂停开仓")
            except Exception:
                task_errors.append("程序处理异常")
                LOGGER.exception("execution task failed")
                if task["control"] == "running":
                    self._state(task, "recovering", "程序处理异常，暂停开仓")
        message = account_error or next(iter(task_errors), "")
        connected = not bool(message)
        if message:
            self.connection_message = message
        if connected != self.connected:
            with self.db:
                if not connected or self.connected is False:
                    self._journal(None, "connection", "交易连接已恢复并完成本轮对账" if connected else
                                  "交易连接异常，检查币安仓位与保护单", {"detail": message}, True)
            self.connected = connected
        if connected:
            self.connection_message = ""

    def _account_snapshot(self):
        account = self.exchange.account()
        day = datetime.fromtimestamp(self.clock() / 1000, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        income = self.exchange.income(int(day.timestamp() * 1000))
        relevant = [item for item in income if item["incomeType"] in {"REALIZED_PNL", "COMMISSION", "FUNDING_FEE"}]
        daily = sum((decimal(item["income"]) for item in relevant if item["asset"] == "USDT"), Decimal(0))
        unknown_fee = any(item["asset"] != "USDT" and decimal(item["income"]) for item in relevant)
        asset = next((item for item in account["assets"] if item["asset"] == "USDT"), None)
        if asset is None:
            raise ValueError("未查到 U 本位账户余额")
        notional = sum((abs(decimal(item["notional"])) for item in account["positions"]), Decimal(0))
        self.account = {
            "available": float(decimal(asset["availableBalance"])),
            "equity": float(decimal(asset["marginBalance"])),
            "notional": float(notional), "daily_pnl": float(daily), "daily_pnl_complete": not unknown_fee,
        }
        return self.account

    def _tick_task(self, task, account):
        symbol = task["symbol"]
        position = self.exchange.position(symbol)
        amount = decimal(position["positionAmt"])
        orders = self.exchange.open_orders(symbol)
        algos = self.exchange.open_algos(symbol)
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
                self._load_signals(task, self._filters(symbol), allow_entries=False)
                return
        self._position_view(task, position, algos)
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
        if self.closed.is_set():
            return
        if account is None:
            self._state(task, "recovering", "账户对账未完成")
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
                self._consider_entry(task, signal, filters)
            except EntryRejected as exc:
                self._discard_signal(task, str(exc), rejected=True)
        else:
            self._state(task, "running", "等待确认收盘信号")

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
                              {"signal_time_ms": signal["close_ms"]}, rejected))

    def _round_reached_exit(self, signal, mark, history):
        low = min(decimal(signal["stop"]), decimal(signal["target"]))
        high = max(decimal(signal["stop"]), decimal(signal["target"]))
        return not low < mark < high or any(decimal(row[3]) <= low or decimal(row[2]) >= high for row in history)

    def _consider_entry(self, task, signal, filters):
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
        limits = self.settings["limits"]
        account = self._account_snapshot()
        if not account["daily_pnl_complete"] or account["daily_pnl"] <= -limits["daily_loss"]:
            self._discard_signal(task, "触及账户日亏损上限或损益待核对", rejected=True)
            return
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
            self.exchange.change_leverage(symbol, leverage)
            config = self.exchange.symbol_config(symbol)
            if int(config["leverage"]) != leverage:
                self._block(task, "币安杠杆回读与配置不一致")
                return
            # Price may have moved while changing leverage. Refresh on the next cycle.
            return
        worst_price = max(decimal(book["bids"][0][0]), price) if signal["side"] == "short" else price
        self._check_liquidation(task, signal, worst_price, quantity, config)
        if self.clock() >= signal["expiry_ms"] or self.clock() - int(stamp) > 5_000:
            return
        self._submit_entry(task, signal, quantity, price, budget)

    def _symbol_config(self, task):
        config = self.exchange.symbol_config(task["symbol"])
        if self.exchange.position_mode() or config.get("marginType") != "ISOLATED" or str(config.get("isAutoAddMargin")).lower() != "false":
            self._block(task, "合约须为单向持仓、逐仓，且关闭自动追加保证金")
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
        budget = decimal(config["margin"]) * config["leverage"]
        if budget + reserve + decimal(account["notional"]) > decimal(limits["max_notional"]):
            raise EntryRejected("超过账户总敞口上限")
        if budget / config["leverage"] + reserve_margin + budget * Decimal("0.001") > decimal(account["available"]):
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

    def _check_liquidation(self, task, signal, price, quantity, config):
        notional = price * quantity
        if notional > decimal(config["maxNotionalValue"]):
            raise EntryRejected("超过币安当前杠杆的名义金额")
        raw = self.exchange.brackets(task["symbol"])
        bracket = next((item for item in raw["brackets"] if decimal(item["notionalCap"]) >= notional), None)
        if bracket is None:
            raise ValueError("无法核对维持保证金档位")
        mmr = decimal(bracket["maintMarginRatio"])
        margin_ratio = Decimal(1) / signal["config"]["leverage"] - Decimal("0.002")
        buffer = price * Decimal("0.005")
        stop = decimal(signal["stop"])
        if signal["side"] == "long":
            liquidation = price * (1 - margin_ratio) / (1 - mmr)
            safe = stop - liquidation >= buffer
        else:
            liquidation = price * (1 + margin_ratio) / (1 + mmr)
            safe = liquidation - stop >= buffer
        if not safe:
            raise EntryRejected("原止损与估算强平价间的缓冲不足")

    def _submit_entry(self, task, signal, quantity, price, budget):
        side = "BUY" if signal["side"] == "long" else "SELL"
        signal["attempt"] += 1
        client_id = "qe" + uuid.uuid4().hex
        task["order"] = {"id": client_id, "budget": str(budget),
                         "margin": str(budget / signal["config"]["leverage"]), "sent_ms": self.clock()}
        self._save(task)
        try:
            order = self.exchange.ioc(task["symbol"], side, quantity, price, client_id)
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
                    "entry_time_ms": int(order.get("updateTime") or self.clock()), "entry_reference": signal["reference"],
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
            entry_data = {key: trade[key] for key in ("side", "quantity", "entry_fill", "stop", "target", "leverage")}
            self._state(task, "protecting", "开仓已成交，确认止盈止损", "entry_filled" if initial_fill else None,
                        entry_data, initial_fill)
            amount = decimal(self.exchange.position(task["symbol"])["positionAmt"])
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
        notify = (task["status"], task["message"]) != ("blocked", reason)
        task["control"] = "blocked"
        self._state(task, "blocked", reason, kind if notify else None, notify=notify)

    @staticmethod
    def _algo_ids(algos):
        return {row["clientAlgoId"] for row in algos if row.get("algoStatus", "NEW") in {"NEW", "ACCEPTED"}}

    @staticmethod
    def _matching_protection(row, trade, kind, price):
        expected_side = "SELL" if trade["side"] == "long" else "BUY"
        return (row.get("side") == expected_side and row.get("orderType", row.get("type")) == kind
                and row.get("workingType") == "MARK_PRICE" and str(row.get("closePosition")).lower() == "true"
                and decimal(row.get("triggerPrice", 0)) == decimal(price))

    def _ensure_protection(self, task, trade, algos):
        if task["control"] == "takeover":
            return
        symbol = task["symbol"]
        close_side = "SELL" if trade["side"] == "long" else "BUY"
        active = {row["clientAlgoId"]: row for row in algos}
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
                        existing = self.exchange.protect(symbol, close_side, None, decimal(trade[price_field]), kind, client_id)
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
                self._save(task)
            except (ExchangeError, ValueError):
                if not trade.get("protection_alert"):
                    trade["protection_alert"] = True
                    self._state(task, "protecting", "保护单等待币安确认", "protection_failed", notify=True)
                if self.clock() >= trade["protection_deadline"] and not trade.get("stop_id_confirmed"):
                    self._emergency_exit(task)
                return
        self._state(task, "running" if task["control"] == "running" else task["control"],
                    "实际仓位和保护单已确认")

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
            if amount and (emergency is None or emergency["status"] not in TERMINAL):
                return True
            if amount and not trade.get("emergency_residual"):
                trade["emergency_residual"] = True
                self._save(task, ("residual", "应急减仓后仍有持仓，请到币安子账户处理",
                                  {"quantity": float(abs(amount))}, True))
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

    def _emergency_exit(self, task):
        trade = task["trade"]
        if trade.get("emergency_id") or task.get("order") or task["control"] == "takeover":
            return
        amount = decimal(self.exchange.position(task["symbol"])["positionAmt"])
        if not amount or (amount > 0) != (trade["side"] == "long") or abs(amount) > decimal(trade["exact_quantity"]):
            return
        client_id = "qx" + uuid.uuid4().hex
        trade["emergency_id"] = client_id
        self._block(task, "止损异常，尝试应急减仓", "protection_failed")
        try:
            self.exchange.reduce_market(task["symbol"], "SELL" if amount > 0 else "BUY", abs(amount), client_id)
        except ExchangeError as exc:
            if not exc.uncertain:
                trade.pop("emergency_id", None)
                trade["protection_deadline"] = self.clock() + PROTECTION_TIMEOUT_MS
            self._save(task, ("residual", "应急平仓委托异常，请核对币安仓位", {"detail": str(exc)}, True))

    def _record_close(self, task):
        trade = task["trade"]
        rows = self.exchange.trades(task["symbol"], max(0, trade["signal_time_ms"] - 1))
        positions = []
        exits = []
        for row in rows:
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
        complete = all(row["commissionAsset"] == "USDT" for row in fee_rows) and all(row["asset"] == "USDT" for row in funding)
        funding_sum = sum((decimal(row["income"]) for row in funding if row["asset"] == "USDT"), Decimal(0))
        trade.update(status="closed", exit_time_ms=exit_stamp,
                     exit_fill=float(sum((decimal(row["price"]) * decimal(row["qty"]) for row in exits), Decimal(0)) / quantity),
                     entry_fee=float(sum((decimal(row["commission"]) for row in positions if row["commissionAsset"] == "USDT"), Decimal(0))),
                     exit_fee=float(sum((decimal(row["commission"]) for row in exits if row["commissionAsset"] == "USDT"), Decimal(0))),
                     gross_pnl=float(pnl), funding=float(funding_sum), net_pnl=float(pnl - fees + funding_sum) if complete else None)
        task["trades"].append(trade)
        task["trade"] = None
        task["order"] = None
        task["signal"] = None
        task["entry_after_ms"] = self.clock()
        self._state(task, task["control"], "已核对实际平仓成交", "closed", {"net_pnl": trade["net_pnl"]})

    def _position_view(self, task, position, algos):
        amount = decimal(position["positionAmt"])
        trade = task.get("trade") or {}
        task["position"] = {
            "quantity": float(abs(amount)), "side": "long" if amount > 0 else "short",
            "entry_price": float(decimal(position["entryPrice"])), "mark_price": float(decimal(position["markPrice"])),
            "stop": trade.get("stop"), "target": trade.get("target"),
            "liquidation_price": float(decimal(position["liquidationPrice"])),
            "unrealized_pnl": float(decimal(position["unRealizedProfit"])),
            "protected": any(row["clientAlgoId"] == trade.get("stop_id") and
                             row.get("algoStatus") in {"NEW", "ACCEPTED"} and
                             self._matching_protection(row, trade, "STOP_MARKET", trade["stop"]) for row in algos),
        } if amount else None
        self._save(task)

    def _deliver(self):
        while not self.closed.is_set():
            with self.lock:
                row = self.db.execute(
                    "SELECT * FROM events WHERE delivery='pending' AND retry_ms<=? ORDER BY id LIMIT 1", (self.clock(),)
                ).fetchone()
                task = self.tasks.get(row["task_id"]) if row else None
                name = f'{task["name"]} · {task["symbol"]}' if task else "币安子账户"
                webhook = self.wecom_webhook
            if not row:
                self.closed.wait(2)
                continue
            if not webhook:
                self.closed.wait(10)
                continue
            details = json.loads(row["data"])
            labels = {"side": "方向", "quantity": "实际数量", "entry_fill": "成交均价", "stop": "止损",
                      "target": "止盈", "leverage": "杠杆", "detail": "原因"}
            lines = [f"{'实盘' if self.environment == 'production' else '合约测试'} · {row['message']}", name]
            lines.extend(f"{labels[key]} {value}" for key, value in details.items() if key in labels)
            try:
                send_message(webhook, "\n".join(lines)[:500])
            except WeComError:
                with self.lock, self.db:
                    self.db.execute("UPDATE events SET attempts=attempts+1,retry_ms=? WHERE id=?",
                                    (self.clock() + min(300, 2 ** min(8, row["attempts"] + 3)) * 1000, row["id"]))
            else:
                with self.lock, self.db:
                    self.db.execute("UPDATE events SET delivery='sent' WHERE id=?", (row["id"],))
