"""Offline checks for concurrent public reads used by live execution."""

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError
from app.paper_trading.tests.test_binance_execution import OfflineExchange, rejection, response
from app.paper_trading.tests.test_market import symbol_info


MODULE = "app.paper_trading.backend.binance_execution"
ROW = [0, "100", "105", "99", "102", "0", 59_999]
NEXT = [60_000, "102", "108", "101", "104", "0", 119_999]


def tiers(symbol="ETHUSDT", cap=5000):
    return {"symbol": symbol, "brackets": [
        {"notionalFloor": 0, "notionalCap": cap, "maintMarginRatio": "0.005"},
    ]}


class SharedReadTests(TestCase):
    def test_metadata_cached_per_client_and_copied_for_each_caller(self):
        data = {"symbols": [symbol_info("ETHUSDT"), symbol_info("BTCUSDT")]}
        opener = OfflineExchange(response(data), response(data))
        client = BinanceExecution("test-key", "test-secret", opener=opener)
        with patch(MODULE + ".time.monotonic", return_value=10) as now:
            with ThreadPoolExecutor(max_workers=4) as pool:
                rows = list(pool.map(client.filters, ["ETHUSDT", "BTCUSDT"] * 4))
            self.assertEqual(len(opener.requests), 1)
            rows[0]["filters"][0]["tickSize"] = "999"
            now.return_value = 1809
            rules = client.filters_many(["ETHUSDT", "BTCUSDT"])
            self.assertEqual(rules["ETHUSDT"]["filters"][0]["tickSize"], "0.10")
            self.assertEqual(len(opener.requests), 1)
            now.return_value = 1810
            client.filters("ETHUSDT")
            self.assertEqual(len(opener.requests), 2)
            separate = BinanceExecution("test-key", "test-secret", "production",
                                        opener=OfflineExchange(response({}), response(data)))
            with self.assertRaises(ExchangeError):
                separate.filters("ETHUSDT")
            self.assertEqual(separate.filters("ETHUSDT")["symbol"], "ETHUSDT")

    def test_brackets_shared_only_per_client_symbol_and_for_fifteen_minutes(self):
        opener = OfflineExchange(response([tiers()]), response(tiers("BTCUSDT")), response(tiers(cap=8000)))
        client = BinanceExecution("test-key", "test-secret", opener=opener)
        with patch(MODULE + ".time.monotonic", return_value=10) as now:
            with ThreadPoolExecutor(max_workers=4) as pool:
                rows = list(pool.map(client.brackets, ["ETHUSDT"] * 8))
            rows[0]["brackets"][0]["notionalCap"] = 1
            now.return_value = 909
            self.assertEqual(client.brackets("ETHUSDT"), tiers())
            self.assertEqual(client.brackets("BTCUSDT"), tiers("BTCUSDT"))
            self.assertEqual(len(opener.requests), 2)
            now.return_value = 910
            self.assertEqual(client.brackets("ETHUSDT"), tiers(cap=8000))
            self.assertEqual(client.brackets("BTCUSDT"), tiers("BTCUSDT"))
            self.assertEqual(len(opener.requests), 3)
            other = BinanceExecution("other", "key", opener=OfflineExchange(response(tiers(cap=12000))))
            self.assertEqual(other.brackets("ETHUSDT"), tiers(cap=12000))

    def test_invalid_responses_and_errors_are_not_cached(self):
        missing = {"symbols": [symbol_info("BTCUSDT")]}
        broken = {"symbols": [symbol_info("ETHUSDT", tick="0")]}
        good = {"symbols": [symbol_info("ETHUSDT")]}
        duplicate = {"symbols": good["symbols"] * 2}
        invalid_ratio = tiers()
        invalid_ratio["brackets"][0]["maintMarginRatio"] = "NaN"
        repeated_tier = tiers()
        repeated_tier["brackets"] *= 2
        bad_tiers = [tiers("BTCUSDT"), {"symbol": "ETHUSDT", "brackets": []}, invalid_ratio, tiers(cap=-10),
                     repeated_tier, [tiers(), tiers()]]
        opener = OfflineExchange(response(missing), response(broken), response(duplicate), response(good), TimeoutError(),
                                 *(response(item) for item in bad_tiers), response(tiers()))
        client = BinanceExecution("test-key", "test-secret", opener=opener)
        for _ in range(3):
            with self.assertRaises(ExchangeError):
                client.filters("ETHUSDT")
        self.assertEqual(client.filters("ETHUSDT"), good["symbols"][0])
        for _ in range(len(bad_tiers) + 1):
            with self.assertRaises(ExchangeError):
                client.brackets("ETHUSDT")
        self.assertEqual(client.brackets("ETHUSDT"), tiers())

    def test_invalidation_leverage_change_and_rejections_refresh_only_affected_symbol(self):
        for cause in ("configuration", "leverage", -1111, -2027, -4014):
            with self.subTest(cause=cause):
                data = {"symbols": [symbol_info("ETHUSDT"), symbol_info("BTCUSDT")]}
                new = {"symbols": [symbol_info("ETHUSDT", tick="0.001"), symbol_info("BTCUSDT")]}
                change = [] if cause == "configuration" else [
                    response({"leverage": 4}) if cause == "leverage" else rejection(400, cause)]
                opener = OfflineExchange(response(data), response(tiers()), response(tiers("BTCUSDT")),
                                         *change, response(new), response(tiers(cap=9000)))
                client = BinanceExecution("test-key", "test-secret", opener=opener)
                client.filters("ETHUSDT")
                client.brackets("ETHUSDT")
                client.brackets("BTCUSDT")
                if cause == "configuration":
                    client.invalidate_contract("ETHUSDT")
                elif cause == "leverage":
                    client.change_leverage("ETHUSDT", 4)
                else:
                    with self.assertRaises(ExchangeError):
                        client.ioc("ETHUSDT", "BUY", "0.001", "100", "test")
                self.assertEqual(client.filters("BTCUSDT"), data["symbols"][1])
                self.assertEqual(client.brackets("BTCUSDT"), tiers("BTCUSDT"))
                self.assertEqual(len(opener.requests), 3 + len(change))
                self.assertEqual(client.filters("ETHUSDT"), new["symbols"][0])
                self.assertEqual(client.brackets("ETHUSDT"), tiers(cap=9000))

    def test_refresh_racing_with_configuration_cannot_republish_old_rules(self):
        client = BinanceExecution("test-key", "test-secret", opener=OfflineExchange())
        for read, value in ((client.filters, {"symbols": [symbol_info("ETHUSDT")]}), (client.brackets, tiers())):
            started, release = threading.Event(), threading.Event()

            def fetch(*args, **kwargs):
                started.set()
                self.assertTrue(release.wait(2))
                return value

            with patch.object(client, "_request", side_effect=fetch) as request, ThreadPoolExecutor(1) as pool:
                old = pool.submit(read, "ETHUSDT")
                try:
                    self.assertTrue(started.wait(1))
                    client.invalidate_contract("ETHUSDT")
                finally:
                    release.set()
                with self.assertRaises(ExchangeError):
                    old.result()
                read("ETHUSDT")
                self.assertEqual(request.call_count, 2)

    def test_parallel_requests_lease_distinct_connections_and_reuse_them(self):
        barrier = threading.Barrier(2, timeout=2)
        client = BinanceExecution("test-key", "test-secret")

        class Connection:
            def __init__(self, *args, **kwargs):
                self.sock = Mock()

            def request(self, *args):
                barrier.wait()

            def getresponse(self):
                data = response({"worker": id(self)})
                data.length = 0
                data.will_close = False
                data.isclosed = lambda: True
                return data

            def close(self):
                self.sock = None

        def read(symbol):
            return [client.book(symbol)["worker"] for _ in range(2)]

        with patch.object(client._http, "_factory", side_effect=Connection) as build, \
                patch.object(client._http, "_usable", return_value=True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(read, ["ETHUSDT", "BTCUSDT"])
            self.assertEqual(build.call_count, 2)
            self.assertNotEqual(first[0], second[0])
            self.assertEqual({first[0], second[0]}, {first[1], second[1]})
            client._http.close()

    def test_recent_exchange_time_shared_without_advancing_past_close(self):
        opener = OfflineExchange(response({"serverTime": 119_950}), response([ROW, NEXT]), response([ROW, NEXT]),
                                 response({"serverTime": 120_001}), response([ROW, NEXT]),
                                 response({"serverTime": 121_000}), response([ROW, NEXT]))
        client = BinanceExecution("test-key", "test-secret", opener=opener)
        with patch(MODULE + ".time.monotonic", return_value=10) as now:
            self.assertEqual(len(client.klines("ETHUSDT", "1m")), 1)
            now.return_value = 10.01
            self.assertEqual(len(client.klines("BTCUSDT", "1m")), 1)
            now.return_value = 10.1
            self.assertEqual(len(client.klines("ETHUSDT", "1m")), 2)
            now.return_value = 10.4
            self.assertEqual(len(client.klines("ETHUSDT", "1m")), 2)
        self.assertEqual(len(opener.requests), 7)

    def test_mark_history_gets_fresh_time_if_cached_observation_is_too_old(self):
        opener = OfflineExchange(response({"serverTime": 60_001}), response([ROW]), response([ROW]),
                                 response({"serverTime": 60_100}), response([ROW, NEXT]))
        client = BinanceExecution("test-key", "test-secret", opener=opener)
        with patch(MODULE + ".time.monotonic", return_value=12):
            client.klines("ETHUSDT", "1m")
            self.assertEqual(client.mark_history("ETHUSDT", 0, 60_000), [ROW])
            self.assertEqual(client.mark_history("ETHUSDT", 0, 60_100), [ROW, NEXT])
        self.assertEqual(len(opener.requests), 5)

    def test_slow_time_request_does_not_block_other_symbols(self):
        started, release = threading.Event(), threading.Event()
        client = BinanceExecution("test-key", "test-secret", opener=OfflineExchange())

        def server_time():
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(2))
            return 60_002

        with patch.object(client, "server_time", side_effect=server_time), \
                patch(MODULE + "._CLOCK_SHARE_SECONDS", 0.01), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(client._candle_time)
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(pool.submit(client._candle_time).result(timeout=1), 60_002)
            finally:
                release.set()
            self.assertEqual(first.result(), 60_002)

    def test_cancel_after_request_budget_wait_skips_ioc_send(self):
        from app.paper_trading.backend.binance_execution import ExchangeRequestCancelled

        opener = OfflineExchange()
        client = BinanceExecution("test-key", "test-secret", opener=opener)
        allowed = threading.Event()
        allowed.set()
        with patch(MODULE + "._REQUEST_WEIGHT_BUDGET.acquire", side_effect=lambda *a, **kw: allowed.clear()):
            with self.assertRaises(ExchangeRequestCancelled):
                client.ioc("ETHUSDT", "BUY", 1, 100, "entry", before_send=allowed.is_set)
        self.assertEqual(len(opener.requests), 0)
