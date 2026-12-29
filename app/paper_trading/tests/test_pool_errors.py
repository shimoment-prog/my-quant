"""Exercise Binance not-found responses through the real HTTP connection pool."""
from http.client import HTTPResponse
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError
from app.paper_trading.backend.request_limits import RequestWeightBudget
from app.paper_trading.tests import test_live


MISSING = b'{"code":-2013,"msg":"Order does not exist."}'


def client_for(*bodies, env="demo", status=400, extra=0, keep_alive=True):
    class OfflineClient(BinanceExecution):
        budget = RequestWeightBudget()

    client = OfflineClient("test-key", "test-secret", env)
    connections = []
    for body in bodies:
        header = ("HTTP/1.1 %d Error\r\nContent-Length: %d\r\nConnection: %s\r\n"
                  "Retry-After: 10\r\n\r\n" %
                  (status, len(body) + extra, "keep-alive" if keep_alive else "close"))
        sock = Mock()
        sock.makefile.return_value = BytesIO(header.encode() + body)
        result = HTTPResponse(sock)
        result.begin()
        conn = Mock()
        conn.getresponse.return_value = result
        # Like http.client, closing the connection also closes its retained response.
        if not result.will_close:
            conn.close.side_effect = result.close
        connections.append(conn)
    client._http._factory = Mock(side_effect=connections)
    return client, connections


class ErrorHandlingTests(TestCase):
    def test_expected_miss_is_read_before_connection_cleanup(self):
        for env in ("demo", "production"):
            for keep_alive in (True, False):
                with self.subTest(env=env, keep_alive=keep_alive):
                    client, connections = client_for(MISSING, MISSING, env=env, keep_alive=keep_alive)
                    self.assertIsNone(client.query_algo("XRPUSDT", "task:stop"))
                    self.assertIsNone(client.query_order("XRPUSDT", "task:entry"))
                    for conn in connections:
                        conn.request.assert_called_once()
                        conn.close.assert_called_once()

    def test_missing_code_and_bad_responses_do_not_establish_absence(self):
        for status, body, extra in [(400, b"", 0), (400, b"{}", 0), (400, b"not json", 0),
                                    (400, MISSING, 5), (400, MISSING.ljust(8193), 0),
                                    (403, MISSING, 0), (503, MISSING, 0), (429, MISSING, 0)]:
            with self.subTest(status=status, length=len(body), extra=extra):
                client, (conn,) = client_for(body, status=status, extra=extra)
                with self.assertRaises(ExchangeError):
                    client.query_algo("XRPUSDT", "task:stop")
                conn.request.assert_called_once()
                if status == 429:
                    self.assertEqual(client.budget.snapshot()["status"], 429)

    def test_uncertain_protection_write_never_replayed_by_pool(self):
        client, (conn,) = client_for(b'{"code":-1007,"msg":"unknown"}', status=503)
        with self.assertRaises(ExchangeError) as error:
            client.protect("XRPUSDT", "SELL", None, "0.745", "STOP_MARKET", "task:stop")
        self.assertEqual(error.exception.code, -1007)
        self.assertTrue(error.exception.uncertain)
        conn.request.assert_called_once()

    def test_timeout_reading_error_body_keeps_the_rate_limit_headers(self):
        client, (conn,) = client_for(MISSING, status=429)
        conn.getresponse.return_value.read = Mock(side_effect=TimeoutError())
        with self.assertRaises(ExchangeError) as error:
            client.query_algo("XRPUSDT", "task:stop")
        self.assertIsNone(error.exception.code)
        self.assertEqual(error.exception.diagnostics["http_status"], 429)
        quota = client.budget.snapshot()
        self.assertEqual(quota["status"], 429)
        self.assertIsNotNone(quota["cooldown_until_ms"])
        conn.request.assert_called_once()
        conn.close.assert_called_once()

    def test_query_failure_does_not_submit_protection_and_emergency_exit_is_retained(self):
        fixture = test_live.LiveExecutionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        client, _ = client_for(b"not json", b"not json")
        fixture.market.query_algo.side_effect = client.query_algo

        def fill(*args):
            fixture.position_amount = "0.25"
            return {"status": "FILLED", "executedQty": "0.25", "avgPrice": "99.00",
                    "orderId": 44, "updateTime": fixture.now}

        fixture.market.ioc.side_effect = fill
        fixture.tick()
        fixture.market.protect.assert_not_called()
        fixture.market.reduce_market.assert_not_called()
        fixture.now += 8500
        fixture.tick()
        fixture.market.protect.assert_not_called()
        fixture.market.reduce_market.assert_called_once()
        self.assertEqual(fixture.service.tasks[fixture.task_id]["control"], "blocked")

    def test_both_protections_installed_once_after_expected_misses(self):
        fixture = test_live.LiveExecutionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        client, _ = client_for(MISSING, MISSING)
        fixture.market.query_algo.side_effect = client.query_algo
        fixture.open_protected_trade()
        kinds = [call.args[4] for call in fixture.market.protect.call_args_list]
        self.assertEqual(kinds, ["STOP_MARKET", "TAKE_PROFIT_MARKET"])
        fixture.market.reduce_market.assert_not_called()
