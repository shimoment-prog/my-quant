"""Signed REST calls for Binance USDⓈ-M Futures."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import socket
import ssl
import time
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .market import (
    INTERVAL_MS, MarketDataError, _REQUEST_WEIGHT_BUDGET, _decimal, _integer, _symbol,
    parse_kline,
)


LOGGER = logging.getLogger(__name__)
_ORIGINS = {
    "demo": "https://demo-fapi.binance.com",
    "production": "https://fapi.binance.com",
}
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_ONE_MINUTE = 60_000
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


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        return None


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


def _exchange_error(method, status=None, payload=None):
    code = payload.get("code") if isinstance(payload, dict) else None
    if type(code) is not int:
        code = None
    # A malformed acknowledgement or a network/unknown execution error can conceal a fill.
    uncertain = method != "GET" and (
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
        self._key = key
        self._secret = secret.encode()
        self._timeout = float(timeout)
        self._stop_event = stop_event
        self._entry_stop_event = entry_stop_event if entry_stop_event is not None else stop_event
        if stop_event is not None and entry_stop_event is not None:
            self._entry_stop_event = _EntryRequestStop(stop_event, entry_stop_event)
        self._open = (opener or build_opener(ProxyHandler({}), _NoRedirect())).open

    def _request(self, method, endpoint, params, *, signed=True, response_type=dict, weight=1, entry=False,
                 validate=None):
        headers = {"User-Agent": "my-quant-execution/1.0", "Accept": "application/json"}
        params = dict(params)
        stop_event = self._entry_stop_event if entry else self._stop_event
        try:
            _REQUEST_WEIGHT_BUDGET.acquire(weight, stop_event=stop_event)
        except MarketDataError as exc:
            # The budget only raises MarketDataError when its stop event cancels the wait.
            raise ExchangeRequestCancelled() from exc
        if signed:
            params.update(recvWindow=5000, timestamp=time.time_ns() // 1_000_000)
            headers["X-MBX-APIKEY"] = self._key
        query = urlencode(params)
        if signed:
            signature = hmac.new(self._secret, query.encode(), hashlib.sha256).hexdigest()
            query += "&signature=" + signature
        url = self._base_url + endpoint
        body = None
        if method == "GET" and query:
            url += "?" + query
        elif method != "GET":
            body = query.encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(url, data=body, headers=headers, method=method)

        if stop_event is not None and stop_event.is_set():
            raise ExchangeRequestCancelled()

        def failure(error, error_type):
            # Only public endpoint names and numeric codes may leave this layer.
            # Never log the signed request, the response body or exception text.
            path = endpoint.partition("?")[0]
            details = {
                "environment": self.environment, "method": method,
                "endpoint": path if re.fullmatch(r"/fapi/v[0-9]+/[A-Za-z0-9/]+", path) else "unknown",
                "error_type": error_type, "elapsed_ms": (time.monotonic_ns() - started_ns) // 1_000_000,
            }
            if status is not None:
                details["http_status"] = int(status)
            if error.code is not None:
                details["binance_code"] = error.code
            error.diagnostics = details
            LOGGER.warning("%s Binance request failed %s", time.strftime("%Y-%m-%dT%H:%M:%S%z"), json.dumps(details))
            return error

        # A request that has reached the opener can already have executed. A
        # stop event must not turn its timeout into a known pre-send cancellation.
        status = None
        started_ns = time.monotonic_ns()
        try:
            with self._open(request, timeout=self._timeout) as response:
                status = response.status
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            status = exc.code
            if exc.code in (418, 429):
                self._apply_rate_limit(exc.headers, exc.code)
            try:
                with exc:
                    error_payload = json.loads(exc.read(8192))
            except (OSError, HTTPException, ValueError):
                error_payload = None
            raise failure(_exchange_error(method, status, error_payload), "http") from None
        except (URLError, OSError, HTTPException, ValueError) as exc:
            raise failure(_exchange_error(method), _network_error_type(exc)) from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise failure(_exchange_error(method), "response_too_large")
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise failure(_exchange_error(method), "invalid_json") from None
        if not 200 <= status < 300:
            raise failure(_exchange_error(method, status, data), "http") from None
        if isinstance(data, dict) and type(data.get("code")) is int and data["code"] < 0:
            raise failure(_exchange_error(method, status, data), "binance") from None
        if not isinstance(data, response_type):
            raise failure(_exchange_error(method), "invalid_response") from None
        if validate is not None:
            try:
                validate(data, params)
            except ExchangeError as exc:
                raise failure(exc, "invalid_response") from None
        return data

    @staticmethod
    def _apply_rate_limit(headers, status):
        try:
            seconds = float(headers["Retry-After"])
            if not 0 < seconds < float("inf"):
                raise ValueError("invalid Retry-After")
        except (KeyError, ValueError, TypeError):
            seconds = 120 if status == 418 else 60
        _REQUEST_WEIGHT_BUDGET.defer(seconds)

    def server_time(self):
        data = self._request("GET", "/fapi/v1/time", {}, signed=False)
        return _time(data.get("serverTime"))

    def account(self):
        return self._request("GET", "/fapi/v3/account", {}, weight=5)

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

    def brackets(self, symbol):
        symbol = _normalize_symbol(symbol)
        data = self._request("GET", "/fapi/v1/leverageBracket", {"symbol": symbol},
                             response_type=(dict, list))
        return self._find_symbol(data if isinstance(data, list) else [data], symbol)

    def change_leverage(self, symbol, leverage):
        if type(leverage) is not int or not 1 <= leverage <= 125:
            raise ExchangeError("币安合约杠杆必须是 1 至 125 之间的整数")
        return self._request("POST", "/fapi/v1/leverage",
                             {"symbol": _normalize_symbol(symbol), "leverage": leverage})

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
            if exc.code == -2013:
                return None
            raise

    def query_algo(self, symbol, client_id):
        symbol = _normalize_symbol(symbol)
        try:
            data = self._request("GET", "/fapi/v1/algoOrder", {"clientAlgoId": _client_id(client_id)})
        except ExchangeError as exc:
            if exc.code == -2013:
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

    def filters(self, symbol):
        data = self._request("GET", "/fapi/v1/exchangeInfo", {}, signed=False)
        rows = data.get("symbols")
        if not isinstance(rows, list):
            raise ExchangeError("币安合约规则响应无效")
        return self._find_symbol(rows, _normalize_symbol(symbol))

    def book(self, symbol):
        return self._request("GET", "/fapi/v1/depth", {"symbol": _normalize_symbol(symbol), "limit": 20},
                             signed=False, weight=2)

    def mark(self, symbol):
        return self._request("GET", "/fapi/v1/premiumIndex", {"symbol": _normalize_symbol(symbol)}, signed=False)

    def klines(self, symbol, interval, limit=500, start_ms=None, end_ms=None):
        symbol = _normalize_symbol(symbol)
        if interval not in INTERVAL_MS or type(limit) is not int or not 1 <= limit <= 1500:
            raise ExchangeError("币安 K 线周期或查询数量无效")
        server_now = self.server_time()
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
        if end > self.server_time():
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

    def ioc(self, symbol, side, qty, price, client_id, *, position_side=None):
        params = {
            "symbol": _normalize_symbol(symbol), "side": _side(side),
            "type": "LIMIT", "timeInForce": "IOC", "quantity": _amount(qty, "数量"),
            "price": _amount(price, "价格"), "newClientOrderId": _client_id(client_id),
            "newOrderRespType": "RESULT",
        }
        if position_side is not None and _position_side(position_side) != "BOTH":
            params["positionSide"] = position_side
        return self._request("POST", "/fapi/v1/order", params, entry=True)

    def protect(self, symbol, side, qty, trigger, kind, client_id, *, position_side=None):
        if kind not in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
            raise ExchangeError("币安保护单类型无效")
        params = {
            "algoType": "CONDITIONAL", "symbol": _normalize_symbol(symbol), "side": _side(side),
            "type": kind, "triggerPrice": _amount(trigger, "触发价"),
            "workingType": "MARK_PRICE", "clientAlgoId": _client_id(client_id),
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
