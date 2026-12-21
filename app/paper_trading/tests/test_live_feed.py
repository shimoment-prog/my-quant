"""Public combined-stream fixtures. No sockets, credentials or account data."""
import threading
import unittest
from decimal import Decimal
from unittest.mock import Mock

from app.paper_trading.backend.live_feed import LiveFeed

HOUR = 3_600_000
CLOSE = HOUR * 202
SYMBOL = "ETHUSDT"


def frame(kind, now, *, close=CLOSE, final=True, price="100", update=10):
    data = {"s": SYMBOL, "E": now}
    if kind == "book":
        stream = "ethusdt@depth20@100ms"
        data.update(e="depthUpdate", T=now, u=update, a=[[price, "10"]],
                    b=[[str(Decimal(price) - 1), "10"]])
    elif kind == "mark":
        stream = "ethusdt@markPrice@1s"
        data.update(e="markPriceUpdate", p=price, T=now + 99_999)
    else:
        stream = "ethusdt@kline_1h"
        data.update(e="kline", k=dict(s=SYMBOL, i="1h", x=final, t=close - HOUR, T=close - 1,
                                      o="98", h="100.1", l="97.9", c=price, v="100"))
    return {"stream": stream, "data": data}


class Readers:
    def __init__(self):
        self.sockets = []

    def __call__(self, url, on_data, on_disconnect):
        reader = Mock(url=url, push=on_data, disconnect=on_disconnect)
        self.sockets.append(reader)
        return reader

    def channel(self, kind):
        return next(r for r in reversed(self.sockets) if "/" + kind + "/stream?" in r.url)


class LiveFeedTests(unittest.TestCase):
    def setUp(self):
        self.now = CLOSE + 100
        self.readers = Readers()
        self.wake = threading.Event()
        self.feed = LiveFeed("demo", lambda: self.now, self.wake, self.readers)
        self.addCleanup(self.feed.stop)
        self.feed.sync([(SYMBOL, "1h"), (SYMBOL, "1h")])
        self.market = self.readers.channel("market")
        self.public = self.readers.channel("public")

    def test_routes_and_duplicate_subscriptions_and_removed_symbols(self):
        self.feed.sync([(SYMBOL, "1h")])
        self.assertEqual(len(self.readers.sockets), 2)
        self.assertTrue(self.public.url.startswith("wss://fstream.binancefuture.com/public/"))
        self.assertIn("ethusdt@markPrice@1s", self.market.url)
        self.assertNotIn("depth", self.market.url)
        self.assertEqual(self.feed.status()["streams"], 3)
        self.assertFalse(self.market.push(frame("book", self.now)))
        self.assertTrue(self.public.push(frame("book", self.now)))
        self.feed.sync([("BTCUSDT", "1h")])
        self.public.stop.assert_called_once()
        self.assertFalse(self.public.push(frame("book", self.now)))
        self.assertIsNone(self.feed.book(SYMBOL, 0))
        self.feed.sync([])
        self.assertEqual(self.feed.status()["streams"], 0)

    def test_only_contiguous_closed_bar_wakes_and_duplicates_do_not_retrigger(self):
        self.assertTrue(self.market.push(frame("bar", self.now, close=CLOSE + HOUR, final=False)))
        self.assertFalse(self.wake.is_set())
        self.assertIsNone(self.feed.bar(SYMBOL, "1h", CLOSE - HOUR, CLOSE))
        self.assertFalse(self.market.push(frame("bar", self.now, close=CLOSE + HOUR)))
        self.assertTrue(self.market.push(frame("bar", self.now)))
        self.assertTrue(self.wake.is_set())
        self.wake.clear()
        self.market.push(frame("bar", self.now))
        self.assertFalse(self.wake.is_set())
        self.assertEqual(self.feed.bar(SYMBOL, "1h", CLOSE - HOUR, CLOSE)["close"], "100")
        self.assertIsNone(self.feed.bar(SYMBOL, "1h", CLOSE - 2 * HOUR, CLOSE))
        self.now += 5001
        self.assertIsNone(self.feed.bar(SYMBOL, "1h", CLOSE - HOUR, CLOSE))

    def test_disconnect_invalidates_only_the_affected_channel(self):
        self.market.push(frame("mark", self.now))
        self.public.push(frame("book", self.now))
        self.public.disconnect()
        self.assertIsNone(self.feed.book(SYMBOL, 0))
        self.assertEqual(self.feed.mark(SYMBOL, 0)["time"], self.now)
        self.assertTrue(self.public.push(frame("book", self.now, update=1)))
        self.assertIsNotNone(self.feed.book(SYMBOL, 0))
        self.assertIsNone(self.feed.book(SYMBOL, self.now + 1))
        self.now += 1001
        self.assertIsNone(self.feed.book(SYMBOL, 0))
        self.now += 1500
        self.assertIsNone(self.feed.mark(SYMBOL, 0))

    def test_invalid_depth_or_wrong_symbol_cannot_be_used(self):
        for changes in (dict(s="BTCUSDT"), dict(a=[]), dict(a=[["100", "0"]]),
                        dict(a=[["100", "1"], ["100", "2"]]), dict(b=[["101", "2"]]),
                        dict(b=[["NaN", "10"]]), dict(T=CLOSE + 50000)):
            self.public.push(frame("book", self.now))
            bad = frame("book", self.now)
            bad["data"].update(changes)
            self.assertFalse(self.public.push(bad))
            self.assertIsNone(self.feed.book(SYMBOL, 0))

    def test_quote_wake_only_on_price_return_not_every_update(self):
        signal = dict(side="long", reference=100, expiry_ms=CLOSE + 60000)
        self.feed.watch("task", SYMBOL, signal, Decimal(101))
        self.public.push(frame("book", self.now, price="101"))
        self.public.push(frame("book", self.now, price="99", update=9))
        self.assertFalse(self.wake.is_set())
        self.assertEqual(self.feed.book(SYMBOL, 0)["asks"][0][0], "101")
        self.public.push(frame("book", self.now, price="100", update=11))
        self.assertTrue(self.wake.is_set())
        self.wake.clear()
        self.public.push(frame("book", self.now, price="100", update=12))
        self.assertFalse(self.wake.is_set())

    def test_batches_and_production_isolation(self):
        other = Readers()
        prod = LiveFeed("production", lambda: self.now, threading.Event(), other)
        self.addCleanup(prod.stop)
        prod.sync([(f"S{i}USDT", "1h") for i in range(50)])
        self.assertEqual(prod.status()["streams"], 150)
        for reader in other.sockets:
            self.assertTrue(reader.url.startswith("wss://fstream.binance.com/"))
            self.assertLessEqual(len(reader.url.split("?streams=")[1].split("/")), 48)
        self.market.push(frame("mark", self.now))
        self.assertIsNone(prod.mark(SYMBOL, 0))

    def test_late_push_can_complete_while_rest_is_still_waiting(self):
        from concurrent.futures import Future, ThreadPoolExecutor

        fallback = Future()
        fallback.set_running_or_notify_cancel()
        requested = threading.Event()

        def request():
            requested.set()
            return fallback

        with ThreadPoolExecutor(1) as pool:
            try:
                result = pool.submit(self.feed.candles, SYMBOL, "1h", CLOSE - HOUR, CLOSE, request)
                self.assertTrue(requested.wait(1))
                self.market.push(frame("bar", self.now))
                self.assertEqual(result.result(timeout=1)[0]["source"], "binance_ws")
                self.feed.acknowledge({(SYMBOL, "1h"): CLOSE})
                self.assertFalse(self.wake.is_set())
            finally:
                fallback.set_result([])

    def test_partial_feed_waits_only_for_confirmed_close_then_falls_back(self):
        from concurrent.futures import Future

        self.market.push(frame("bar", self.now, final=False))
        fallback = Future()
        fallback.set_result([])
        request = Mock(return_value=fallback)
        self.assertEqual(self.feed.candles(SYMBOL, "1h", CLOSE - HOUR, CLOSE, request), [])
        request.assert_called_once()
