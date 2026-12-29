"""Production public market data. Data only flows from execution towards paper.

A live key uses the exact confirmed OHLCV committed by the production engine,
including REST recovery. Subscribers never see strategies, keys or positions.
Only the paper side waits for history or a delayed close.
"""
import logging
import threading
import time
from collections import deque
from urllib.parse import quote

from .live_socket import PublicSocket
from .market import (BinancePublicClient, INTERVAL_MS, MarketDataError, MarketFeed,
                     WEBSOCKET_URL, _integer, _symbol, map_message)

LOGGER = logging.getLogger(__name__)
FIELDS = ("open_time_ms", "close_time_ms", "open", "high", "low", "close", "volume")


def _public(bar):
    return {key: bar[key] for key in FIELDS}


class ProductionMarket(BinancePublicClient):
    """One public reader for gaps and simulation-only markets. No signed client."""

    def __init__(self, *, clock=None, socket_factory=PublicSocket, trade_factory=MarketFeed):
        super().__init__()
        self.now = clock or (lambda: time.time_ns() // 1_000_000)
        self.socket_factory, self.trade_factory = socket_factory, trade_factory
        self._changed = threading.Condition()
        self._live = {}  # key -> tuple of closed public bars or None for raw stream only
        self._feeds = {}
        self._trades = {}
        self._catalog = None
        self._time_sample = None
        self._clock_read = threading.Lock()
        self._closed = False
        self._shared_rows = 0

    def status(self):
        with self._changed:
            keys = sorted(self._feeds)
            return {"shared": [f"{s} {i}" for s, i in keys if (s, i) in self._live],
                    "extra": [f"{s} {i}" for s, i in keys if (s, i) not in self._live],
                    "trade_streams": len(self._trades), "reused_bars": self._shared_rows}

    def follow(self, sources):
        """Announce production ownership before starting or retiring subscriptions.

        None denotes a monitored symbol without an active signal engine.
        Never start a socket, call a subscriber or do I/O on an execution thread.
        """
        with self._changed:
            for key in self._live.keys() - sources.keys():
                del self._live[key]
                if key in self._feeds:
                    self._feeds[key].switch(False)
            for key, bars in sources.items():
                new = key not in self._live
                if new or (bars is None) != (self._live[key] is None):
                    self._live[key] = None if bars is None else tuple(map(_public, bars))
                    if key in self._feeds:
                        self._feeds[key].switch(True)
                elif bars and (not self._live[key] or
                               bars[-1]["open_time_ms"] > self._live[key][-1]["open_time_ms"]):
                    self.committed(key, bars)
            self._changed.notify_all()

    def committed(self, key, bars):
        """Called only after the full live checkpoint transaction succeeded."""
        if not bars:
            return
        with self._changed:
            old = self._live.get(key)
            if old is None or (old and bars[-1]["open_time_ms"] <= old[-1]["open_time_ms"]):
                return
            last = _public(bars[-1])
            if old and old[-1]["close_time_ms"] + 1 == last["open_time_ms"]:
                self._live[key] = (old + (last,))[-len(bars):]
            else:
                self._live[key] = tuple(map(_public, bars))
            if key in self._feeds:
                self._feeds[key].put("bar", dict(last, source="production_close", received_ms=self.now()))
            self._changed.notify_all()

    def live_frame(self, key, kind, candle):
        # Validated by the live reader. A closed WS frame can lose the REST
        # race, so only forward previews until the live engine has committed.
        with self._changed:
            if key in self._live and key in self._feeds and (kind == "partial" or self._live[key] is None):
                public = _public(candle)
                for field in ("event_time_ms", "received_ms", "source"):
                    if field in candle:
                        public[field] = candle[field]
                self._feeds[key].put(kind, public)
                if kind == "bar":
                    self._changed.notify_all()

    def supplemental_frame(self, feed, epoch, kind, candle):
        with self._changed:
            if feed.key in self._live or self._feeds.get(feed.key) is not feed:
                return False
            feed.put(kind, candle, epoch)
            if kind == "bar":
                self._changed.notify_all()
            return True

    def observe_info(self, data):
        with self._changed:
            self._catalog = (time.monotonic(), data)
            self._changed.notify_all()

    def observe_clock(self, started, stamp):
        with self._changed:
            if self._time_sample is None or self._time_sample[1] <= stamp:
                self._time_sample = started, stamp

    def before_quote(self, key, opened):
        """Only a paper worker may wait here. A missing close requires replay."""
        def available():
            bars = self._live.get(key)
            if bars is not None:
                return bars[-1] if bars else None
            feed = self._feeds.get(key)
            return feed.last_bar if feed else None

        def ready():
            bar = available()
            return self._closed or bool(bar and bar["open_time_ms"] >= opened)

        with self._changed:
            self._changed.wait_for(ready, timeout=2)
            bar = available()
            if bar and bar["open_time_ms"] == opened:
                return dict(bar, source="production_close", received_ms=self.now())

    def _get(self, path, params=None, stop_event=None):
        if path == "/fapi/v1/exchangeInfo":
            with self._changed:
                if self._live and self._catalog is None:
                    self._changed.wait_for(lambda: self._catalog or self._closed, timeout=2)
                if self._catalog and time.monotonic() - self._catalog[0] < 1800:
                    return self._catalog[1]
        return super()._get(path, params, stop_event)

    def server_time(self):
        # Reuse real exchange observations for concurrent paper start/replay.
        # A slow public read never takes a lock needed by production.
        with self._clock_read:
            started = time.monotonic()
            with self._changed:
                if self._time_sample:
                    when, stamp = self._time_sample
                    age = started - when
                    if 0 <= age < .2 and stamp % 60_000 + age * 1000 < 60_000:
                        return stamp
            stamp = super().server_time()
            self.observe_clock(started, stamp)
            return stamp

    def klines(self, symbol, interval, limit=500, start_ms=None, end_ms=None):
        key = _symbol(symbol), interval
        count = _integer(limit, "limit")
        if interval not in INTERVAL_MS or not 1 <= count <= 1500:
            raise MarketDataError("无效 K 线周期或数量")
        step = INTERVAL_MS[interval]
        start = _integer(start_ms, "start_ms") if start_ms is not None else None
        end = _integer(end_ms, "end_ms") if end_ms is not None else None
        if start is not None and end is not None and start > end:
            raise MarketDataError("start_ms must not exceed end_ms")
        with self._changed:
            history = self._live.get(key)
        if history is None:
            rows = super().klines(symbol, interval, count, start, end)
            with self._changed:
                if self._live.get(key) is not None:
                    raise MarketDataError("正式交易已接管该周期，按已确认的 K 线重试")
            return rows
        if not history:
            raise MarketDataError("等待正式行情完成首次 K 线预热")
        # Never turn a preview into a confirmed candle. Closed-only requests
        # use inclusive Binance endTime, including replay after user pauses.
        first = history[0]["open_time_ms"]
        through = history[-1]["close_time_ms"] + 1
        if end is None:
            end = self.now()
        if start is None:
            start = max(0, end // step * step - (count - 1) * step)
        start = (start + step - 1) // step * step
        end = min(end, start + count * step - 1)
        if start > end:
            return []
        if end >= through + step - 1:
            raise MarketDataError("等待正式交易确认收盘 K 线，再继续补算")
        prefix = []
        if start < first:
            # Only the uncovered prefix of a long gap needs an extra public read.
            prefix = super().klines(symbol, interval, count, start, min(end, first - 1))
            if end < first:
                return prefix
            if (prefix and prefix[-1]["close_time_ms"] + 1 != first) or (not prefix and start_ms is not None):
                raise MarketDataError("共享行情历史 K 线前缀不完整")
        selected = [dict(b) for b in history if start <= b["open_time_ms"] <= end]
        expected = max(0, (min(end, through - 1) - max(first, start)) // step + 1)
        if len(selected) != expected or any(b["open_time_ms"] != max(first, start) + i * step or
               b["close_time_ms"] + 1 != b["open_time_ms"] + step for i, b in enumerate(selected)):
            raise MarketDataError("共享行情历史 K 线不连续")
        with self._changed:
            self._shared_rows += len(selected)
        return prefix + selected

    def attach(self, feed):
        symbol, interval = feed.key
        with self._changed:
            if self._closed or feed.stopped:
                return
            self._feeds[feed.key] = feed
            feed.switch(feed.key in self._live, initial=True)
            stream = self._trades.get(symbol)
            if stream is None:
                token = object()
                reader = self.trade_factory(symbol, interval,
                    lambda kind, data: self._trade(symbol, token, kind, data), client=self, trades_only=True)
                stream = self._trades[symbol] = [token, reader, None]
                reader.start()
            elif stream[2] is not None:
                feed.put("connection", stream[2])

    def _trade(self, symbol, token, kind, data):
        with self._changed:
            stream = self._trades.get(symbol)
            if not stream or stream[0] is not token:
                return
            if kind == "connection":
                stream[2] = data
            for key, feed in self._feeds.items():
                if key[0] == symbol:
                    feed.put(kind, data)

    def detach(self, feed):
        symbol = feed.key[0]
        with self._changed:
            if self._feeds.get(feed.key) is not feed:
                return
            del self._feeds[feed.key]
            stream = None if any(key[0] == symbol for key in self._feeds) else self._trades.pop(symbol, None)
        if stream is not None:
            stream[1].stop()

    def close(self):
        with self._changed:
            self._closed = True
            feeds = list(self._feeds.values())
            self._changed.notify_all()
        for feed in feeds:
            feed.stop()


class SharedFeed:
    """Bounded paper delivery. The producer only enqueues, never calls Manager."""

    def __init__(self, symbol, interval, on_event, client):
        self.key = symbol, interval
        self.on_event, self.market = on_event, client
        self.stopped = False
        self.shared = False
        self.last_bar = None
        self._pending = deque()
        self._ready = threading.Condition()
        self._epoch = 0
        self._socket = None
        self._connection = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="paper-shared-" + symbol + "-" + interval)

    def start(self):
        self._thread.start()
        self.market.attach(self)

    def stop(self):
        with self._ready:
            self.stopped = True
            self._ready.notify_all()
        self.market.detach(self)
        if threading.current_thread() is not self._thread and self._thread.ident is not None:
            self._thread.join(timeout=2)

    def switch(self, shared, initial=False):
        with self._ready:
            self._epoch += 1
            self.last_bar = None
            self.shared = shared
            self._pending.clear()
            self._pending.append(("switch", (self._epoch, initial)))
            self._ready.notify()

    def put(self, kind, data, epoch=None):
        with self._ready:
            if self.stopped or (epoch is not None and self._epoch != epoch):
                return
            if kind == "bar":
                if self.last_bar and data["open_time_ms"] <= self.last_bar["open_time_ms"]:
                    return
                self.last_bar = data
            elif kind == "partial" and self.last_bar and data["open_time_ms"] <= self.last_bar["open_time_ms"]:
                return
            elif kind == "connection":
                self._connection = data
            if len(self._pending) >= 4000:
                self._pending.clear()
                self._pending.append(("switch", (self._epoch, False)))
            self._pending.append((kind, data))
            self._ready.notify()

    def _extra(self, epoch, stream, payload):
        """Only pairs without production subscriptions need a separate K line."""
        try:
            data = payload["data"]
            now = self.market.now()
            if (payload["stream"] != stream or data["e"] != "kline" or data["s"] != self.key[0]
                    or data["k"]["s"] != self.key[0] or data["k"]["i"] != self.key[1]):
                return False
            kind, bar = map_message(data, now)
            if not -500 <= now - bar["event_time_ms"] <= 5000:
                return False
            if kind == "bar" and (not 0 <= now - bar["close_time_ms"] - 1 <= 5000
                                  or bar["event_time_ms"] < bar["close_time_ms"]):
                return False
            return self.market.supplemental_frame(self, epoch, kind, bar)
        except (KeyError, ValueError, TypeError):
            return False

    def _route(self, epoch, initial):
        if self._socket:
            self._socket.stop()
            self._socket = None
        if epoch != self._epoch or self.stopped:
            return
        if not self.shared:
            name = quote(self.key[0].lower(), safe="") + "@kline_" + self.key[1]
            self._socket = self.market.socket_factory(WEBSOCKET_URL + name,
                lambda payload: self._extra(epoch, name, payload), lambda: None)
            self._socket.start()
        if not initial and self._connection:
            self._deliver("connection", self._connection)

    def _deliver(self, kind, data):
        if kind == "connection" and data["status"] == "connected":
            label = "复用正式交易 K 线" if self.shared else "统一生产行情 · 补充 K 线"
            via = "REST" if data.get("source") == "rest_agg_trades" else "WebSocket"
            data = dict(data, message=label + " · 聚合成交 " + via,
                        source="production_shared" if self.shared else "production_public")
        self.on_event(kind, dict(data))

    def _run(self):
        try:
            while True:
                with self._ready:
                    self._ready.wait_for(lambda: self.stopped or self._pending)
                    if self.stopped:
                        return
                    kind, data = self._pending.popleft()
                try:
                    if kind == "switch":
                        self._route(*data)
                    else:
                        self._deliver(kind, data)
                except Exception:
                    LOGGER.exception("Paper market delivery failed for %s", self.key)
        finally:
            if self._socket:
                self._socket.stop()
