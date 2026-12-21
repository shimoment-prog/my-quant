"""Exercise the public transport offline, including stops during a blocked read."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend import live_socket


URL = "wss://example.invalid/stream?streams=ethusdt@bookTicker"
DATA = (1, b'{"stream":"ethusdt@bookTicker","data":{"s":"ETHUSDT"}}')
CLOSE = (8, b"")


def socket_with(*messages, status=101):
    sock = Mock()
    sock.getstatus.return_value = status
    sock.recv_data.side_effect = messages
    return sock


class PublicSocketTests(unittest.TestCase):
    def setUp(self):
        self.ws = SimpleNamespace(
            create_connection=Mock(), WebSocketTimeoutException=TimeoutError,
            ABNF=SimpleNamespace(OPCODE_CLOSE=8, OPCODE_PONG=10, OPCODE_TEXT=1))
        importer = patch.object(live_socket, "import_module", return_value=self.ws)
        self.import_ws = importer.start()
        self.addCleanup(importer.stop)
        self.data = Mock(return_value=True)
        self.disconnect = Mock()
        self.client = live_socket.PublicSocket(URL, self.data, self.disconnect)
        self.addCleanup(self.client.join, 1)
        self.addCleanup(self.client.stop)

    def run_attempts(self, *connections):
        self.ws.create_connection.side_effect = connections
        with patch.object(self.client._ending, "wait", side_effect=[False] * (len(connections) - 1) + [True]) as wait:
            self.client.run()
        self.assertEqual(self.disconnect.call_count, len(connections))
        return [args.args[0] for args in wait.call_args_list]

    def test_only_combined_text_reaches_callback_and_redirects_are_refused(self):
        redirect = socket_with(DATA, status=302)
        valid = socket_with((9, b""), (1, b"{"), (1, b"[]"), (1, b'{"data":1}'), DATA, CLOSE)
        self.run_attempts(redirect, valid)
        redirect.recv_data.assert_not_called()
        redirect.shutdown.assert_called_once()
        self.data.assert_called_once_with({"stream": "ethusdt@bookTicker", "data": {"s": "ETHUSDT"}})
        for request in self.ws.create_connection.call_args_list:
            self.assertEqual(request.args, (URL,))
            self.assertEqual(request.kwargs["redirect_limit"], 0)
            self.assertGreater(request.kwargs["timeout"], 0)
        valid.shutdown.assert_called_once()

    def test_backoff_is_bounded_and_resets_on_valid_data(self):
        delays = self.run_attempts(*[OSError()] * 7, socket_with(DATA, CLOSE))
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30, 1])

    def test_callback_failure_does_not_terminate_reconnect(self):
        self.disconnect.side_effect = [RuntimeError(), None]
        with self.assertLogs(live_socket.LOGGER, level="WARNING"):
            self.run_attempts(OSError(), socket_with(DATA, CLOSE))
        self.data.assert_called_once()

    def test_refuses_plaintext_and_userinfo(self):
        for url in ("ws://example.invalid/", "wss://name:password@example.invalid/"):
            with self.assertRaises(ValueError):
                live_socket.PublicSocket(url, self.data, self.disconnect)
        self.import_ws.assert_not_called()

    def test_timeout_on_rejected_frames_and_no_pong(self):
        rejected = socket_with(DATA, DATA)
        self.data.return_value = False
        with patch.object(live_socket, "monotonic", side_effect=[0, 1, 11]):
            self.run_attempts(rejected)
        rejected.recv_data.assert_called_once()
        self.disconnect.reset_mock()
        self.data.return_value = True
        silent = socket_with(DATA, TimeoutError(), DATA)
        with patch.object(live_socket, "monotonic", side_effect=[0, 1, 1, 21, 31]):
            self.run_attempts(silent)
        silent.ping.assert_called_once_with(live_socket.PING)
        self.assertEqual(silent.recv_data.call_count, 2)

    def test_matching_pong_keeps_feed_alive(self):
        active = socket_with(DATA, (10, live_socket.PING), DATA, CLOSE)
        with patch.object(live_socket, "monotonic", side_effect=[0, 1, 1, 21, 31, 31, 32]):
            self.run_attempts(active)
        self.assertEqual(self.data.call_count, 2)

    def test_stop_interrupts_receive_and_discards_late_frame(self):
        listening = threading.Event()
        aborted = threading.Event()

        def receive(**kwargs):
            listening.set()
            aborted.wait(3)
            return DATA

        sock = socket_with()
        sock.recv_data.side_effect = receive
        sock.abort.side_effect = aborted.set
        self.ws.create_connection.return_value = sock
        self.assertTrue(self.client.daemon)
        self.client.start()
        self.assertTrue(listening.wait(1))
        self.client.stop()
        self.client.join(1)
        self.assertFalse(self.client.is_alive())
        self.data.assert_not_called()
        self.disconnect.assert_called_once()
        sock.shutdown.assert_called_once()

    def test_missing_dependency_degrades_without_blocking_shutdown(self):
        self.import_ws.side_effect = ImportError()
        unavailable = threading.Event()
        self.disconnect.side_effect = unavailable.set
        self.client.start()
        self.assertTrue(unavailable.wait(1))
        self.client.stop()
        self.client.join(1)
        self.assertFalse(self.client.is_alive())
        self.ws.create_connection.assert_not_called()
