"""Binance USDⓈ-M Futures REST and optional signed WebSocket IOC submission."""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import re
import socket
import ssl
import threading
import time
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request

from . import request_limits
from .live_http import MAX_ERROR_BYTES, RestPool
from .live_trade_socket import NotSent, TradeSocket, Unconfirmed
from .market import (
    INTERVAL_MS, MarketDataError, _decimal, _integer, _symbol,
    parse_kline,
)


LOGGER = logging.getLogger(__name__)
TARGET_WORKING_TYPE = "CONTRACT_PRICE"
STOP_WORKING_TYPE = "MARK_PRICE"
_ORIGINS = {
    "demo": "https://demo-fapi.binance.com",
    "production": "https://fapi.binance.com",
}
_DEMO_BACKUP = "https://testnet.binancefuture.com"
_DEMO_PROBE_SECONDS = 300
_DEMO_TRANSPORT_ERRORS = {"connection_reset", "connection_refused", "timeout", "dns"}
_ACCOUNT_PATH = "/fapi/v3/account"
_USER_STREAM_PATH = "/fapi/v1/listenKey"
LISTEN_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,512}")
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_ONE_MINUTE = 60_000
_CLOCK_SHARE_SECONDS = 0.2
_CONTRACT_TTL_SECONDS = 30 * 60
_BRACKET_TTL_SECONDS = 15 * 60
# Invalid symbol, precision, leverage, price/quantity filters and minimum notional.
_CONTRACT_REJECTIONS = {
    -1111, -1121, -2027, -2028, -4002, -4004, -4005, -4013, -4014, -4023, -4028, -4029, -4030, -4164,
}
_SEVEN_DAYS = 7 * 86_400_000
_HISTORY_LIMIT = 1000
_UNKNOWN_RESULT_CODES = {-1000, -1001, -1006, -1007}
_EXCHANGE_ERRORS = {
    -1003: "请求超过币安频率限制",
    -1008: "币安系统繁忙",
    -1015: "订单提交过于频繁",
    -1021: "签名请求时间超出允许范围，请检查服务端时钟",
    -1022: "签名校验失败",
    -1111: "数量或价格精度不符合币安规则",
    -1125: "币安账户推送凭证已失效",
    -2010: "提交的订单被币安拒绝",
    -2011: "币安拒绝撤单",
    -2013: "币安未找到委托",
    -2014: "API Key 格式无效",
    -2015: "API Key、来源 IP 或账户权限未通过校验",
    -2019: "保证金不足",
    -2021: "条件委托在提交时已满足触发条件",
    -2022: "减仓委托被拒绝",
    -2027: "仓位超过当前杠杆档位的上限",
    -4028: "币安拒绝所选杠杆",
    -4061: "委托方向与持仓模式不一致",
    -4116: "客户端订单号重复",
    -4164: "委托名义金额低于合约下限",
    -4411: "币安要求当前账户签署 TradFi 永续合约协议",
    -5022: "订单未通过成交类型限制",
}


class ExchangeError(RuntimeError):
    """A rejected or unconfirmed Binance request."""

    def __init__(self, message, code=None, uncertain=False, *, diagnostics=None):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain
        self.diagnostics = diagnostics or {}


class ExchangeRequestCancelled(ExchangeError):
    """The client skipped the request before attempting to contact Binance."""

    def __init__(self):
        super().__init__("执行服务正在停止，未发送币安请求")


class _EntryRequestStop:
    def __init__(self, closed, draining):
        self.closed = closed
        self.draining = draining

    def is_set(self):
        return self.closed.is_set() or self.draining.is_set()

    def wait(self, timeout):
        # Budget waits are bounded. An entry wakes immediately as soon as
        # draining starts, and also checks for an independent final stop.
        return self.closed.is_set() or self.draining.wait(timeout) or self.closed.is_set()


class _DemoRoutes:
    """A single test account's REST route. Never hold the lock during I/O."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = _ORIGINS["demo"]
        self._generation = 0
        self._probe_at = 0

    def select(self, account_read=False):
        with self._lock:
            if account_read and self._active == _DEMO_BACKUP and time.monotonic() >= self._probe_at:
                # Only one of the concurrent account reads probes the primary.
                self._probe_at = time.monotonic() + _DEMO_PROBE_SECONDS
                return _ORIGINS["demo"], self._generation, True
            return self._active, self._generation, False

    def confirm(self, origin, generation):
        with self._lock:
            # A delayed response from an earlier outage must not undo a switch.
            if self._generation != generation or self._active == origin:
                return
            self._generation += 1
            self._active = origin
            self._probe_at = time.monotonic() + _DEMO_PROBE_SECONDS
        LOGGER.info("Binance demo REST switched to %s", "backup" if origin == _DEMO_BACKUP else "primary")


def _normalize_symbol(symbol):
    try:
        return _symbol(symbol)
    except MarketDataError:
        raise ExchangeError("无效的币安合约代码") from None


def _client_id(client_id):
    if not isinstance(client_id, str) or not re.fullmatch(r"[.A-Za-z0-9_:/-]{1,36}", client_id):
        raise ExchangeError("无效的币安客户端订单号")
    return client_id


def _side(side):
    if side not in ("BUY", "SELL"):
        raise ExchangeError("币安下单方向必须为 BUY 或 SELL")
    return side


def _position_side(position_side):
    if position_side not in ("BOTH", "LONG", "SHORT"):
        raise ExchangeError("币安持仓方向必须为 BOTH、LONG 或 SHORT")
    return position_side


def _closing_position_side(side, position_side):
    position_side = _position_side(position_side)
    if (position_side, side) in (("LONG", "BUY"), ("SHORT", "SELL")):
        raise ExchangeError("币安平仓委托方向与双向持仓方向不一致")
    return position_side


def _amount(value, name):
    try:
        parsed = Decimal(_decimal(value, name))
    except MarketDataError:
        raise ExchangeError("无效的币安委托" + name) from None
    if abs(parsed.adjusted()) > 40:
        raise ExchangeError("币安委托" + name + "超出有效范围")
    return format(parsed, "f")


def _time(value):
    try:
        return _integer(value, "time")
    except MarketDataError:
        raise ExchangeError("无效的币安时间戳") from None


def _exchange_error(trading_write, status=None, payload=None):
    code = payload.get("code") if isinstance(payload, dict) else None
    if type(code) is not int:
        code = None
    # A malformed acknowledgement or a network/unknown execution error can conceal a fill.
    uncertain = trading_write and (
        status is None or status == 408 or status >= 500 or 300 <= status < 400
        or code is None or code in _UNKNOWN_RESULT_CODES or code == -4116
    )
    suffix = "（代码 {}）".format(code) if code is not None else ""
    if status is not None and status >= 400:
        suffix += "（HTTP {}）".format(status)
    message = _EXCHANGE_ERRORS.get(code)
    if message is None:
        message = "币安委托执行结果待确认" if uncertain else "币安请求失败"
    return ExchangeError(message + suffix, code=code, uncertain=uncertain)


def _network_error_type(exc):
    # urllib wraps socket errors in URLError. Its text can include a signed URL.
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(reason, ConnectionResetError):
        return "connection_reset"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, socket.gaierror):
        return "dns"
    if isinstance(reason, ssl.SSLError):
        return "tls"
    if isinstance(reason, HTTPException):
        return "protocol"
    return "network"


def supports_execution(contract, symbol):
    """Check each environment's exchangeInfo before sizing or syncing a task."""
    if (not isinstance(contract, dict) or contract.get("status") != "TRADING"
            or contract.get("marginAsset") != "USDT" or contract.get("symbol", symbol) != symbol):
        return False
    if symbol != "XAGUSDT" and contract.get("contractType") == "PERPETUAL":
        return contract.get("quoteAsset", "USDT") == "USDT"
    # The paper catalog covers other commodities too. Only silver is enabled
    # here, and only if IOC entry, protective exits and market exit are listed.
    kinds = contract.get("orderTypes")
    tif = contract.get("timeInForce")
    return (symbol == contract.get("symbol") == "XAGUSDT"
            and contract.get("contractType") == "TRADIFI_PERPETUAL"
            and contract.get("underlyingType") == "COMMODITY"
            and contract.get("baseAsset") == "XAG" and contract.get("quoteAsset") == "USDT"
            and isinstance(tif, list) and "IOC" in tif and isinstance(kinds, list)
            and all(k in kinds for k in ("LIMIT", "MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET")))


def _valid_contract(row):
    """Require all contract fields used by the live sizing and risk checks."""
    if not isinstance(row, dict) or not isinstance(row.get("filters"), list):
        return False
    if any(not isinstance(row.get(key), str) or not row[key]
           for key in ("symbol", "status", "marginAsset", "contractType")):
        return False
    try:
        filters = {item["filterType"]: item for item in row["filters"]}
        if len(filters) != len(row["filters"]):
            return False
        _decimal(filters["PRICE_FILTER"]["tickSize"], "tickSize")
        _decimal(filters["MIN_NOTIONAL"]["notional"], "notional")
        lot = filters["LOT_SIZE"]
        _decimal(lot["stepSize"], "stepSize")
        return Decimal(_decimal(lot["minQty"], "minQty")) <= Decimal(_decimal(lot["maxQty"], "maxQty"))
    except (KeyError, TypeError, MarketDataError):
        return False


def _validate_brackets(row):
    tiers = row.get("brackets")
    if not isinstance(tiers, list) or not tiers:
        raise ExchangeError("币安维持保证金档位响应无效")
    previous = Decimal(0)
    try:
        for tier in tiers:
            cap = Decimal(_decimal(tier["notionalCap"], "notionalCap"))
            ratio = Decimal(_decimal(tier["maintMarginRatio"], "maintMarginRatio"))
            if cap <= previous or ratio >= 1:
                raise ExchangeError("币安维持保证金档位范围无效")
            if "notionalFloor" in tier and Decimal(_decimal(
                    tier["notionalFloor"], "notionalFloor", allow_zero=True)) != previous:
                raise ExchangeError("币安维持保证金档位不连续")
            previous = cap
    except (KeyError, TypeError, MarketDataError):
        raise ExchangeError("币安维持保证金档位响应无效") from None


class BinanceExecution:
    def __init__(self, key, secret, environment="demo", *, timeout=6, opener=None, stop_event=None,
                 entry_stop_event=None):
        if not isinstance(environment, str) or environment not in _ORIGINS:
            raise ValueError("币安环境必须为 demo 或 production")
        if (not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key)
                or not isinstance(secret, str) or not re.fullmatch(r"[!-~]+", secret)):
            raise ValueError("币安 API 凭据格式无效")
        if not 0 < float(timeout) <= 30:
            raise ValueError("币安请求超时须在 0 到 30 秒之间")
        self.environment = environment
        self._base_url = _ORIGINS[environment]
        self._demo_routes = None
        self._key = key
        self._secret = secret.encode()
        self._timeout = float(timeout)
        self._stop_event = stop_event
        self._entry_stop_event = entry_stop_event if entry_stop_event is not None else stop_event
        if stop_event is not None and entry_stop_event is not None:
            self._entry_stop_event = _EntryRequestStop(stop_event, entry_stop_event)
        self._opener = opener
        self._http = RestPool([urlsplit(self._base_url).hostname] +
                              ([urlsplit(_DEMO_BACKUP).hostname] if environment == "demo" else []))
        self._trade_lock = threading.Lock()
        self._trade_stream = None
        self._retired = []
        self._auth_blocked = False
        self._local = threading.local()
        self._contract_lock = threading.Lock()
        self._contract_versions = {}
        self._metadata_lock = threading.Lock()
        self._metadata = {}
        self._metadata_expires = 0
        self._bracket_locks = {}
        self._brackets = {}
        self._clock_lock = threading.Lock()
        self._clock_sample = None
        self.production_market = None

    def enable_demo_failover(self):
        """Called before publishing a client for a bound demo credential."""
        if self.environment != "demo":
            raise ValueError("只有合约测试环境可启用备用接口")
        if self._demo_routes is None:
            self._demo_routes = _DemoRoutes()

    @property
    def rest_route(self):
        if self._demo_routes is None:
            return None
        origin, _, _ = self._demo_routes.select()
        return "backup" if origin == _DEMO_BACKUP else "primary"

    def _open(self, request, *, timeout):
        return (self._opener or self._http).open(request, timeout=timeout)

    def trade_stream(self, enabled):
        with self._trade_lock:
            self._retired = [item for item in self._retired if item.is_alive()]
            if not enabled and self._trade_stream is not None:
                self._trade_stream.retire()
                self._retired.append(self._trade_stream)
                self._trade_stream = None
            if enabled and self._trade_stream is None and not self._auth_blocked:
                stream = TradeSocket(self.environment)
                stream.start()
                self._trade_stream = stream

    def close_transport(self, deadline):
        self.trade_stream(False)
        for stream in self._retired:
            stream.join(max(0, deadline - time.monotonic()))
        self._http.close()

    def order_status(self):
        with self._trade_lock:
            if self._auth_blocked:
                return {"state": "auth_failed", "ping_ms": None}
            if self._trade_stream is not None:
                return self._trade_stream.status()
            return {"state": "off", "ping_ms": None}

    def reset_entry_auth(self):
        with self._trade_lock:
            self._auth_blocked = False

    @property
    def sending_via(self):
        return getattr(self._local, "transport", "REST")

    @property
    def budget(self):
        return request_limits.DEMO if self.environment == "demo" else request_limits.PRODUCTION

    def protection_read(self, fn, *args, **kwargs):
        """Only owned exposure checks can use the reserve, never a flat audit."""
        self._local.protection = True
        try:
            return fn(*args, **kwargs)
        finally:
            self._local.protection = False

    def _request(self, method, endpoint, params, **options):
        routes = self._demo_routes
        if routes is None:
            return self._request_once(self._base_url, method, endpoint, params, **options)
        account_read = method == "GET" and endpoint == _ACCOUNT_PATH and options.get("signed", True)
        origin, generation, probe = routes.select(account_read)
        if method != "GET":
            # Even a reset can hide a fill. Leave reconciliation to the caller.
            return self._request_once(origin, method, endpoint, params, **options)
        try:
            data = self._request_once(origin, method, endpoint, params, probe=probe, **options)
        except ExchangeError as exc:
            if exc.diagnostics.get("error_type") not in _DEMO_TRANSPORT_ERRORS:
                raise
            origin = _ORIGINS["demo"] if origin == _DEMO_BACKUP else _DEMO_BACKUP
            # The second read has its own budget, timestamp, signature and stop checks.
            data = self._request_once(origin, method, endpoint, params, **options)
        if account_read:
            routes.confirm(origin, generation)
        return data

    def _request_once(self, origin, method, endpoint, params, *, signed=True, response_type=dict, weight=1,
                      entry=False, validate=None, before_send=None, probe=False):
        headers = {"User-Agent": "my-quant-execution/1.0", "Accept": "application/json"}
        params = dict(params)
        # User stream maintenance needs only an API key. Cancel with the first
        # shutdown signal, leaving the final drain for orders and protection.
        user_stream = endpoint == _USER_STREAM_PATH
        trading_write = signed and method != "GET"
        stop_event = self._entry_stop_event if entry or user_stream else self._stop_event
        try:
            priority = (not entry and (endpoint in ("/fapi/v1/order", "/fapi/v1/algoOrder")
                                       or getattr(self._local, "protection", False)))
            self.budget.acquire(weight, stop_event=stop_event, priority=priority, wait=False)
        except request_limits.BudgetUnavailable as exc:
            if entry:
                raise ExchangeRequestCancelled() from exc
            raise ExchangeError(str(exc), diagnostics={"error_type": "budget", "endpoint": endpoint}) from exc
        except MarketDataError as exc:
            # The budget only raises MarketDataError when its stop event cancels the wait.
            raise ExchangeRequestCancelled() from exc
        if signed:
            params.update(recvWindow=5000, timestamp=time.time_ns() // 1_000_000)
        if signed or user_stream:
            headers["X-MBX-APIKEY"] = self._key
        query = urlencode(params)
        if signed:
            signature = hmac.new(self._secret, query.encode(), hashlib.sha256).hexdigest()
            query += "&signature=" + signature
        url = origin + endpoint
        body = None
        if method == "GET" and query:
            url += "?" + query
        elif method != "GET":
            body = query.encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(url, data=body, headers=headers, method=method)

        if stop_event is not None and stop_event.is_set():
            raise ExchangeRequestCancelled()
        # A rate-limit wait may have outlived the quote, signal or authorization.
        if (entry and self._auth_blocked) or (before_send is not None and not before_send()):
            raise ExchangeRequestCancelled()

        def failure(error, error_type):
            if entry and (error.code in (-2014, -2015, -1022) or status in (401, 403)):
                with self._trade_lock:
                    self._auth_blocked = True
            if error.code in _CONTRACT_REJECTIONS and "symbol" in params:
                self.invalidate_contract(params["symbol"])
            # Only public endpoint names and numeric codes may leave this layer.
            # Never log the signed request, the response body or exception text.
            path = endpoint.partition("?")[0]
            details = {
                "environment": self.environment, "method": method,
                "endpoint": path if re.fullmatch(r"/fapi/v[0-9]+/[A-Za-z0-9/]+", path) else "unknown",
                "error_type": error_type, "elapsed_ms": (time.monotonic_ns() - started_ns) // 1_000_000,
            }
            if self._demo_routes is not None:
                details["rest_route"] = "backup" if origin == _DEMO_BACKUP else "primary"
            if status is not None:
                details["http_status"] = int(status)
            if error.code is not None:
                details["binance_code"] = error.code
            if status in (418, 429):
                limits = self.budget.snapshot()
                details.update(cooldown_until_ms=limits.get("cooldown_until_ms"),
                               used_weight_1m=limits.get("exchange_used"))
            error.diagnostics = details
            LOGGER.warning("%s Binance request failed %s", time.strftime("%Y-%m-%dT%H:%M:%S%z"), json.dumps(details))
            return error

        # A request that has reached the opener can already have executed. A
        # stop event must not turn its timeout into a known pre-send cancellation.
        status = None
        started_ns = time.monotonic_ns()
        try:
            with self._open(request, timeout=min(self._timeout, 2) if probe else self._timeout) as response:
                status = response.status
                self.budget.observe(getattr(response, "headers", None), status)
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if (self._opener is None and len(raw) <= _MAX_RESPONSE_BYTES
                        and getattr(response, "length", None) not in (0, None)):
                    raise HTTPException("Incomplete response")
        except HTTPError as exc:
            status = exc.code
            self.budget.observe(exc.headers, exc.code)
            try:
                with exc:
                    body = exc.read(MAX_ERROR_BYTES + 1)
                    error_payload = json.loads(body) if len(body) <= MAX_ERROR_BYTES else None
            except (OSError, HTTPException, ValueError):
                error_payload = None
            self.budget.ban_notice(status, error_payload)
            raise failure(_exchange_error(trading_write, status, error_payload), "http") from None
        except (URLError, OSError, HTTPException, ValueError) as exc:
            raise failure(_exchange_error(trading_write), _network_error_type(exc)) from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise failure(_exchange_error(trading_write), "response_too_large")
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise failure(_exchange_error(trading_write), "invalid_json") from None
        if not 200 <= status < 300:
            self.budget.ban_notice(status, data)
            raise failure(_exchange_error(trading_write, status, data), "http") from None
        if isinstance(data, dict) and type(data.get("code")) is int and data["code"] < 0:
            raise failure(_exchange_error(trading_write, status, data), "binance") from None
        if not isinstance(data, response_type):
            raise failure(_exchange_error(trading_write), "invalid_response") from None
        if validate is not None:
            try:
                validate(data, params)
            except ExchangeError as exc:
                raise failure(exc, "invalid_response") from None
        return data

    def server_time(self):
        started = time.monotonic()
        data = self._request("GET", "/fapi/v1/time", {}, signed=False)
        stamp = _time(data.get("serverTime"))
        if self.production_market is not None and self.environment == "production":
            try:
                self.production_market.observe_clock(started, stamp)
            except Exception:
                LOGGER.warning("Public clock unavailable to paper consumers")
        return stamp

    def _candle_time(self, *, required_ms=None):
        # Share only confirmed exchange observations. The elapsed time is an
        # upper bound used to reject an old sample, never to advance its value.
        # Never let a stalled time endpoint serialize a whole batch of tasks.
        if not self._clock_lock.acquire(timeout=_CLOCK_SHARE_SECONDS):
            return self.server_time()
        try:
            now = time.monotonic()
            if self._clock_sample is not None:
                started, value = self._clock_sample
                age = now - started
                if (0 <= age < _CLOCK_SHARE_SECONDS and value % _ONE_MINUTE + age * 1000 < _ONE_MINUTE
                        and (required_ms is None or required_ms <= value)):
                    return value
            if required_ms is None:
                value = self.server_time()
                self._clock_sample = (now, value)
                return value
        finally:
            self._clock_lock.release()
        # Historical evidence may need a more recent observation than the
        # candle batch. Its independent reads do not delay other workers.
        return self.server_time()

    def _user_stream(self, method):
        def validate(data, params):
            # Some versions acknowledge a renewal with an empty JSON object.
            if method == "PUT" and not data:
                return
            key = data.get("listenKey")
            if not isinstance(key, str) or not LISTEN_KEY_PATTERN.fullmatch(key):
                raise ExchangeError("币安账户推送凭证响应无效")

        data = self._request(method, _USER_STREAM_PATH, {}, signed=False, validate=validate)
        return data.get("listenKey", "")

    def start_user_stream(self) -> str:
        return self._user_stream("POST")

    def keepalive_user_stream(self) -> str:
        return self._user_stream("PUT")

    def account(self):
        def validate(data, params):
            # Validate the fields the reconciler needs before changing the write route.
            if not isinstance(data.get("positions"), list) or not isinstance(data.get("assets"), list):
                raise ExchangeError("币安 U 本位账户响应无法核对")
            try:
                usdt, = (row for row in data["assets"] if row["asset"] == "USDT")
                values = [usdt["marginBalance"], usdt["availableBalance"]]
                values.extend(row["notional"] for row in data["positions"])
                if not all(Decimal(str(value)).is_finite() for value in values):
                    raise ValueError
            except (KeyError, TypeError, ValueError, InvalidOperation):
                raise ExchangeError("币安 U 本位账户资产或仓位无效") from None

        return self._request("GET", _ACCOUNT_PATH, {}, weight=5,
                             validate=validate if self._demo_routes is not None else None)

    def position_mode(self):
        data = self._request("GET", "/fapi/v1/positionSide/dual", {}, weight=30)
        dual = data.get("dualSidePosition")
        if type(dual) is not bool:
            raise ExchangeError("币安持仓模式响应无效")
        return dual

    def symbol_config(self, symbol):
        symbol = _normalize_symbol(symbol)
        rows = self._request("GET", "/fapi/v1/symbolConfig", {"symbol": symbol},
                             response_type=list, weight=5)
        return self._find_symbol(rows, symbol)

    @staticmethod
    def _find_symbol(rows, symbol):
        for row in rows:
            if isinstance(row, dict) and row.get("symbol") == symbol:
                return row
        raise ExchangeError("币安响应缺少请求的合约")

    def positions(self, symbol):
        symbol = _normalize_symbol(symbol)
        rows = self._request("GET", "/fapi/v3/positionRisk", {"symbol": symbol},
                             response_type=list, weight=5)
        positions = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol") != symbol or "liquidationPrice" not in row:
                raise ExchangeError("币安持仓响应无效")
            direction = _position_side(row.get("positionSide"))
            try:
                amount = Decimal(str(row["positionAmt"]))
            except (KeyError, InvalidOperation):
                raise ExchangeError("币安持仓数量无效") from None
            if (not amount.is_finite() or (direction == "LONG" and amount < 0)
                    or (direction == "SHORT" and amount > 0)):
                raise ExchangeError("币安持仓数量与方向不一致")
            if direction in positions:
                raise ExchangeError("币安合约返回了重复的持仓方向")
            positions[direction] = row
        if "BOTH" in positions and len(positions) > 1:
            raise ExchangeError("币安合约持仓模式响应不一致")
        return positions

    def position(self, symbol, *, position_side=None):
        direction = "BOTH" if position_side is None else _position_side(position_side)
        positions = self.positions(symbol)
        if positions and ("BOTH" in positions) != (direction == "BOTH"):
            raise ExchangeError("币安合约持仓与请求的持仓模式不一致")
        # V3 can omit either side when it has no position and no open orders.
        return positions.get(direction) or {
            "symbol": _normalize_symbol(symbol), "positionSide": direction, "positionAmt": "0",
            "liquidationPrice": "0", "entryPrice": "0",
        }

    def invalidate_contract(self, symbol):
        """Invalidate one symbol without waiting for network reads or retrying writes."""
        symbol = _normalize_symbol(symbol)
        with self._contract_lock:
            self._contract_versions[symbol] = self._contract_versions.get(symbol, 0) + 1
            self._metadata.pop(symbol, None)
            self._brackets.pop(symbol, None)

    def brackets(self, symbol):
        symbol = _normalize_symbol(symbol)
        with self._contract_lock:
            lock = self._bracket_locks.setdefault(symbol, threading.Lock())
        with lock:
            with self._contract_lock:
                cached = self._brackets.get(symbol)
                if cached is not None and time.monotonic() < cached[0]:
                    return copy.deepcopy(cached[1])
                version = self._contract_versions.get(symbol)
            data = self._request("GET", "/fapi/v1/leverageBracket", {"symbol": symbol},
                                 response_type=(dict, list))
            rows = data if isinstance(data, list) else [data]
            matches = [row for row in rows if isinstance(row, dict) and row.get("symbol") == symbol]
            if len(matches) != 1:
                raise ExchangeError("币安维持保证金响应缺少合约或存在重复合约")
            row = matches[0]
            _validate_brackets(row)
            with self._contract_lock:
                if version != self._contract_versions.get(symbol):
                    raise ExchangeError("合约配置已更新，维持保证金档位待刷新")
                self._brackets[symbol] = (time.monotonic() + _BRACKET_TTL_SECONDS, row)
            return copy.deepcopy(row)

    def _require_demo(self):
        if self.environment != "demo":
            raise ExchangeError("此项自动设置仅适用于合约测试账户")

    def change_demo_margin(self, symbol, margin_type, *, before_send):
        self._require_demo()
        if margin_type not in ("ISOLATED", "CROSSED"):
            raise ExchangeError("保证金模式无效")
        symbol = _normalize_symbol(symbol)
        try:
            return self._request("POST", "/fapi/v1/marginType",
                                 {"symbol": symbol, "marginType": margin_type}, before_send=before_send)
        finally:
            self.invalidate_contract(symbol)

    def change_demo_position_mode(self, hedge, *, before_send):
        self._require_demo()
        if type(hedge) is not bool:
            raise ExchangeError("持仓模式无效")
        return self._request("POST", "/fapi/v1/positionSide/dual",
                             {"dualSidePosition": "true" if hedge else "false"}, before_send=before_send)

    def account_position_risk(self):
        return self._request("GET", "/fapi/v3/positionRisk", {}, response_type=list, weight=5)

    def account_open_orders(self):
        return self._request("GET", "/fapi/v1/openOrders", {}, response_type=list, weight=40)

    def account_open_algos(self):
        return self._request("GET", "/fapi/v1/openAlgoOrders", {}, response_type=list, weight=40)

    def change_leverage(self, symbol, leverage, *, before_send=None):
        if type(leverage) is not int or not 1 <= leverage <= 125:
            raise ExchangeError("币安合约杠杆必须是 1 至 125 之间的整数")
        symbol = _normalize_symbol(symbol)
        try:
            return self._request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage},
                                 before_send=before_send)
        finally:
            # The exchange may have applied the change even if the response was lost.
            self.invalidate_contract(symbol)

    def open_orders(self, symbol):
        return self._request("GET", "/fapi/v1/openOrders", {"symbol": _normalize_symbol(symbol)},
                             response_type=list)

    def open_algos(self, symbol):
        return self._request("GET", "/fapi/v1/openAlgoOrders", {"symbol": _normalize_symbol(symbol)},
                             response_type=list)

    def query_order(self, symbol, client_id):
        try:
            return self._request("GET", "/fapi/v1/order",
                                 {"symbol": _normalize_symbol(symbol), "origClientOrderId": _client_id(client_id)})
        except ExchangeError as exc:
            if exc.code == -2013 and exc.diagnostics.get("http_status") in (200, 400):
                return None
            raise

    def query_algo(self, symbol, client_id):
        symbol = _normalize_symbol(symbol)
        try:
            data = self._request("GET", "/fapi/v1/algoOrder", {"clientAlgoId": _client_id(client_id)})
        except ExchangeError as exc:
            if exc.code == -2013 and exc.diagnostics.get("http_status") in (200, 400):
                return None
            raise
        if data.get("symbol") != symbol:
            raise ExchangeError("条件委托与请求的合约不一致")
        return data

    def _history(self, endpoint, params, start_ms, *, weight, end_ms=None):
        first = _time(start_ms)
        end = self.server_time() if end_ms is None else _time(end_ms)
        if first > end:
            raise ExchangeError("币安流水查询的开始时间晚于结束时间")
        result = []

        def read_window(start, stop):
            rows = self._request("GET", endpoint, dict(
                params, startTime=start, endTime=stop, limit=_HISTORY_LIMIT,
            ), response_type=list, weight=weight)
            if len(rows) >= _HISTORY_LIMIT:
                if start == stop:
                    raise ExchangeError("币安单毫秒流水达到返回上限，无法完整对账")
                # Endpoints accept inclusive millisecond ranges. Split saturated
                # windows so fills at a shared timestamp are never dropped.
                middle = (start + stop) // 2
                read_window(start, middle)
                read_window(middle + 1, stop)
                return
            for row in rows:
                if not isinstance(row, dict) or not start <= _time(row.get("time")) <= stop:
                    raise ExchangeError("币安流水响应中的时间超出请求范围")
            result.extend(rows)

        while first <= end:
            stop = min(first + _SEVEN_DAYS - 1, end)
            read_window(first, stop)
            first = stop + 1
        return sorted(result, key=lambda row: _time(row["time"]))

    def trades(self, symbol, start_ms, end_ms=None):
        return self._history("/fapi/v1/userTrades", {"symbol": _normalize_symbol(symbol)},
                             start_ms, weight=5, end_ms=end_ms)

    def income(self, start_ms, end_ms=None):
        return self._history("/fapi/v1/income", {}, start_ms, weight=30, end_ms=end_ms)

    def funding_rates(self, symbol, start_ms, end_ms):
        """Settled funding rates and mark prices for one symbol, inclusive of both endpoints."""
        symbol = _normalize_symbol(symbol)
        start, end = _time(start_ms), _time(end_ms)
        if start > end:
            raise ExchangeError("资金费率查询的开始时间晚于结束时间")
        result = []
        while start <= end:
            rows = self._request("GET", "/fapi/v1/fundingRate", {
                "symbol": symbol, "startTime": start, "endTime": end, "limit": _HISTORY_LIMIT,
            }, signed=False, response_type=list, weight=20, validate=self._validate_funding_page)
            result.extend(sorted(rows, key=lambda row: row["fundingTime"]))
            if len(rows) < _HISTORY_LIMIT:
                break
            # Funding intervals can change. Resume after the last observed settlement.
            start = result[-1]["fundingTime"] + 1
        return result

    @staticmethod
    def _validate_funding_page(rows, params):
        if len(rows) > params["limit"]:
            raise ExchangeError("币安资金费率响应超出查询数量")
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol") != params["symbol"]:
                raise ExchangeError("币安资金费率响应与请求合约不符")
            stamp = row.get("fundingTime")
            if (type(stamp) is not int or not params["startTime"] <= stamp <= params["endTime"]
                    or stamp in seen):
                raise ExchangeError("币安资金费率结算时间无效或重复")
            seen.add(stamp)
            fields = (row.get("fundingRate"), row.get("markPrice"))
            if any(not isinstance(value, (str, float, int)) or len(str(value)) > 64
                   or not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,3})?", str(value))
                   for value in fields):
                raise ExchangeError("币安资金费率或结算标记价无效")
            rate, mark = (Decimal(str(value)) for value in fields)
            if mark <= 0 or abs(mark.adjusted()) > 40 or rate.copy_abs() > 1 or abs(rate.adjusted()) > 40:
                raise ExchangeError("币安资金费率或结算标记价无效")

    def filters(self, symbol):
        symbol = _normalize_symbol(symbol)
        return self.filters_many((symbol,))[symbol]

    def filters_many(self, symbols):
        """Share exchangeInfo across workers for 30 minutes on this client."""
        requested = {_normalize_symbol(symbol) for symbol in symbols}
        if not requested:
            return {}
        with self._metadata_lock:
            with self._contract_lock:
                if time.monotonic() < self._metadata_expires and requested.issubset(self._metadata):
                    return {symbol: copy.deepcopy(self._metadata[symbol]) for symbol in requested}
                versions = self._contract_versions.copy()
            data = self._request("GET", "/fapi/v1/exchangeInfo", {}, signed=False)
            self.budget.exchange_info(data)
            rows = data.get("symbols")
            if not isinstance(rows, list) or not rows:
                raise ExchangeError("币安合约规则响应无效")
            contracts = {}
            for row in rows:
                if _valid_contract(row):
                    if row["symbol"] in contracts:
                        raise ExchangeError("币安合约规则响应存在重复合约")
                    contracts[row["symbol"]] = row
            if not requested.issubset(contracts):
                raise ExchangeError("币安响应缺少有效的合约规则")
            if self.production_market is not None and self.environment == "production":
                try:
                    self.production_market.observe_info(data)
                except Exception:
                    LOGGER.warning("Public metadata unavailable to paper consumers")
            with self._contract_lock:
                # A concurrent configuration change takes precedence over this response.
                for symbol, version in self._contract_versions.items():
                    if version != versions.get(symbol):
                        contracts.pop(symbol, None)
                if not requested.issubset(contracts):
                    raise ExchangeError("合约配置已更新，合约规则待刷新")
                self._metadata = contracts
                self._metadata_expires = time.monotonic() + _CONTRACT_TTL_SECONDS
                return {symbol: copy.deepcopy(contracts[symbol]) for symbol in requested}

    def book(self, symbol):
        return self._request("GET", "/fapi/v1/depth", {"symbol": _normalize_symbol(symbol), "limit": 20},
                             signed=False, weight=2)

    def mark(self, symbol):
        return self._request("GET", "/fapi/v1/premiumIndex", {"symbol": _normalize_symbol(symbol)}, signed=False)

    def klines(self, symbol, interval, limit=500, start_ms=None, end_ms=None):
        symbol = _normalize_symbol(symbol)
        if interval not in INTERVAL_MS or type(limit) is not int or not 1 <= limit <= 1500:
            raise ExchangeError("币安 K 线周期或查询数量无效")
        server_now = self._candle_time()
        step = INTERVAL_MS[interval]
        latest_close = server_now // step * step - 1
        end = latest_close if end_ms is None else min(_time(end_ms), latest_close)
        if end < 0:
            return []
        params = {"symbol": symbol, "interval": interval, "limit": limit, "endTime": end}
        if start_ms is not None:
            params["startTime"] = _time(start_ms)
            if params["startTime"] > end:
                return []
        rows = self._request("GET", "/fapi/v1/klines", params,
                             signed=False, response_type=list, weight=10)
        try:
            candles = [parse_kline(row) for row in rows]
        except (ValueError, TypeError, IndexError):
            raise ExchangeError("币安 K 线响应无效") from None
        return [candle for candle in candles if candle["close_time_ms"] < server_now]

    def mark_history(self, symbol, start_ms, end_ms):
        symbol = _normalize_symbol(symbol)
        start, end = _time(start_ms), _time(end_ms)
        if end <= start:
            raise ExchangeError("标记价格证据须包含有效时间区间")
        if end > self._candle_time(required_ms=end):
            raise ExchangeError("标记价格证据区间超出币安服务器时间")
        first = start // _ONE_MINUTE * _ONE_MINUTE
        last = (end - 1) // _ONE_MINUTE * _ONE_MINUTE
        result = []
        while first <= last:
            chunk_last = min(first + (_HISTORY_LIMIT - 1) * _ONE_MINUTE, last)
            expected_count = (chunk_last - first) // _ONE_MINUTE + 1
            rows = self._request("GET", "/fapi/v1/markPriceKlines", {
                "symbol": symbol, "interval": "1m", "startTime": first,
                "endTime": chunk_last + _ONE_MINUTE - 1, "limit": expected_count,
            }, signed=False, response_type=list, weight=5, validate=self._validate_mark_page)
            result.extend(rows)
            first = chunk_last + _ONE_MINUTE
        return result

    def _validate_mark_page(self, rows, params):
        if len(rows) != params["limit"]:
            raise ExchangeError("币安标记价格 K 线存在缺口")
        for offset, row in enumerate(rows):
            self._validate_mark_row(row, params["startTime"] + offset * _ONE_MINUTE)

    @staticmethod
    def _validate_mark_row(row, start):
        if (not isinstance(row, list) or len(row) < 7 or _time(row[0]) != start
                or _time(row[6]) != start + _ONE_MINUTE - 1):
            raise ExchangeError("币安标记价格 K 线存在缺口")
        high = Decimal(_amount(row[2], "标记最高价"))
        low = Decimal(_amount(row[3], "标记最低价"))
        if high < low:
            raise ExchangeError("币安标记价格 K 线的区间无效")

    def ioc(self, symbol, side, qty, price, client_id, *, position_side=None, before_send=None):
        params = {
            "symbol": _normalize_symbol(symbol), "side": _side(side),
            "type": "LIMIT", "timeInForce": "IOC", "quantity": _amount(qty, "数量"),
            "price": _amount(price, "价格"), "newClientOrderId": _client_id(client_id),
            "newOrderRespType": "RESULT",
        }
        if position_side is not None and _position_side(position_side) != "BOTH":
            params["positionSide"] = position_side
        with self._trade_lock:
            stream = self._trade_stream
            if self._auth_blocked:
                raise ExchangeError("交易认证失败，请重新核验 API 后恢复开仓")
        if stream is not None and stream.status()["state"] == "ready":
            self._local.transport = "WS"
            try:
                return self._ws_ioc(stream, params, before_send)
            except NotSent:
                # Only possible before the admission callback and any socket send.
                pass
        self._local.transport = "REST"
        return self._request("POST", "/fapi/v1/order", params, entry=True, before_send=before_send)

    def _ws_ioc(self, stream, params, before_send):
        try:
            self.budget.acquire(1, stop_event=self._entry_stop_event, wait=False)
        except MarketDataError as exc:
            raise ExchangeRequestCancelled() from exc

        def admit():
            if (self._entry_stop_event is not None and self._entry_stop_event.is_set()
                    or self._trade_stream is not stream or self._auth_blocked
                    or before_send is not None and not before_send()):
                raise ExchangeRequestCancelled()

        request = dict(params, apiKey=self._key, recvWindow=5000, timestamp=time.time_ns() // 1_000_000)
        # USD-M WS uses sorted, unescaped key=value pairs. Quantity and price
        # are sent as the same exact decimal strings used for REST.
        payload = "&".join(f"{name}={request[name]}" for name in sorted(request))
        request["signature"] = hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()
        try:
            reply = stream.submit(request, admit, min(3, self._timeout))
        except Unconfirmed:
            raise _exchange_error(True) from None
        status = reply.get("status") if isinstance(reply, dict) else None
        if type(status) is not int or not 200 <= status < 600:
            raise _exchange_error(True)
        if status != 200:
            if status in (418, 429):
                error_info = reply.get("error")
                retry = reply.get("retryAfter")
                if retry is None and isinstance(error_info, dict):
                    retry = error_info.get("retryAfter")
                    if retry is None and isinstance(error_info.get("data"), dict):
                        retry = error_info["data"].get("retryAfter")
                self.budget.observe({"Retry-After": retry}, status)
                self.budget.ban_notice(status, error_info)
            if status < 400 or reply.get("result") is not None:
                raise _exchange_error(True)
            error = _exchange_error(True, status, reply.get("error"))
            if error.code in _CONTRACT_REJECTIONS:
                self.invalidate_contract(params["symbol"])
            if error.code in (-2014, -2015, -1022) or status in (401, 403):
                with self._trade_lock:
                    self._auth_blocked = True
            raise error
        result = reply.get("result")
        if (reply.get("error") is not None or not isinstance(result, dict) or not result.get("orderId")
                or result.get("status") not in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED",
                                                "EXPIRED_IN_MATCH", "REJECTED")
                or result.get("clientOrderId") != params["newClientOrderId"]
                or result.get("symbol") != params["symbol"]
                or result.get("side") != params["side"]
                or result.get("positionSide", "BOTH") != params.get("positionSide", "BOTH")):
            raise _exchange_error(True)
        try:
            filled = Decimal(str(result["executedQty"]))
            if (not filled.is_finite() or not 0 <= filled <= Decimal(params["quantity"])
                    or result["status"] in ("FILLED", "PARTIALLY_FILLED") and filled == 0):
                raise _exchange_error(True)
        except (KeyError, InvalidOperation, TypeError, ValueError):
            raise _exchange_error(True) from None
        return result

    def protect(self, symbol, side, qty, trigger, kind, client_id, *, position_side=None, working_type=None):
        if kind not in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
            raise ExchangeError("币安保护单类型无效")
        if working_type is None:
            working_type = STOP_WORKING_TYPE if kind == "STOP_MARKET" else TARGET_WORKING_TYPE
        # Only take-profit orders can use the contract's last traded price.
        if working_type not in ("MARK_PRICE", "CONTRACT_PRICE") or (
                kind == "STOP_MARKET" and working_type != STOP_WORKING_TYPE):
            raise ExchangeError("币安保护单触发价格类型无效")
        params = {
            "algoType": "CONDITIONAL", "symbol": _normalize_symbol(symbol), "side": _side(side),
            "type": kind, "triggerPrice": _amount(trigger, "触发价"),
            "workingType": working_type, "clientAlgoId": _client_id(client_id),
        }
        hedge = position_side is not None and _closing_position_side(side, position_side) != "BOTH"
        if hedge:
            params["positionSide"] = position_side
        if qty is None:
            params["closePosition"] = "true"
        else:
            params["quantity"] = _amount(qty, "数量")
            if not hedge:
                params["reduceOnly"] = "true"
        return self._request("POST", "/fapi/v1/algoOrder", params)

    def cancel_algo(self, symbol, client_id):
        # Binance addresses conditional orders by their unique client ID.
        _normalize_symbol(symbol)
        return self._request("DELETE", "/fapi/v1/algoOrder", {"clientAlgoId": _client_id(client_id)})

    def reduce_market(self, symbol, side, qty, client_id, *, position_side=None):
        params = {
            "symbol": _normalize_symbol(symbol), "side": _side(side),
            "type": "MARKET", "quantity": _amount(qty, "数量"),
            "newClientOrderId": _client_id(client_id), "newOrderRespType": "RESULT",
        }
        if position_side is not None and _closing_position_side(side, position_side) != "BOTH":
            params["positionSide"] = position_side
        else:
            params["reduceOnly"] = "true"
        return self._request("POST", "/fapi/v1/order", params)
