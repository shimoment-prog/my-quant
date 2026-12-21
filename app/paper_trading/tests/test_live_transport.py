"""Transport selection, uncertainty and in-flight mode changes, entirely offline."""
import hashlib
import hmac
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from urllib.request import Request

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.live_http import RestPool
from app.paper_trading.backend.live_trade_socket import TradeSocket
from app.paper_trading.tests.test_binance_execution import OfflineExchange, response


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.rest = OfflineExchange(response({"from": "REST"}))
        self.client = BinanceExecution("test-key", "test-secret", opener=self.rest, timeout=0.3)
        self.stream = TradeSocket("demo")
        self.client._trade_stream = self.stream
        self.sock = self.stream._socket = Mock()
        self.stream._pong = time.monotonic()

    def send(self, identifier="qeExample", **kwargs):
        return self.client.ioc("ETHUSDT", "SELL", "0.30", "3111.25", identifier,
                               position_side="SHORT", **kwargs)

    @staticmethod
    def reply(frame):
        message = json.loads(frame)
        return {"id": message["id"], "status": 200, "result": {
            "orderId": 14, "clientOrderId": message["params"]["newClientOrderId"],
            "symbol": "ETHUSDT", "positionSide": "SHORT", "side": "SELL",
            "executedQty": "0", "status": "EXPIRED",
        }}

    def test_signed_ioc_matches_only_its_id_and_direction(self):
        self.sock.send.side_effect = lambda frame: self.stream._receive(self.reply(frame))
        callback = Mock(return_value=True)
        self.assertEqual(self.send(before_send=callback)["orderId"], 14)
        callback.assert_called_once_with()
        message = json.loads(self.sock.send.call_args.args[0])
        self.assertEqual(message["method"], "order.place")
        params = message["params"]
        signature = params.pop("signature")
        canonical = "&".join(f"{k}={params[k]}" for k in sorted(params))
        self.assertEqual(signature, hmac.new(b"test-secret", canonical.encode(), hashlib.sha256).hexdigest())
        self.assertEqual((params["apiKey"], params["type"], params["timeInForce"], params["positionSide"],
                          params["price"], params["newOrderRespType"]),
                         ("test-key", "LIMIT", "IOC", "SHORT", "3111.25", "RESULT"))
        self.assertIsInstance(params["quantity"], str)
        self.assertEqual(self.client.sending_via, "WS")
        self.assertEqual(self.rest.requests, [])
        self.assertNotIn("test-key", str(self.client.order_status()))

    def test_cold_stale_slow_and_traced_before_send_route_only_once_to_rest(self):
        for state in ("cold", "stale", "slow", "trace", "race"):
            with self.subTest(state=state):
                self.setUp()
                if state == "cold":
                    self.stream._pong = None
                if state == "stale":
                    self.stream._pong -= 20
                if state == "slow":
                    self.stream._slow = 2
                if state == "trace":
                    self.stream._trace_enabled = lambda: True
                if state == "race":
                    self.stream.status = lambda: (self.stream.retire() or {"state": "ready"})
                callback = Mock(return_value=True)
                self.assertEqual(self.send(before_send=callback), {"from": "REST"})
                self.assertEqual(len(self.rest.requests), 1)
                callback.assert_called_once_with()
                self.sock.send.assert_not_called()

    def test_final_admission_rejection_leaves_both_transports_unsent(self):
        with self.assertRaises(ExchangeRequestCancelled):
            self.send(before_send=lambda: False)
        self.sock.send.assert_not_called()
        self.assertFalse(self.rest.requests)
        self.assertFalse(self.stream._pending)

    def test_timeout_wrong_id_disconnect_bad_reply_and_partial_write_never_replay(self):
        for failure in ("timeout", "mismatched", "disconnect", "bad_status", "partial", "bad_code", "dual",
                        "overfill", "unconfirmed_qty", "invalid_qty"):
            with self.subTest(failure=failure):
                self.setUp()
                def fail(frame):
                    data = self.reply(frame)
                    if failure == "timeout":
                        data["id"] = "other-frame"
                    elif failure == "mismatched":
                        data["result"]["clientOrderId"] = "other-order"
                    elif failure == "disconnect":
                        return self.stream._disconnect()
                    elif failure == "partial":
                        raise OSError("partial write")
                    elif failure == "bad_status":
                        del data["status"]
                    elif failure == "bad_code":
                        data.update(status=503, result=None, error={"code": -1007})
                    elif failure == "dual":
                        data.update(status=400, error={"code": -2019})
                    elif failure == "overfill":
                        data["result"]["executedQty"] = "1"
                    elif failure == "unconfirmed_qty":
                        data["result"]["status"] = "FILLED"
                    elif failure == "invalid_qty":
                        data["result"]["executedQty"] = "NaN"
                    self.stream._receive(data)
                self.sock.send.side_effect = fail
                with self.assertRaises(ExchangeError) as ctx:
                    self.send()
                self.assertTrue(ctx.exception.uncertain)
                self.assertEqual(self.sock.send.call_count, 1)
                self.assertFalse(self.rest.requests)
                self.assertFalse(self.stream._pending)

    def test_auth_failure_blocks_even_after_switch_and_never_exposes_error_body(self):
        def deny(frame):
            self.stream._receive({"id": json.loads(frame)["id"], "status": 401,
                                  "error": {"code": -2015, "msg": "unsafe-text"}})
        self.sock.send.side_effect = deny
        with self.assertRaises(ExchangeError) as ctx:
            self.send()
        self.assertFalse(ctx.exception.uncertain)
        self.assertNotIn("unsafe-text", str(ctx.exception))
        self.client.trade_stream(False)
        self.assertEqual(self.client.order_status()["state"], "auth_failed")
        with self.assertRaises(ExchangeError):
            self.send()
        self.assertFalse(self.rest.requests)
        self.client.reset_entry_auth()
        self.assertEqual(self.send(), {"from": "REST"})

    def test_switch_keeps_inflight_acks_correlated_in_reverse_order(self):
        ready = threading.Barrier(3, timeout=2)
        self.client._timeout = 2
        self.sock.send.side_effect = lambda frame: ready.wait()
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.send, key) for key in ("first", "second")]
            ready.wait()
            self.client.trade_stream(False)
            self.sock.abort.assert_not_called()
            self.assertEqual(self.send("third"), {"from": "REST"})
            for call in reversed(self.sock.send.call_args_list):
                self.stream._receive(self.reply(call.args[0]))
            self.assertEqual([f.result()["clientOrderId"] for f in futures], ["first", "second"])
            self.assertTrue(self.stream._done())
        self.assertEqual(len(self.rest.requests), 1)

    def test_heartbeat_drives_health_and_rejects_foreign_pong(self):
        ws = Mock()
        ws.ABNF.OPCODE_CLOSE, ws.ABNF.OPCODE_PONG, ws.ABNF.OPCODE_TEXT = 8, 10, 1
        ws.isEnabledForTrace.return_value = False
        ws.create_connection.return_value = self.sock
        self.stream._pong = None
        self.sock.getstatus.return_value = 101
        frames = iter(["foreign", "matched", "end"])
        def read(**kwargs):
            step = next(frames)
            if step == "end":
                self.assertEqual(self.stream.status()["state"], "ready")
                return 8, b""
            self.assertNotEqual(self.stream.status()["state"], "ready")
            return 10, b"wrong" if step == "foreign" else self.sock.ping.call_args.args[0]
        self.sock.recv_data.side_effect = read
        with patch("app.paper_trading.backend.live_trade_socket.import_module", return_value=ws):
            self.stream._connect()
        self.assertIn("testnet.binancefuture.com", ws.create_connection.call_args.args[0])
        self.assertEqual(ws.create_connection.call_args.kwargs["redirect_limit"], 0)
        self.stream._disconnect()
        self.assertNotEqual(self.stream.status()["state"], "ready")


class PoolTests(unittest.TestCase):
    def test_only_allowlisted_https_origins_and_never_retry_a_write(self):
        factory = Mock()
        pool = RestPool(["primary.local", "backup.local"], factory)
        for url in ("http://primary.local", "https://other.local"):
            with self.assertRaises(ValueError), pool.open(Request(url), timeout=1):
                pass
        factory.assert_not_called()
        conn = factory.return_value
        conn.request.side_effect = OSError("connection reset")
        with self.assertRaises(OSError), pool.open(Request("https://primary.local/order", data=b"order"), timeout=1):
            pass
        conn.request.assert_called_once()
        conn.close.assert_called_once()
        self.assertFalse(pool._idle["primary.local"])

    def test_unreadable_sockets_and_hosts_are_isolated_and_closed(self):
        first, second, third = Mock(), Mock(), Mock()
        def payload():
            data = response({})
            data.length = 0
            data.will_close = False
            data.isclosed = lambda: True
            return data
        for conn in (first, second, third):
            conn.getresponse.side_effect = payload
        pool = RestPool(["primary.local", "backup.local"], Mock(side_effect=[first, second, third]))
        with patch.object(pool, "_usable", return_value=False):
            for host in ("primary", "backup", "primary"):
                with pool.open(Request("https://" + host + ".local/data"), timeout=1) as opened:
                    opened.read()
        first.close.assert_called_once()
        second.close.assert_not_called()
        pool.close()
        second.close.assert_called_once()
        third.close.assert_called_once()
        with self.assertRaises(OSError), pool.open(Request("https://primary.local"), timeout=1):
            pass
