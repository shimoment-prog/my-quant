"""Offline checks for production-to-paper market data sharing."""
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from app.paper_trading.backend.binance_execution import BinanceExecution
from app.paper_trading.backend.live import LiveService
from app.paper_trading.backend.live_feed import LiveFeed
from app.paper_trading.backend.market import BinancePublicClient, MarketDataError, MarketFeed
from app.paper_trading.backend.production_market import ProductionMarket, SharedFeed
from app.paper_trading.tests import test_market, test_service
from app.paper_trading.tests.test_live_feed import Readers, frame, HOUR, CLOSE, SYMBOL
from app.paper_trading.tests.test_binance_execution import OfflineExchange, response

KEY = SYMBOL, "1h"


def candle(n, price=100):
    return dict(test_service.bar(n, closed=price, step=HOUR), indicators={"test": 1})


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("event not received")
        time.sleep(.005)


class ProductionTests(unittest.TestCase):
    def setUp(self):
        self.now = CLOSE + 100
        self.events = []
        self.trades = []
        self.readers = Readers()
        self.market = ProductionMarket(clock=lambda: self.now, socket_factory=self.readers,
                                       trade_factory=self.trade_reader)
        self.addCleanup(self.market.close)

    def trade_reader(self, symbol, interval, callback, **opts):
        self.assertTrue(opts["trades_only"])
        reader = Mock(callback=callback)
        reader.start.side_effect = lambda: callback("connection", {"status": "connected", "source": "binance_ws"})
        self.trades.append(reader)
        return reader

    def attach(self, key=KEY, callback=None):
        sub = SharedFeed(*key, callback or (lambda k, d: self.events.append((k, d))), self.market)
        sub.start()
        self.addCleanup(sub.stop)
        return sub

    def test_one_kline_and_one_trade_subscription_across_intervals(self):
        self.market.follow({KEY: [candle(201)]})
        a = self.attach()
        b = self.attach((SYMBOL, "5m"))
        wait_for(lambda: len(self.readers.sockets) == 1 and len(self.events) >= 2)
        self.assertEqual(len(self.trades), 1)
        self.assertIn("ethusdt@kline_5m", self.readers.sockets[0].url)
        self.assertEqual(self.market.status()["shared"], ["ETHUSDT 1h"])
        self.trades[0].callback("quote", test_service.trade_quote(100, CLOSE + 2, 1))
        wait_for(lambda: sum(k == "quote" for k, _ in self.events) == 2)
        a.stop()
        self.trades[0].stop.assert_not_called()
        b.stop()
        self.trades[0].stop.assert_called_once()
        self.assertEqual(self.market.status()["trade_streams"], 0)

    def test_stream_switch_invalidates_late_reader_and_stays_independent(self):
        self.attach()
        wait_for(lambda: len(self.readers.sockets) == 1)
        old = self.readers.sockets[0]
        self.market.follow({KEY: [candle(200)]})
        wait_for(lambda: old.stop.called)
        old.push(frame("bar", self.now, price="99"))
        self.market.committed(KEY, [candle(200), candle(201, 101)])
        self.market.committed(KEY, [candle(200), candle(201, 101)])
        wait_for(lambda: any(k == "bar" for k, d in self.events))
        self.assertEqual([d["close"] for k, d in self.events if k == "bar"], ["101"])
        self.market.follow({})
        wait_for(lambda: len(self.readers.sockets) == 2)
        self.assertEqual(len(self.trades), 1)
        self.assertEqual(self.market.status()["extra"], ["ETHUSDT 1h"])

    def test_live_commit_beats_conflicting_frame_and_demo_is_invisible(self):
        self.market.follow({KEY: [candle(200)]})
        self.attach()
        for env in ("demo", "production"):
            readers = Readers()
            feed = LiveFeed(env, lambda: self.now, threading.Event(), readers, production_market=self.market)
            self.addCleanup(feed.stop)
            feed.sync([KEY])
            ws = readers.channel("market")
            self.assertTrue(ws.push(frame("bar", self.now, close=CLOSE + HOUR, price="99", final=False)))
            self.assertTrue(ws.push(frame("bar", self.now, price="98")))
            self.assertIsNotNone(feed.bar(*KEY, CLOSE - HOUR, CLOSE))
        self.market.committed(KEY, [candle(200), candle(201, 102)])
        wait_for(lambda: any(k == "bar" for k, _ in self.events))
        self.assertEqual([(k, data["close"]) for k, data in self.events if k != "connection"],
                         [("partial", "99"), ("bar", "102")])
        self.assertNotIn("indicators", self.events[-1][1])

    def test_missing_live_close_never_fetches_an_independent_candle(self):
        self.market.follow({KEY: [candle(200)]})
        with patch.object(BinancePublicClient, "klines") as read:
            with self.assertRaisesRegex(MarketDataError, "正式"):
                self.market.klines(*KEY, start_ms=CLOSE - HOUR, end_ms=CLOSE - 1)
            self.market.committed(KEY, [candle(200), candle(201, 103)])
            result = self.market.klines(*KEY, start_ms=CLOSE - HOUR, end_ms=CLOSE - 1)
            result[0]["close"] = "0"
            again = self.market.klines(*KEY, start_ms=CLOSE - HOUR, end_ms=CLOSE - 1)
            self.assertEqual(again[0]["close"], "103")
            self.assertNotIn("indicators", again[0])
            read.assert_not_called()

    def test_replay_only_queries_missing_prefix_and_never_uses_partial(self):
        self.market.follow({KEY: [candle(200), candle(201)]})
        with patch.object(BinancePublicClient, "klines", return_value=[candle(199)]) as read:
            result = self.market.klines(*KEY, limit=1500, start_ms=199 * HOUR, end_ms=CLOSE - 1)
            read.assert_called_once_with(*KEY, 1500, 199 * HOUR, 200 * HOUR - 1)
            self.assertEqual([r["open_time_ms"] // HOUR for r in result], [199, 200, 201])
        self.assertEqual(self.market.status()["reused_bars"], 2)

    def test_paper_delivery_block_does_not_block_live_or_lose_a_commit(self):
        entered, resume = threading.Event(), threading.Event()
        def deliver(kind, data):
            entered.set()
            resume.wait(4)
        self.market.follow({KEY: [candle(200)]})
        self.attach(callback=deliver)
        self.addCleanup(resume.set)
        self.assertTrue(entered.wait(1))
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.market.before_quote, KEY, 201 * HOUR)
            pool.submit(self.market.committed, KEY, [candle(200), candle(201)]).result(timeout=.5)
            self.assertEqual(pending.result(timeout=.5)["close"], "100")
        resume.set()

    def test_shared_public_metadata_and_clock_do_not_require_a_paper_http_call(self):
        data = {"symbols": [test_market.symbol_info(SYMBOL)]}
        origin = OfflineExchange(response(data), response({"serverTime": CLOSE + 100}))
        client = BinanceExecution("key", "secret", "production", opener=origin)
        client.production_market = self.market
        client.filters(SYMBOL)
        client.server_time()
        with patch.object(BinancePublicClient, "_get", side_effect=AssertionError("duplicate request")):
            self.assertEqual(self.market.filters(SYMBOL)["tick_size"], "0.10")
            self.assertEqual(self.market.server_time(), CLOSE + 100)
        self.assertEqual(len(origin.requests), 2)
        for req in origin.requests:
            self.assertNotIn("signature", req.full_url)

    def test_trade_only_rest_fallback_skips_clock_and_bars(self):
        fake = test_market.rest_client([[test_market.rest_quote(1)], [test_market.rest_quote(2)]])
        def collect(kind, data):
            if kind == "quote":
                reader.stop()
        reader = MarketFeed("BTCUSDT", "1m", collect, fake, trades_only=True)
        reader._stop = test_market.ImmediateEvent()
        reader._run_rest()
        fake.klines.assert_not_called()
        fake.server_time.assert_not_called()

    def test_trade_only_socket_does_not_request_candles(self):
        reader = MarketFeed("BTCUSDT", "1m", lambda k, d: reader.stop() if k == "quote" else None,
                            trades_only=True)
        create = Mock(return_value=test_market.FakeSocket([test_market.quote_message()]))
        with patch(test_market.MODULE + ".importlib.import_module", return_value=test_market.fake_websocket(create)):
            reader._connect_websocket()
        self.assertTrue(create.call_args.args[0].endswith("streams=btcusdt@aggTrade"))

    def test_first_post_close_quote_applies_commit_once_before_price(self):
        case = test_service.ServiceTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        identifier = case.create()
        case.ready(identifier)
        opened = 200 * test_service.STEP
        closed = opened + test_service.STEP
        self.market.follow({(SYMBOL, "1m"): [test_service.bar(200)]})
        case.client.before_quote = self.market.before_quote
        rt = case.manager._get(identifier)
        order = []
        bar, price = rt.engine.on_bar, rt.engine.on_quote
        def on_bar(*args, **kw):
            order.append("bar")
            return bar(*args, **kw)
        def on_price(*args, **kw):
            order.append("quote")
            return price(*args, **kw)
        rt.engine.on_bar, rt.engine.on_quote = on_bar, on_price
        case.event("quote", test_service.trade_quote("101", closed + 100, 77))
        case.event("bar", test_service.bar(200))
        self.assertEqual(order, ["bar", "quote"])
        self.assertEqual(rt.engine.state["last_bar_close_ms"], closed)

    def test_failed_transaction_cannot_publish_prices_on_next_sync(self):
        with tempfile.TemporaryDirectory() as root:
            service = LiveService(Path(root), Mock(), environment="production", exchange=Mock(),
                                  vault=Mock(supported=False), production_market=self.market)
            try:
                job = dict(id="a", symbol=SYMBOL, interval="1h", control="running", checkpoint=None)
                service._share_sources([job])
                self.attach()
                job["checkpoint"] = dict(bars=[candle(200)], last_close_ms=CLOSE - HOUR)
                service._save(job)
                wait_for(lambda: any(k == "bar" for k, _ in self.events))
                job["checkpoint"] = dict(bars=[candle(200), candle(201, 103)], last_close_ms=CLOSE)
                with patch.object(service, "_journal", side_effect=sqlite3.OperationalError("rollback")):
                    with self.assertRaises(sqlite3.OperationalError):
                        service._save(job, ("test", "event"))
                service._share_sources([job])
                with self.assertRaisesRegex(MarketDataError, "正式"):
                    self.market.klines(*KEY, start_ms=CLOSE - HOUR, end_ms=CLOSE - 1)
                service._save(job)
                wait_for(lambda: sum(k == "bar" for k, _ in self.events) == 2)
                self.assertEqual([d["close"] for k, d in self.events if k == "bar"], ["100", "103"])
            finally:
                service.close()

    def test_missing_trade_is_replayed_before_using_shared_close(self):
        case = test_service.ServiceTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        identifier = case.create()
        case.ready(identifier)
        boundary = 201 * test_service.STEP
        case.quote(99, boundary - 100, 10)
        case.client.quotes.append(test_service.trade_quote(100, boundary - 10, 11))
        case.client.bars.append(test_service.bar(200))
        case.client.before_quote = Mock(side_effect=AssertionError("replay the gap first"))
        case.quote(101, boundary + 1, 12)
        rt = case.manager._get(identifier)
        self.assertEqual(rt.task["status"], "running")
        self.assertEqual(rt.engine.state["last_bar_close_ms"], boundary)
        self.assertEqual(rt.engine.state["seen_trade_ids"][-3:], ["10", "11", "12"])
        self.assertEqual(rt.task["last_replay"]["bars"], 1)
        case.client.before_quote.assert_not_called()

    def test_account_uses_only_committed_candles_from_startup_through_first_fill(self):
        case = test_service.ServiceTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        case.manager.event_workers = True
        case.manager.client = self.market
        case.manager.feed_factory = SharedFeed
        self.market.filters = case.client.filters
        self.market.iter_agg_trades = case.client.iter_agg_trades
        self.market.server_time = lambda: case.client.clock
        self.market.now = self.market.server_time
        case.client.clock = 600 * HOUR + 100
        bars = [candle(i) for i in range(600)]
        self.market.follow({KEY: bars})
        with patch.object(BinancePublicClient, "klines", side_effect=AssertionError("extra klines request")):
            identifier = case.create(interval="1h")
            case.ready(identifier)
            rt = case.manager._get(identifier)
            self.assertEqual(rt.task["connection"]["source"], "production_shared")
            self.assertEqual(len(self.readers.sockets), 0)
            self.assertEqual(self.market.status()["reused_bars"], 600)
            self.market.live_frame(KEY, "partial", candle(600, 98))
            wait_for(lambda: rt.partial is not None)
            self.assertIsNone(rt.engine.state["pending_order"])
            self.market.live_frame(KEY, "bar", candle(600, 97))
            case.client.clock = 601 * HOUR + 10
            self.market.committed(KEY, bars + [candle(600, 101)])
            wait_for(lambda: rt.engine.state["pending_order"] is not None)
            self.assertEqual(rt.engine.state["pending_order"]["entry_reference"], 101)
            self.trades[0].callback("quote", test_service.trade_quote(101, case.client.clock + 1, 80))
            wait_for(lambda: rt.engine.state["position"] is not None)
            self.assertEqual(rt.engine.state["last_bar_close_ms"], 601 * HOUR)
            self.assertIsNone(rt.partial)

    def test_inflight_fallback_cannot_override_a_new_production_owner(self):
        def delayed(*args):
            self.market.follow({KEY: [candle(201, 102)]})
            return [candle(201, 99)]
        with patch.object(BinancePublicClient, "klines", side_effect=delayed):
            with self.assertRaisesRegex(MarketDataError, "接管"):
                self.market.klines(*KEY, start_ms=CLOSE - HOUR, end_ms=CLOSE - 1)
            self.assertEqual(self.market.klines(*KEY, start_ms=CLOSE - HOUR, end_ms=CLOSE - 1)[0]["close"], "102")

    def test_missing_internal_candle_and_explicit_history_never_accept_a_preview(self):
        self.market.follow({KEY: [candle(198), candle(200)]})
        self.attach()
        self.now = CLOSE - 100
        self.market.live_frame(KEY, "partial", candle(201, 104))
        with self.assertRaisesRegex(MarketDataError, "不连续"):
            self.market.klines(*KEY, start_ms=198 * HOUR, end_ms=201 * HOUR - 1)
        with self.assertRaisesRegex(MarketDataError, "等待"):
            self.market.klines(*KEY, start_ms=201 * HOUR, end_ms=CLOSE - 1)
        self.assertEqual(self.market.klines(*KEY, start_ms=201 * HOUR, end_ms=CLOSE - 200), [])

    def test_supplementary_close_and_monitored_only_stream_skip_duplicates(self):
        self.attach()
        wait_for(lambda: len(self.readers.sockets) == 1)
        socket = self.readers.sockets[0]
        self.assertFalse(socket.push(frame("bar", CLOSE - 10)))
        self.assertTrue(socket.push(frame("bar", self.now)))
        self.assertTrue(socket.push(frame("bar", self.now)))
        self.assertEqual(self.market.before_quote(KEY, CLOSE - HOUR)["close"], "100")
        wait_for(lambda: any(k == "bar" for k, _ in self.events))
        self.market.follow({KEY: None})
        wait_for(lambda: socket.stop.called)
        self.market.live_frame(KEY, "bar", candle(202, 102))
        self.market.live_frame(KEY, "bar", candle(202, 103))
        wait_for(lambda: sum(k == "bar" for k, _ in self.events) == 2)
        self.assertEqual([d["close"] for k, d in self.events if k == "bar"], ["100", "102"])
        self.assertFalse(any("indicators" in d for k, d in self.events))

    def test_page_limits_and_boundary_alignment_never_pull_an_extra_bar(self):
        self.market.follow({KEY: [candle(i) for i in range(198, 202)]})
        with patch.object(BinancePublicClient, "klines", side_effect=AssertionError("extra request")):
            page = self.market.klines(*KEY, limit=2, start_ms=198 * HOUR + 1, end_ms=CLOSE - 1)
            self.assertEqual([b["open_time_ms"] // HOUR for b in page], [199, 200])
            tail = self.market.klines(*KEY, limit=2, end_ms=CLOSE - 1)
            self.assertEqual([b["open_time_ms"] // HOUR for b in tail], [200, 201])
            self.assertEqual(self.market.klines(*KEY, start_ms=CLOSE - 200, end_ms=CLOSE - 1), [])
