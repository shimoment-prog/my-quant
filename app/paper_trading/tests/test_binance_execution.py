"""Offline checks for signed Binance Futures order and reconciliation requests."""

import hashlib
import hmac
import io
import json
import socket
import ssl
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.market import _RequestWeightBudget


def response(value, status=200):
    payload = io.BytesIO(json.dumps(value).encode())
    payload.status = status
    return payload


class OfflineExchange:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, *, timeout):
        self.requests.append(request)
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


def read_params(request):
    query = request.data.decode() if request.data else urlsplit(request.full_url).query
    return {name: values[0] for name, values in parse_qs(query).items()}


def rejection(status, code):
    return HTTPError("https://test.example/?signature=SENSITIVE_SIGNATURE", status,
                     "SENSITIVE_HTTP_REASON", {}, response({"code": code, "msg": "SENSITIVE_BODY"}))


class BinanceExecutionTests(unittest.TestCase):
    def test_read_diagnostics_classify_transport_failures_without_logging_credentials(self):
        for reason, kind in (
            (ConnectionResetError, "connection_reset"), (TimeoutError, "timeout"),
            (ConnectionRefusedError, "connection_refused"), (socket.gaierror, "dns"),
            (ssl.SSLError, "tls"), (OSError, "network"),
        ):
            with self.subTest(kind=kind):
                exchange = OfflineExchange(URLError(reason("https://example.org/?signature=SENSITIVE_SIGNATURE")))
                client = BinanceExecution("SENSITIVE_KEY", "SENSITIVE_SECRET", "production", opener=exchange)
                with patch("time.monotonic_ns", side_effect=[100_000_000, 228_900_000]), \
                        self.assertLogs(BinanceExecution.__module__, "WARNING") as logs, \
                        self.assertRaises(ExchangeError) as raised:
                    client.query_order("ETHUSDT", "SENSITIVE_CLIENT_ID")
                self.assertFalse(raised.exception.uncertain)
                self.assertEqual(str(raised.exception), "币安请求失败")
                self.assertEqual(raised.exception.diagnostics, {
                    "environment": "production", "method": "GET", "endpoint": "/fapi/v1/order",
                    "elapsed_ms": 128, "error_type": kind,
                })
                line, = logs.output
                self.assertIn(json.dumps(raised.exception.diagnostics), line)
                for forbidden in ("SENSITIVE", "ETHUSDT", "signature", "https://", "?"):
                    self.assertNotIn(forbidden, line)

    def test_write_diagnostics_preserve_http_status_and_unknown_outcome_without_retrying(self):
        malformed = io.BytesIO(b"SENSITIVE_BODY")
        malformed.status = 200
        for result, kind, status, code, uncertain in (
            (rejection(503, -1007), "http", 503, -1007, True),
            (rejection(400, -2019), "http", 400, -2019, False),
            (response({"code": -1006, "msg": "SENSITIVE_BODY"}), "binance", 200, -1006, True),
            (malformed, "invalid_json", 200, None, True),
            (response(["SENSITIVE_BODY"]), "invalid_response", 200, None, True),
        ):
            with self.subTest(kind=kind, code=code):
                exchange = OfflineExchange(result)
                client = BinanceExecution("SENSITIVE_KEY", "SENSITIVE_SECRET", opener=exchange)
                with self.assertLogs(BinanceExecution.__module__, "WARNING") as logs, \
                        self.assertRaises(ExchangeError) as raised:
                    client.reduce_market("ETHUSDT", "SELL", "0.001", "SENSITIVE_CLIENT_ID")
                self.assertEqual(len(exchange.requests), 1)
                self.assertEqual(raised.exception.uncertain, uncertain)
                details = raised.exception.diagnostics
                self.assertEqual(details["environment"], "demo")
                self.assertEqual(details["method"], "POST")
                self.assertEqual(details["error_type"], kind)
                self.assertEqual(details["http_status"], status)
                self.assertEqual(details.get("binance_code"), code)
                line, = logs.output
                self.assertIn(json.dumps(details), line)
                self.assertNotIn("SENSITIVE", line)
                self.assertNotIn("ETHUSDT", line)

    def test_cooldown_refuses_a_post_without_blocking_shutdown(self):
        stop = Mock(spec=Event)
        stop.is_set.return_value = False
        stop.wait.return_value = True
        budget = _RequestWeightBudget()
        budget.defer(60)
        exchange = OfflineExchange()
        client = BinanceExecution("test-key", "test-secret", opener=exchange, stop_event=stop)

        with patch("app.paper_trading.backend.binance_execution.request_limits.DEMO", budget):
            with self.assertRaises(ExchangeError) as raised:
                client.reduce_market("ETHUSDT", "SELL", "0.001", "task:exit")

        stop.wait.assert_not_called()
        self.assertFalse(raised.exception.uncertain)
        self.assertEqual(raised.exception.diagnostics["error_type"], "budget")
        self.assertEqual(exchange.requests, [])

    def test_shutdown_after_weight_acquisition_cancels_before_opening_request(self):
        stop = Event()
        exchange = OfflineExchange()
        client = BinanceExecution("test-key", "test-secret", opener=exchange, stop_event=stop)
        budget = Mock()
        budget.acquire.side_effect = lambda weight, stop_event, **kw: stop_event.set()

        with patch("app.paper_trading.backend.binance_execution.request_limits.DEMO", budget):
            with self.assertRaises(ExchangeRequestCancelled) as raised:
                client.ioc("ETHUSDT", "BUY", "0.001", "1234", "task:entry")

        self.assertFalse(raised.exception.uncertain)
        self.assertEqual(exchange.requests, [])

    def test_shutdown_drain_stops_new_entries_and_allows_protection_and_close(self):
        closed = Event()
        draining = Event()
        draining.set()
        exchange = OfflineExchange(response({"algoId": 1}), response({"orderId": 2}))
        client = BinanceExecution("test-key", "test-secret", opener=exchange,
                                  stop_event=closed, entry_stop_event=draining)

        with self.assertRaises(ExchangeRequestCancelled):
            client.ioc("ETHUSDT", "BUY", "0.001", "1234", "task:entry")
        self.assertEqual(client.protect("ETHUSDT", "SELL", None, "1200", "STOP_MARKET", "task:stop"),
                         {"algoId": 1})
        self.assertEqual(client.reduce_market("ETHUSDT", "SELL", "0.001", "task:exit"), {"orderId": 2})
        closed.set()
        with self.assertRaises(ExchangeRequestCancelled):
            client.query_order("ETHUSDT", "task:exit")

        self.assertEqual(len(exchange.requests), 2)

    def test_shutdown_during_post_preserves_uncertain_timeout(self):
        stop = Event()
        exchange = Mock()

        def timeout_after_open(request, *, timeout):
            self.assertEqual(timeout, 6.0)
            stop.set()
            raise TimeoutError

        exchange.open.side_effect = timeout_after_open
        client = BinanceExecution("test-key", "test-secret", opener=exchange, stop_event=stop)

        with self.assertRaises(ExchangeError) as raised:
            client.reduce_market("ETHUSDT", "SELL", "0.001", "task:exit")

        self.assertNotIsInstance(raised.exception, ExchangeRequestCancelled)
        self.assertTrue(raised.exception.uncertain)
        exchange.open.assert_called_once()

    def test_ioc_is_signed_and_keep_prices_in_decimal_notation(self):
        exchange = OfflineExchange(response({"status": "EXPIRED", "executedQty": "0.0004"}))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        order = client.ioc("ETHUSDT", "BUY", "1e-3", "1234.50", "task:entry/1")
        self.assertEqual(order, {"status": "EXPIRED", "executedQty": "0.0004"})
        request, = exchange.requests
        self.assertEqual(request.full_url, "https://demo-fapi.binance.com/fapi/v1/order")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("X-mbx-apikey"), "test-key")
        query, signature = request.data.rsplit(b"&signature=", 1)
        self.assertEqual(signature, hmac.new(b"test-secret", query, hashlib.sha256).hexdigest().encode())
        params = read_params(request)
        self.assertEqual(params["timeInForce"], "IOC")
        self.assertEqual(params["quantity"], "0.001")
        self.assertEqual(params["price"], "1234.50")
        self.assertEqual(params["newClientOrderId"], "task:entry/1")
        self.assertEqual(params["newOrderRespType"], "RESULT")
        self.assertNotIn("positionSide", params)

    def test_algo_endpoints_and_two_reduce_semantics(self):
        exchange = OfflineExchange(response({"algoId": 1}), response({"algoId": 2}),
                                   response({"symbol": "ETHUSDT", "algoId": 1}),
                                   response({"code": 200}))
        client = BinanceExecution("test-key", "test-secret", "production", opener=exchange)
        client.protect("ETHUSDT", "SELL", None, "1000", "STOP_MARKET", "task:stop")
        client.protect("ETHUSDT", "SELL", "0.003", "1500", "TAKE_PROFIT_MARKET", "task:target")
        self.assertEqual(client.query_algo("ETHUSDT", "task:stop")["algoId"], 1)
        client.cancel_algo("ETHUSDT", "task:stop")
        close, quantity, lookup, cancel = exchange.requests
        for request in exchange.requests:
            self.assertEqual(urlsplit(request.full_url).netloc, "fapi.binance.com")
            self.assertEqual(urlsplit(request.full_url).path, "/fapi/v1/algoOrder")
        close_params = read_params(close)
        self.assertEqual(close_params["algoType"], "CONDITIONAL")
        self.assertEqual(close_params["closePosition"], "true")
        self.assertEqual(close_params["workingType"], "MARK_PRICE")
        self.assertEqual(close_params["triggerPrice"], "1000")
        self.assertNotIn("quantity", close_params)
        self.assertNotIn("reduceOnly", close_params)
        quantity_params = read_params(quantity)
        self.assertEqual(quantity_params["workingType"], "CONTRACT_PRICE")
        self.assertEqual(quantity_params["reduceOnly"], "true")
        self.assertEqual(quantity_params["quantity"], "0.003")
        self.assertNotIn("closePosition", quantity_params)
        for request, method in [(lookup, "GET"), (cancel, "DELETE")]:
            self.assertEqual(request.get_method(), method)
            self.assertEqual(read_params(request)["clientAlgoId"], "task:stop")
            self.assertNotIn("symbol", read_params(request))

    def test_write_failures_do_not_retry_and_messages_omit_upstream_secrets(self):
        scenarios = [
            (URLError("SENSITIVE_URL"), None, True),
            (rejection(503, -1007), -1007, True),
            (rejection(408, -1021), -1021, True),
            (rejection(400, -2019), -2019, False),
            (response([]), None, True),
        ]
        for result, code, uncertain in scenarios:
            with self.subTest(code=code, uncertain=uncertain):
                exchange = OfflineExchange(result)
                client = BinanceExecution("test-key", "test-secret", opener=exchange)
                with self.assertRaises(ExchangeError) as raised:
                    client.reduce_market("ETHUSDT", "SELL", "0.001", "task:exit")
                self.assertEqual(len(exchange.requests), 1)
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(raised.exception.uncertain, uncertain)
                self.assertNotIn("SENSITIVE", str(raised.exception))
                self.assertNotIn("test-secret", str(raised.exception))

    def test_tradfi_agreement_rejection_has_actionable_message(self):
        exchange = OfflineExchange(rejection(400, -4411))
        client = BinanceExecution("test-key", "test-secret", "production", opener=exchange)
        with self.assertRaises(ExchangeError) as raised:
            client.ioc("XAGUSDT", "BUY", "1", "40", "task:entry")
        self.assertFalse(raised.exception.uncertain)
        self.assertEqual(raised.exception.code, -4411)
        self.assertIn("签署 TradFi 永续合约协议", str(raised.exception))
        self.assertIn("-4411", str(raised.exception))
        self.assertNotIn("SENSITIVE", str(raised.exception))
        self.assertEqual(len(exchange.requests), 1)

    def test_query_not_found_and_empty_one_way_position(self):
        exchange = OfflineExchange(rejection(400, -2013), rejection(400, -2013),
                                   response([]), response({"dualSidePosition": False}),
                                   response([{"symbol": "ETHUSDT", "positionSide": "LONG",
                                              "positionAmt": "1", "liquidationPrice": "2"}]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        self.assertIsNone(client.query_order("ETHUSDT", "task:entry"))
        self.assertIsNone(client.query_algo("ETHUSDT", "task:stop"))
        self.assertEqual(client.position("ETHUSDT")["positionAmt"], "0")
        self.assertFalse(client.position_mode())
        with self.assertRaises(ExchangeError):
            client.position("ETHUSDT")

    def test_position_risk_keeps_both_hedge_legs_separate_and_omits_flat_legs(self):
        long = {"symbol": "ETHUSDT", "positionSide": "LONG", "positionAmt": "0.2", "liquidationPrice": "500"}
        short = {"symbol": "ETHUSDT", "positionSide": "SHORT", "positionAmt": "-0.2", "liquidationPrice": "2500"}
        exchange = OfflineExchange(response([long, short]), response([short]), response([long, short]), response([]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        self.assertEqual(client.positions("ETHUSDT"), {"LONG": long, "SHORT": short})
        self.assertEqual(client.position("ETHUSDT", position_side="LONG")["positionAmt"], "0")
        self.assertEqual(client.position("ETHUSDT", position_side="SHORT"), short)
        self.assertEqual(client.positions("ETHUSDT"), {})

    def test_position_risk_rejects_duplicate_mixed_and_inconsistent_sides(self):
        long = {"symbol": "ETHUSDT", "positionSide": "LONG", "positionAmt": "1", "liquidationPrice": "500"}
        both = {**long, "positionSide": "BOTH"}
        exchange = OfflineExchange(response([long, long]), response([long, both]),
                                   response([{**long, "positionAmt": "-1"}]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        for _ in range(3):
            with self.assertRaises(ExchangeError):
                client.positions("ETHUSDT")

    def test_hedge_orders_include_the_leg_without_reduce_only(self):
        exchange = OfflineExchange(*(response({}) for _ in range(6)))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        client.ioc("ETHUSDT", "BUY", "0.002", "1234", "task:long", position_side="LONG")
        client.ioc("ETHUSDT", "SELL", "0.003", "1234", "task:short", position_side="SHORT")
        client.protect("ETHUSDT", "SELL", None, "1200", "STOP_MARKET", "task:stop:long", position_side="LONG")
        client.protect("ETHUSDT", "BUY", None, "1290", "STOP_MARKET", "task:stop:short", position_side="SHORT")
        client.reduce_market("ETHUSDT", "SELL", "0.002", "task:exit:long", position_side="LONG")
        client.reduce_market("ETHUSDT", "BUY", "0.003", "task:exit:short", position_side="SHORT")
        params = [read_params(request) for request in exchange.requests]
        self.assertEqual([(row["side"], row["positionSide"]) for row in params], [
            ("BUY", "LONG"), ("SELL", "SHORT"), ("SELL", "LONG"), ("BUY", "SHORT"),
            ("SELL", "LONG"), ("BUY", "SHORT"),
        ])
        self.assertTrue(all("reduceOnly" not in row for row in params))
        for row in params[2:4]:
            self.assertEqual(row["closePosition"], "true")
            self.assertNotIn("quantity", row)

    def test_trigger_sources_for_hedged_close_in_both_environments(self):
        for env in ("demo", "production"):
            exchange = OfflineExchange(*(response({"algoId": i}) for i in range(3)))
            client = BinanceExecution("test-key", "test-secret", env, opener=exchange)
            for kind, override in (("STOP_MARKET", None), ("TAKE_PROFIT_MARKET", None),
                                   ("TAKE_PROFIT_MARKET", "MARK_PRICE")):
                client.protect("ETHUSDT", "BUY", None, "1500", kind, "task:close",
                               position_side="SHORT", working_type=override)
            params = [read_params(req) for req in exchange.requests]
            self.assertEqual([p["workingType"] for p in params], ["MARK_PRICE", "CONTRACT_PRICE", "MARK_PRICE"])
            self.assertTrue(all(p["closePosition"] == "true" and p["positionSide"] == "SHORT" for p in params))
            for kind, invalid in (("STOP_MARKET", "CONTRACT_PRICE"), ("TAKE_PROFIT_MARKET", "INDEX_PRICE")):
                with self.assertRaises(ExchangeError):
                    client.protect("ETHUSDT", "BUY", None, "1500", kind, "task:close", working_type=invalid)
            self.assertEqual(len(exchange.requests), 3)

    def test_hedge_protection_and_emergency_exit_reject_opening_directions(self):
        exchange = OfflineExchange()
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        with self.assertRaises(ExchangeError):
            client.protect("ETHUSDT", "BUY", None, "1200", "STOP_MARKET", "task:stop", position_side="LONG")
        with self.assertRaises(ExchangeError):
            client.reduce_market("ETHUSDT", "SELL", "0.002", "task:exit", position_side="SHORT")
        self.assertEqual(exchange.requests, [])

    def test_mark_history_requires_contiguous_minutes_and_uses_demo_origin(self):
        bars = [
            [0, "100", "105", "99", "102", "0", 59_999],
            [60_000, "102", "108", "101", "104", "0", 119_999],
        ]
        exchange = OfflineExchange(response({"serverTime": 200_000}), response(bars),
                                   response({"serverTime": 200_000}), response([bars[1], bars[1]]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        self.assertEqual(client.mark_history("ETHUSDT", 500, 70_000), bars)
        request = exchange.requests[1]
        self.assertIn("demo-fapi.binance.com/fapi/v1/markPriceKlines", request.full_url)
        self.assertEqual(read_params(request)["limit"], "2")
        self.assertNotIn("signature", request.full_url)
        self.assertIsNone(request.get_header("X-mbx-apikey"))
        with self.assertLogs(BinanceExecution.__module__, "WARNING") as logs, \
                self.assertRaisesRegex(ExchangeError, "标记价格 K 线存在缺口") as raised:
            client.mark_history("ETHUSDT", 500, 70_000)
        details = raised.exception.diagnostics
        self.assertEqual(details["endpoint"], "/fapi/v1/markPriceKlines")
        self.assertEqual(details["error_type"], "invalid_response")
        self.assertEqual(details["http_status"], 200)
        self.assertEqual(len(logs.output), 1)

    def test_mark_history_checks_full_day_across_page_boundary(self):
        minute_ms = 60_000
        bars = [[start, "100", "105", "99", "102", "0", start + minute_ms - 1]
                for start in range(0, 1440 * minute_ms, minute_ms)]
        end = 1440 * minute_ms
        exchange = OfflineExchange(response({"serverTime": end}), response(bars[:1000]), response(bars[1000:]),
                                   response({"serverTime": end}), response(bars[:1000]), response(bars[1001:]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        self.assertEqual(client.mark_history("ETHUSDT", 0, end), bars)
        second_page = read_params(exchange.requests[2])
        self.assertEqual(int(second_page["startTime"]), 1000 * minute_ms)
        self.assertEqual(int(second_page["endTime"]), end - 1)
        with self.assertRaisesRegex(ExchangeError, "标记价格 K 线存在缺口"):
            client.mark_history("ETHUSDT", 0, end)

    def test_klines_ignore_open_bar(self):
        exchange = OfflineExchange(response({"serverTime": 60_001}), response([
            [0, "100", "105", "99", "102", "0", 59_999],
            [60_000, "102", "108", "101", "104", "0", 119_999],
        ]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        candles = client.klines("ETHUSDT", "1m")
        self.assertEqual([candle["open_time_ms"] for candle in candles], [0])

    def test_history_requeries_saturated_windows_without_dropping_boundary_fills(self):
        exchange = OfflineExchange(response([{}] * 1000),
                                   response([{"time": 10, "id": 123}, {"time": 10, "id": 124}]),
                                   response([{"time": 11, "id": 125}]))
        client = BinanceExecution("test-key", "test-secret", opener=exchange)
        self.assertEqual([row["id"] for row in client.trades("ETHUSDT", 10, 11)], [123, 124, 125])
        self.assertEqual([(read_params(req)["startTime"], read_params(req)["endTime"])
                          for req in exchange.requests], [("10", "11"), ("10", "10"), ("11", "11")])


if __name__ == "__main__":
    unittest.main()
