"""Offline USD-M settlement history checks."""
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError
from app.paper_trading.tests.test_binance_execution import OfflineExchange, read_params, response


def settlement(stamp, rate="0.00010000"):
    return {"symbol": "ETHUSDT", "fundingTime": stamp, "fundingRate": rate, "markPrice": "1375.45000000"}


class FundingRateTests(unittest.TestCase):
    def test_unsigned_endpoint_and_environment_sorted_inclusive_signed_rates(self):
        rows = [settlement(100, "-0.00009001"), settlement(150, "0"), settlement(200)]
        for environment, host in (("demo", "demo-fapi.binance.com"), ("production", "fapi.binance.com")):
            with self.subTest(environment=environment):
                exchange = OfflineExchange(response(rows[::-1]))
                client = BinanceExecution("key", "secret", environment, opener=exchange)
                self.assertEqual(client.funding_rates("ETHUSDT", 100, 200), rows)
                request, = exchange.requests
                url = urlsplit(request.full_url)
                self.assertEqual((request.get_method(), url.scheme, url.netloc, url.path),
                                 ("GET", "https", host, "/fapi/v1/fundingRate"))
                self.assertNotIn("x-mbx-apikey", [k.lower() for k, _ in request.header_items()])
                self.assertEqual(read_params(request), {"symbol": "ETHUSDT", "startTime": "100",
                                                        "endTime": "200", "limit": "1000"})

    def test_pagination_advances_one_millisecond_without_assuming_settlement_interval(self):
        rows = [settlement(100), settlement(160), settlement(250)]
        exchange = OfflineExchange(response(rows[:2]), response(rows[2:]))
        client = BinanceExecution("key", "secret", opener=exchange)
        with patch("app.paper_trading.backend.binance_execution._HISTORY_LIMIT", 2):
            self.assertEqual(client.funding_rates("ETHUSDT", 100, 250), rows)
        self.assertEqual([read_params(r)["startTime"] for r in exchange.requests], ["100", "161"])

    def test_empty_window_and_invalid_request(self):
        exchange = OfflineExchange(response([]))
        client = BinanceExecution("key", "secret", opener=exchange)
        self.assertEqual(client.funding_rates("ETHUSDT", 100, 100), [])
        for args in (("ETHUSDT", 100, 99), ("ETHUSDT", -1, 100), ("bad", 100, 200)):
            with self.assertRaises(ExchangeError):
                client.funding_rates(*args)
        self.assertEqual(len(exchange.requests), 1)

    def test_wrong_contract_duplicates_overflow_and_unusable_quotes_fail_closed(self):
        row = settlement(150)
        cases = [[row, row], [None], [settlement(99)], [settlement(201)], [settlement(i) for i in range(1001)]]
        for field, value in (("symbol", "BTCUSDT"), ("fundingTime", True), ("fundingTime", 100.5),
                             ("fundingRate", "NaN"), ("fundingRate", True), ("fundingRate", "1e99"),
                             ("markPrice", None), ("markPrice", ""), ("markPrice", "0"),
                             ("markPrice", "-1"), ("markPrice", "1e-999")):
            cases.append([{**row, field: value}])
        for idx, rows in enumerate(cases):
            exchange = OfflineExchange(response(rows))
            client = BinanceExecution("key", "secret", opener=exchange)
            with self.subTest(case=idx), self.assertLogs(BinanceExecution.__module__, "WARNING"), \
                    self.assertRaises(ExchangeError) as raised:
                client.funding_rates("ETHUSDT", 100, 200)
            self.assertEqual(raised.exception.diagnostics["error_type"], "invalid_response")
            self.assertFalse(raised.exception.uncertain)
