"""Offline verification of daily aggregate trades and recovery source selection."""

import hashlib
import io
import unittest
import urllib.error
import zipfile
from unittest.mock import call, patch

from app.paper_trading.backend.market import BinancePublicClient, MarketDataError, _AggTradeWindowExpired
from app.paper_trading.backend.trade_archive import DAY_MS, TradeArchiveUnavailable, iter_daily_agg_trades


ARCHIVE_URLOPEN = "app.paper_trading.backend.trade_archive.urllib.request.urlopen"
HEADER = "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"


def csv_row(trade_id, timestamp_ms):
    return f"{trade_id},0.00012500,1.250,1,2,{timestamp_ms},false"


def archive_responses(rows, *, header=HEADER, checksum=None):
    contents = io.BytesIO()
    with zipfile.ZipFile(contents, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("DOGEUSDT-aggTrades-1970-01-02.csv", "\n".join([header, *rows, ""]))
    data = contents.getvalue()
    digest = hashlib.sha256(data).hexdigest() if checksum is None else checksum
    return [io.BytesIO(f"{digest}  DOGEUSDT-aggTrades-1970-01-02.zip\n".encode()), io.BytesIO(data)]


def archive_not_found():
    return urllib.error.HTTPError("https://data.binance.vision/", 404, "Not Found", {}, None)


class TradeArchiveTests(unittest.TestCase):
    def test_archive_preserves_price_quantity_and_distinct_trades_at_the_same_time(self):
        timestamp = DAY_MS + 5
        responses = archive_responses([csv_row(20, timestamp), csv_row(21, timestamp)])
        with patch(ARCHIVE_URLOPEN, side_effect=responses) as opened:
            quotes = list(iter_daily_agg_trades("DOGEUSDT", DAY_MS, timeout=15))

        self.assertEqual([quote["trade_id"] for quote in quotes], [20, 21])
        for quote in quotes:
            self.assertEqual(quote["timestamp_ms"], timestamp)
            self.assertEqual(quote["event_time_ms"], timestamp)
            self.assertEqual(quote["price"], "0.00012500")
            self.assertEqual(quote["quantity"], "1.250")
            self.assertEqual(quote["source"], "binance_daily_agg_trades")
        url = "https://data.binance.vision/data/futures/um/daily/aggTrades/DOGEUSDT/DOGEUSDT-aggTrades-1970-01-02.zip"
        self.assertEqual([request.args[0].full_url for request in opened.call_args_list], [url + ".CHECKSUM", url])
        self.assertEqual([request.kwargs["timeout"] for request in opened.call_args_list], [15, 15])

    def test_archive_rejects_a_wrong_checksum_before_yielding(self):
        responses = archive_responses([csv_row(20, DAY_MS)], checksum="0" * 64)
        with patch(ARCHIVE_URLOPEN, side_effect=responses):
            with self.assertRaisesRegex(MarketDataError, "SHA-256 mismatch"):
                next(iter_daily_agg_trades("DOGEUSDT", DAY_MS, timeout=15))

    def test_archive_rejects_invalid_schema_and_rows_outside_the_utc_day(self):
        cases = [
            (archive_responses([csv_row(20, DAY_MS)], header="unexpected,header"), "invalid CSV header"),
            (archive_responses(["20,1,2"]), "invalid trade row"),
            (archive_responses([csv_row(20, 2 * DAY_MS)]), "invalid trade time"),
        ]
        for responses, error in cases:
            with self.subTest(error=error), patch(ARCHIVE_URLOPEN, side_effect=responses):
                with self.assertRaisesRegex(MarketDataError, error):
                    next(iter_daily_agg_trades("DOGEUSDT", DAY_MS, timeout=15))

    def test_archive_rejects_duplicate_ids_and_missing_ids(self):
        for duplicate_or_gap in [20, 22]:
            with self.subTest(trade_id=duplicate_or_gap):
                responses = archive_responses([csv_row(20, DAY_MS), csv_row(duplicate_or_gap, DAY_MS)])
                with patch(ARCHIVE_URLOPEN, side_effect=responses):
                    quotes = iter_daily_agg_trades("DOGEUSDT", DAY_MS, timeout=15)
                    self.assertEqual(next(quotes)["trade_id"], 20)
                    with self.assertRaisesRegex(MarketDataError, "ID gap or duplicate"):
                        next(quotes)

    def test_unpublished_checksum_or_zip_are_reported_as_unavailable(self):
        checksum, _ = archive_responses([csv_row(20, DAY_MS)])
        for responses in [[archive_not_found()], [checksum, archive_not_found()]]:
            with self.subTest(download_count=len(responses)), patch(ARCHIVE_URLOPEN, side_effect=responses):
                with self.assertRaisesRegex(TradeArchiveUnavailable, "DOGEUSDT 1970-01-02 UTC"):
                    next(iter_daily_agg_trades("DOGEUSDT", DAY_MS, timeout=15))


class HybridRecoveryTests(unittest.TestCase):
    @staticmethod
    def rest_trade(trade_id, timestamp_ms):
        return {"trade_id": trade_id, "timestamp_ms": timestamp_ms, "price": "0.000125",
                "quantity": "1.25", "source": "rest_agg_trades"}

    def test_large_gap_joins_archive_and_rest_without_replaying_the_overlap(self):
        start, end = DAY_MS + 100, 2 * DAY_MS + 100
        latest = self.rest_trade(10_500, end + 2)
        next_page = [self.rest_trade(102, start), self.rest_trade(103, end), self.rest_trade(104, end + 1)]
        responses = archive_responses([csv_row(101, start), csv_row(102, start)])
        client = BinancePublicClient()
        with patch.object(client, "agg_trades", side_effect=[[latest], next_page]) as rest, \
                patch(ARCHIVE_URLOPEN, side_effect=responses):
            quotes = list(client.iter_agg_trades("DOGEUSDT", start, end, after_id=100))

        self.assertEqual([quote["trade_id"] for quote in quotes], [101, 102, 103])
        self.assertEqual([quote["source"] for quote in quotes],
                         ["binance_daily_agg_trades", "binance_daily_agg_trades", "rest_agg_trades"])
        self.assertTrue(all(quote["historical"] for quote in quotes))
        self.assertEqual(rest.call_args_list, [call("DOGEUSDT", limit=1, stop_event=None),
                                              call("DOGEUSDT", from_id=102, stop_event=None)])

    def test_large_recent_gap_uses_rest_when_the_archive_is_unpublished(self):
        start, end = DAY_MS + 100, 2 * DAY_MS + 100
        latest = self.rest_trade(10_500, end + 2)
        page = [self.rest_trade(101, end), self.rest_trade(102, end + 1)]
        client = BinancePublicClient()
        with patch.object(client, "agg_trades", side_effect=[[latest], page]) as rest, \
                patch(ARCHIVE_URLOPEN, side_effect=archive_not_found()) as opened:
            quotes = list(client.iter_agg_trades("DOGEUSDT", start, end, after_id=100))

        self.assertEqual([quote["trade_id"] for quote in quotes], [101])
        self.assertEqual(rest.call_args.kwargs["from_id"], 101)
        opened.assert_called_once()

    def test_expired_rest_range_and_unpublished_archive_leave_the_gap_unresolved(self):
        start, end = DAY_MS + 100, 3 * DAY_MS + 101
        latest = self.rest_trade(10_500, end)
        client = BinancePublicClient()
        with patch.object(client, "agg_trades", side_effect=[[latest], _AggTradeWindowExpired()]), \
                patch(ARCHIVE_URLOPEN, side_effect=archive_not_found()):
            with self.assertRaisesRegex(TradeArchiveUnavailable, "DOGEUSDT 1970-01-02 UTC"):
                list(client.iter_agg_trades("DOGEUSDT", start, end, after_id=100))


if __name__ == "__main__":
    unittest.main()
