"""Offline checks for USDⓈ-M user stream credentials."""

import unittest
from threading import Event
from unittest.mock import patch
from urllib.error import URLError

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError, ExchangeRequestCancelled
from app.paper_trading.tests.test_binance_execution import OfflineExchange, rejection, response


class ListenKeyTests(unittest.TestCase):
    def test_start_and_renew_use_header_only_on_the_selected_environment(self):
        for environment, host in (("demo", "demo-fapi.binance.com"), ("production", "fapi.binance.com")):
            with self.subTest(environment=environment):
                opener = OfflineExchange(response({"listenKey": "first-A_1"}), response({}),
                                         response({"listenKey": "renewed"}), response({"serverTime": 1}))
                client = BinanceExecution("test-key", "test-secret", environment, opener=opener)
                with patch("hmac.new") as signing:
                    self.assertEqual(client.start_user_stream(), "first-A_1")
                    self.assertEqual(client.keepalive_user_stream(), "")
                    self.assertEqual(client.keepalive_user_stream(), "renewed")
                    signing.assert_not_called()
                self.assertEqual([req.get_method() for req in opener.requests], ["POST", "PUT", "PUT"])
                for request in opener.requests:
                    self.assertEqual(request.full_url, f"https://{host}/fapi/v1/listenKey")
                    self.assertEqual(request.get_header("X-mbx-apikey"), "test-key")
                    self.assertFalse(request.data)
                client.server_time()
                self.assertIsNone(opener.requests[-1].get_header("X-mbx-apikey"))

    def test_missing_or_unsafe_tokens_do_not_leave_the_client_or_appear_in_logs(self):
        invalid = [{"listenKey": key} for key in (None, 42, "", "x" * 513, "SENSITIVE/token", "SENSITIVE?query",
                                                   "SENSITIVE#part", "SENSITIVE\n")]
        for action in ("start_user_stream", "keepalive_user_stream"):
            for data in invalid + [{"msg": "SENSITIVE"}] + ([{}] if action == "start_user_stream" else []):
                with self.subTest(action=action, data=data):
                    client = BinanceExecution("SENSITIVE_KEY", "SENSITIVE_SECRET", opener=OfflineExchange(response(data)))
                    with self.assertLogs(BinanceExecution.__module__, "WARNING") as logs, self.assertRaises(ExchangeError) as exc:
                        getattr(client, action)()
                    self.assertFalse(exc.exception.uncertain)
                    self.assertNotIn("SENSITIVE", repr(logs.output) + str(exc.exception))
                    self.assertEqual(exc.exception.diagnostics["error_type"], "invalid_response")

    def test_failed_renewal_has_sanitized_diagnostics_and_never_indicates_uncertain_order(self):
        opener = OfflineExchange(URLError("SENSITIVE?token"), rejection(503, -1007), rejection(400, -1125))
        client = BinanceExecution("SENSITIVE_KEY", "SENSITIVE_SECRET", opener=opener)
        for method, code in (("POST", None), ("PUT", -1007), ("PUT", -1125)):
            action = client.start_user_stream if method == "POST" else client.keepalive_user_stream
            with self.assertLogs(BinanceExecution.__module__, "WARNING") as logs, self.assertRaises(ExchangeError) as exc:
                action()
            self.assertEqual(exc.exception.code, code)
            self.assertFalse(exc.exception.uncertain)
            self.assertEqual(exc.exception.diagnostics["endpoint"], "/fapi/v1/listenKey")
            self.assertEqual(exc.exception.diagnostics["method"], method)
            self.assertNotIn("SENSITIVE", repr(logs.output) + str(exc.exception))
            self.assertNotIn("委托", str(exc.exception))

    def test_drain_or_shutdown_cancels_stream_requests_before_sending(self):
        for stopped, draining in ((True, False), (False, True)):
            closed, ending = Event(), Event()
            if stopped:
                closed.set()
            if draining:
                ending.set()
            opener = OfflineExchange()
            client = BinanceExecution("test-key", "test-secret", opener=opener, stop_event=closed,
                                      entry_stop_event=ending)
            for action in (client.start_user_stream, client.keepalive_user_stream):
                with self.assertRaises(ExchangeRequestCancelled):
                    action()
            self.assertEqual(opener.requests, [])
