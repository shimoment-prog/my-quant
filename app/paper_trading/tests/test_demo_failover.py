"""Offline checks for the bound USD-M demo account's alternate REST origin."""

import json
import os
import socket
import ssl
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, call, patch
from urllib.error import URLError

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.live import LiveService
from app.paper_trading.tests.test_binance_execution import OfflineExchange, read_params, rejection, response


MODULE = BinanceExecution.__module__
PRIMARY = "demo-fapi.binance.com"
BACKUP = "testnet.binancefuture.com"
ACCOUNT = {"assets": [{"asset": "USDT", "marginBalance": "100", "availableBalance": "100"}], "positions": []}


class DemoFailoverTests(unittest.TestCase):
    def setUp(self):
        budget = patch(MODULE + ".request_limits.DEMO")
        self.budget = budget.start()
        self.budget.snapshot.side_effect = lambda: {"generation": 0}
        self.addCleanup(budget.stop)

    def client(self, *results, **kwargs):
        self.opener = OfflineExchange(*results)
        client = BinanceExecution("SENSITIVE_KEY", "SENSITIVE_SECRET", opener=self.opener, **kwargs)
        client.enable_demo_failover()
        return client

    def hosts(self):
        return [req.host for req in self.opener.requests]

    def test_reset_rebuilds_signed_request_and_selects_backup_for_later_reads_and_writes(self):
        client = self.client(URLError(ConnectionResetError("SENSITIVE")), response(ACCOUNT),
                             response({"serverTime": 42}), response({"listenKey": "example"}),
                             response({}), response({"orderId": 4}))
        with patch(MODULE + ".time.time_ns", side_effect=[1000000000, 2000000000]), \
                self.assertLogs(MODULE, "INFO") as logs:
            self.assertEqual(client.account(), ACCOUNT)
        self.assertEqual(client.rest_route, "backup")
        self.assertNotIn("SENSITIVE", str(logs.output))
        self.assertNotIn("signature", str(logs.output))
        self.assertEqual(self.budget.acquire.call_args_list, [call(5, stop_event=None, priority=False, wait=False)] * 2)
        first, second = map(read_params, self.opener.requests)
        self.assertEqual((first["timestamp"], second["timestamp"]), ("1000", "2000"))
        self.assertNotEqual(first["signature"], second["signature"])
        self.assertEqual(client.server_time(), 42)
        self.assertEqual(client.start_user_stream(), "example")
        self.assertEqual(client.keepalive_user_stream(), "")
        self.assertEqual(client.ioc("ETHUSDT", "BUY", "1", "100", "test:entry"), {"orderId": 4})
        self.assertEqual(self.hosts(), [PRIMARY] + [BACKUP] * 5)
        self.assertTrue(all(req.type == "https" for req in self.opener.requests))
        self.assertIsNone(self.opener.requests[2].get_header("X-mbx-apikey"))

    def test_other_reads_can_retry_but_cannot_change_the_write_route(self):
        client = self.client(socket.gaierror(), response({"serverTime": 42}),
                             ConnectionRefusedError(), response([]), response({"orderId": 1}))
        self.assertEqual(client.server_time(), 42)
        self.assertEqual(client.open_orders("ETHUSDT"), [])
        self.assertEqual(client.rest_route, "primary")
        client.reduce_market("ETHUSDT", "BUY", "1", "test:exit")
        self.assertEqual(self.hosts(), [PRIMARY, BACKUP, PRIMARY, BACKUP, PRIMARY])

    def test_failed_primary_probe_observes_cooldown_then_recovers(self):
        client = self.client(TimeoutError(), response(ACCOUNT), response(ACCOUNT), ConnectionResetError(),
                             response(ACCOUNT), response(ACCOUNT), response(ACCOUNT), response({"serverTime": 42}))
        with patch(MODULE + ".time.monotonic", return_value=0) as clock:
            client.account()
            clock.return_value = 299
            client.account()
            clock.return_value = 300
            client.account()
            self.assertEqual(client.rest_route, "backup")
            clock.return_value = 599
            client.account()
            clock.return_value = 600
            client.account()
            self.assertEqual(client.rest_route, "primary")
            client.server_time()
        self.assertEqual(self.hosts(), [PRIMARY, BACKUP, BACKUP, PRIMARY, BACKUP, BACKUP, PRIMARY, PRIMARY])

    def test_backup_outage_can_recover_before_the_scheduled_probe(self):
        client = self.client(ConnectionResetError(), response(ACCOUNT), TimeoutError(), response(ACCOUNT))
        client.account()
        client.account()
        self.assertEqual(self.hosts(), [PRIMARY, BACKUP, BACKUP, PRIMARY])
        self.assertEqual(client.rest_route, "primary")

    def test_only_one_probe_and_no_lock_during_io(self):
        client = self.client(ConnectionResetError(), response(ACCOUNT))
        started, release = Event(), Event()

        def read(request, *, timeout):
            if request.host == PRIMARY:
                self.assertLessEqual(timeout, 2)
                started.set()
                self.assertTrue(release.wait(3))
            return response(ACCOUNT)

        with patch(MODULE + ".time.monotonic", return_value=0) as clock, ThreadPoolExecutor(2) as pool:
            client.account()
            clock.return_value = 300
            with patch.object(self.opener, "open", side_effect=read) as send:
                probe = pool.submit(client.account)
                try:
                    self.assertTrue(started.wait(2))
                    self.assertEqual(pool.submit(client.account).result(2), ACCOUNT)
                    self.assertEqual(client.rest_route, "backup")
                finally:
                    release.set()
                self.assertEqual(probe.result(2), ACCOUNT)
                self.assertEqual([item.args[0].host for item in send.call_args_list], [PRIMARY, BACKUP])
                self.assertEqual(client.rest_route, "primary")

    def test_late_response_does_not_undo_newer_route(self):
        client = self.client()
        started, release = Event(), Event()
        results = iter([TimeoutError(), started, TimeoutError(), ACCOUNT, TimeoutError(), ACCOUNT])

        def read(request, *, timeout):
            result = next(results)
            if result is started:
                started.set()
                self.assertTrue(release.wait(3))
            elif isinstance(result, Exception):
                raise result
            return response(ACCOUNT)

        with patch.object(self.opener, "open", side_effect=read), ThreadPoolExecutor(1) as pool:
            late = pool.submit(client.account)
            try:
                self.assertTrue(started.wait(2))
                client.account()
                self.assertEqual(client.rest_route, "backup")
                client.account()
                self.assertEqual(client.rest_route, "primary")
            finally:
                release.set()
            late.result(2)
            self.assertEqual(client.rest_route, "primary")

    def test_no_failover_on_http_api_data_or_tls_errors(self):
        for error in (rejection(302, -1000), rejection(403, -2015), rejection(429, -1003),
                      rejection(418, -1003), rejection(500, -1000), response({"code": -1022}),
                      response({}), response({"assets": [], "positions": []}),
                      URLError(ssl.SSLCertVerificationError("SENSITIVE"))):
            with self.subTest(error=type(error)):
                client = self.client(error)
                with self.assertRaises(ExchangeError):
                    client.account()
                self.assertEqual(self.hosts(), [PRIMARY])
                self.assertEqual(client.rest_route, "primary")
        self.assertEqual([c.args[1] for c in self.budget.observe.call_args_list if c.args[1] in (429, 418)], [429, 418])

    def test_both_routes_failed_or_malformed_backup_do_not_switch(self):
        for result in (TimeoutError(), response({"positions": []}), rejection(401, -2015),
                       response(dict(ACCOUNT, positions=[{"notional": "NaN"}])),
                       response(dict(ACCOUNT, assets=[{"asset": "USDT"}]))):
            client = self.client(ConnectionResetError(), result)
            with self.assertRaises(ExchangeError) as error:
                client.account()
            self.assertEqual(error.exception.diagnostics["rest_route"], "backup")
            self.assertEqual(self.hosts(), [PRIMARY, BACKUP])
            self.assertEqual(client.rest_route, "primary")

    def test_shutdown_after_first_attempt_cancels_retry(self):
        stop = Event()
        client = self.client(stop_event=stop)

        def reset(request, *, timeout):
            stop.set()
            raise ConnectionResetError()

        with patch.object(self.opener, "open", side_effect=reset) as send, \
                self.assertRaises(ExchangeRequestCancelled):
            client.account()
        self.assertEqual(send.call_count, 1)

    def test_never_replay_trading_or_listen_key_writes_on_either_host(self):
        check = Mock(return_value=True)
        for backup in (False, True):
            for method, args in (("ioc", ("ETHUSDT", "BUY", "1", "100", "test:entry")),
                                 ("protect", ("ETHUSDT", "SELL", None, "80", "STOP_MARKET", "test:stop")),
                                 ("cancel_algo", ("ETHUSDT", "test:stop")),
                                 ("reduce_market", ("ETHUSDT", "SELL", "1", "test:exit")),
                                 ("change_leverage", ("ETHUSDT", 5)),
                                 ("start_user_stream", ()), ("keepalive_user_stream", ())):
                with self.subTest(method=method, backup=backup):
                    prefix = [ConnectionResetError(), response(ACCOUNT)] if backup else []
                    client = self.client(*prefix, TimeoutError())
                    if backup:
                        client.account()
                    with self.assertRaises(ExchangeError) as error:
                        getattr(client, method)(*args, **({"before_send": check} if method == "ioc" else {}))
                    self.assertEqual(error.exception.uncertain, "user_stream" not in method)
                    self.assertEqual(self.hosts(), [PRIMARY, BACKUP, BACKUP] if backup else [PRIMARY])
        self.assertEqual(check.call_count, 2)

    def test_production_and_unbound_clients_have_no_alternate_origin(self):
        for env, host in (("production", "fapi.binance.com"), ("demo", PRIMARY)):
            opener = OfflineExchange(ConnectionResetError())
            client = BinanceExecution("test", "secret", env, opener=opener)
            if env == "production":
                with self.assertRaises(ValueError):
                    client.enable_demo_failover()
            with self.assertRaises(ExchangeError):
                client.account()
            self.assertIsNone(client.rest_route)
            self.assertEqual([req.host for req in opener.requests], [host])

    def test_service_binds_only_its_own_key_and_exposes_route_without_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "QUANT_LIVE_API_KEY": "", "QUANT_LIVE_API_SECRET": "", "QUANT_LIVE_ENV": "demo"}):
            vault = Mock(supported=True)
            vault.load.return_value = None
            service = LiveService(Path(tmp), Mock(), vault=vault)
            try:
                creds = ("SENSITIVE_KEY", "SENSITIVE_SECRET")
                offline = OfflineExchange(response(ACCOUNT), ConnectionResetError(), response(ACCOUNT))
                with patch.object(BinanceExecution, "_open", side_effect=offline.open):
                    self.assertIsNone(service._execution_client(creds, "demo").rest_route)
                    service.api_connection({"api_key": creds[0], "api_secret": creds[1]}, save=True)
                    self.assertEqual(service.snapshot()["rest_route"], "primary")
                    service.exchange.account()
                    view = service.snapshot()
                    self.assertEqual(view["rest_route"], "backup")
                    self.assertNotIn("SENSITIVE", json.dumps(view))
                    self.assertEqual(service._execution_client(creds, "demo").rest_route, "primary")
                    self.assertIsNone(service._execution_client(("other", "key"), "demo").rest_route)
                    self.assertIsNone(service._execution_client(creds, "production").rest_route)
            finally:
                service.close()

    def test_new_key_never_uses_backup_until_primary_probe_passes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "QUANT_LIVE_API_KEY": "", "QUANT_LIVE_API_SECRET": "", "QUANT_LIVE_ENV": "demo"}):
            vault = Mock(supported=True)
            vault.load.return_value = None
            service = LiveService(Path(tmp), Mock(), vault=vault)
            try:
                opener = OfflineExchange(ConnectionResetError())
                with patch.object(BinanceExecution, "_open", side_effect=opener.open):
                    status = service.api_connection({"api_key": "new", "api_secret": "test"}, save=True)
                self.assertEqual(status["status"], "unavailable")
                self.assertEqual([req.host for req in opener.requests], [PRIMARY])
                vault.store.assert_not_called()
                self.assertIsNone(service.exchange)
            finally:
                service.close()
