"""Private account transport tests. No network, credentials or real clocks."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from app.paper_trading.backend import live_user_socket as transport
from app.paper_trading.tests.test_live_socket import socket_with, CLOSE


KEY = "offline-Account_Key"
DATA = (1, b'{"e":"ACCOUNT_UPDATE","a":{"P":[]}}')
PONG = (10, transport.PING)


class UserSocketTests(unittest.TestCase):
    def setUp(self):
        self.ws = SimpleNamespace(
            create_connection=Mock(), isEnabledForTrace=Mock(return_value=False),
            WebSocketTimeoutException=TimeoutError,
            ABNF=SimpleNamespace(OPCODE_CLOSE=8, OPCODE_PONG=10, OPCODE_TEXT=1))
        importer = patch.object(transport, "import_module", return_value=self.ws)
        self.importer = importer.start()
        self.addCleanup(importer.stop)
        self.exchange = Mock(environment="demo")
        self.exchange.start_user_stream.return_value = KEY
        self.exchange.keepalive_user_stream.return_value = KEY
        self.data, self.status = Mock(), Mock()
        self.client = transport.UserSocket(self.exchange, self.data, self.status)
        self.addCleanup(self.client.join, 1)
        self.addCleanup(self.client.stop)

    def attempts(self, *connections):
        self.ws.create_connection.side_effect = connections
        with patch.object(self.client._ending, "wait", side_effect=[False] * (len(connections) - 1) + [True]) as wait:
            self.client.run()
        return [args.args[0] for args in wait.call_args_list]

    def test_isolated_endpoints_no_redirects_and_unwrapped_events(self):
        redirect = socket_with(DATA, status=302)
        wrapped = (1, b'{"stream":"offline-Account_Key","data":{"e":"ORDER_TRADE_UPDATE"}}')
        self.attempts(redirect, socket_with(DATA, wrapped, CLOSE))
        redirect.recv_data.assert_not_called()
        self.assertEqual(self.status.call_args_list, [call(False), call(True), call(False)])
        self.assertEqual(self.data.call_args_list, [call({"e": "ACCOUNT_UPDATE", "a": {"P": []}}),
                                                   call({"e": "ORDER_TRADE_UPDATE"})])
        for request in self.ws.create_connection.call_args_list:
            self.assertEqual(request.args, (f"wss://fstream.binancefuture.com/private/ws/{KEY}",))
            self.assertEqual(request.kwargs["redirect_limit"], 0)
            self.assertEqual(request.kwargs["http_no_proxy"], ["*"])
        self.exchange.environment = "production"
        self.client = transport.UserSocket(self.exchange, self.data, self.status)
        self.attempts(socket_with(CLOSE))
        self.assertEqual(self.ws.create_connection.call_args.args, (f"wss://fstream.binance.com/private/ws/{KEY}",))
        self.exchange.environment = "unknown"
        with self.assertRaises(KeyError):
            transport.UserSocket(self.exchange, self.data, self.status)

    def test_expiry_shutdown_or_bad_frame_reopens_with_fresh_key(self):
        expired = (1, b'{"e":"listenKeyExpired","listenKey":"offline-Account_Key"}')
        unexpected = (1, b'{"stream":"wrong","data":{"e":"ACCOUNT_UPDATE"}}')
        failures = [expired, (1, b'{"e":"serverShutdown"}'), unexpected, (1, b"["), (1, b"[]"), (1, b"x" * 524289)]
        self.exchange.start_user_stream.side_effect = [KEY] * len(failures) + ["next"]
        sockets = [socket_with(frame, DATA) for frame in failures]
        self.attempts(*sockets, socket_with(DATA, CLOSE))
        self.assertTrue(self.ws.create_connection.call_args.args[0].endswith("/next"))
        self.data.assert_called_once()
        for sock in sockets:
            sock.shutdown.assert_called_once()
            sock.recv_data.assert_called_once()

    def test_missing_dependency_trace_and_untrusted_keys_do_not_connect(self):
        self.importer.side_effect = ImportError()
        self.attempts(None)
        self.importer.side_effect = None
        self.ws.isEnabledForTrace.return_value = True
        self.attempts(None)
        self.exchange.start_user_stream.assert_not_called()
        self.ws.isEnabledForTrace.return_value = False
        for key in ("", None, "/other", "name?key=a", "a\nb", "k" * 513):
            self.exchange.start_user_stream.return_value = key
            self.attempts(None)
        self.ws.create_connection.assert_not_called()
        self.assertNotIn(call(True), self.status.call_args_list)

    def test_backoff_is_bounded_and_logs_omit_credentials(self):
        with self.assertLogs(transport.LOGGER, level="DEBUG") as logs:
            delays = self.attempts(*[OSError(KEY)] * 7, socket_with(DATA, CLOSE))
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30, 1])
        self.assertNotIn(KEY, "".join(logs.output))

    def test_quiet_connection_survives_until_unanswered_ping(self):
        silent = socket_with(TimeoutError(), PONG, PONG, (10, b"wrong-pong"), DATA)
        with patch.object(transport, "monotonic", side_effect=[0, 1, 20, 40, 60, 70]):
            self.attempts(silent)
        self.assertEqual(silent.ping.call_args_list, [call(transport.PING)] * 3)
        self.data.assert_not_called()
        self.assertEqual(self.status.call_args_list, [call(True), call(False)])

    def test_renewal_does_not_block_events_and_changed_keys_invalidate_lease(self):
        for result, should_fail in [(KEY, False), ("", False), ("replacement", True), (OSError(), True)]:
            with self.subTest(result=result):
                failure = threading.Event()
                self.exchange.keepalive_user_stream.side_effect = [result]
                self.client._renew(KEY, failure)
                self.assertEqual(failure.is_set(), should_fail)
        self.exchange.keepalive_user_stream.reset_mock()
        started, release = threading.Event(), threading.Event()

        def slow_renewal():
            started.set()
            release.wait(3)
            return KEY

        self.exchange.keepalive_user_stream.side_effect = slow_renewal
        self.data.side_effect = lambda event: release.set()
        try:
            with patch.object(transport, "monotonic", side_effect=[0, 1499, 1500, 1501]):
                self.attempts(socket_with(PONG, DATA, CLOSE))
            self.assertTrue(started.wait(1))
            self.assertTrue(release.is_set())
            self.exchange.keepalive_user_stream.assert_called_once_with()
        finally:
            release.set()

    def test_stop_interrupts_recv_and_discards_late_frames(self):
        entered, released = threading.Event(), threading.Event()

        def receive(**kwargs):
            entered.set()
            released.wait(3)
            return DATA

        sock = socket_with()
        sock.recv_data.side_effect = receive
        sock.abort.side_effect = released.set
        self.ws.create_connection.return_value = sock
        self.assertTrue(self.client.daemon)
        self.client.start()
        self.assertTrue(entered.wait(1))
        self.client.stop()
        self.client.join(1)
        self.assertFalse(self.client.is_alive())
        self.data.assert_not_called()
        self.assertEqual(self.status.call_args_list, [call(True), call(False)])
        sock.shutdown.assert_called_once()
