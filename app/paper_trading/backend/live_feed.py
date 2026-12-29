"""Read-only Binance USD-M streams, scoped to one live execution environment."""
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
import logging
import threading
import time
from urllib.parse import quote

from .live_socket import PublicSocket
from . import live_reads
from .live_mark_window import MARK_STEP_MS, OPEN_MARK_WAIT_MS, MarkWindow
from .market import INTERVAL_MS, _decimal, _integer, _symbol, map_message

ORIGINS = {"production": "wss://fstream.binance.com", "demo": "wss://fstream.binancefuture.com"}
BOOK_MS = 1_000
MARK_MS = 2_500
CLOSE_MS = 5_000
MAX_STREAMS = 48
MAX_ENTRY_TOLERANCE_BPS = 500


def entry_boundary(signal):
    """Adverse execution price bound from the frozen signal, before tick rounding."""
    reference = Decimal(str(signal["reference"]))
    bps = Decimal(str(signal.get("config", {}).get("entry_tolerance_bps", 0)))
    if (not reference.is_finite() or reference <= 0 or not bps.is_finite()
            or not 0 <= bps <= MAX_ENTRY_TOLERANCE_BPS or signal["side"] not in ("long", "short")):
        raise ValueError("开仓参考价、方向或价格容忍度无效")
    return reference * (1 + (bps if signal["side"] == "long" else -bps) / 10_000)


@dataclass
class _ExitWatch:
    symbol: str
    close: int
    expiry: int
    stop: Decimal
    target: Decimal
    gap: bool = True
    hit: bool = False

    @staticmethod
    def signature(signal):
        return (signal["close_ms"], signal["expiry_ms"], Decimal(str(signal["stop"])),
                Decimal(str(signal["target"])))

    def matches(self, signal):
        return (self.close, self.expiry, self.stop, self.target) == self.signature(signal)

    def touched(self, stamp, price):
        return (self.close <= stamp < self.expiry
                and not min(self.stop, self.target) < price < max(self.stop, self.target))


def _subscriptions(pairs):
    routes = {"market": {}, "public": {}}
    for symbol, interval in sorted(pairs):
        name = _symbol(symbol).lower()
        if interval not in INTERVAL_MS:
            raise ValueError("不支持的行情周期")
        routes["market"][name + "@kline_" + interval] = (symbol, interval)
        routes["market"][name + "@markPrice@1s"] = (symbol, "mark")
        routes["public"][name + "@depth20@100ms"] = (symbol, "book")
    return routes


def _levels(rows, descending):
    # Only the partial depth snapshot stream is subscribed. Never apply deltas.
    if not isinstance(rows, list) or not 1 <= len(rows) <= 20:
        raise ValueError("盘口档位无效")
    levels = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("盘口报价无效")
        price, size = _decimal(row[0], "price"), _decimal(row[1], "size")
        if levels:
            previous = Decimal(levels[-1][0])
            if (Decimal(price) >= previous if descending else Decimal(price) <= previous):
                raise ValueError("盘口档位重复或乱序")
        levels.append((price, size))
    return tuple(levels)


def _parse(key, data, now):
    symbol, kind = key
    if not isinstance(data, dict) or data["s"] != symbol:
        raise ValueError("推送合约不匹配")
    stamp = _integer(data["E"], "event time")
    if not -500 <= now - stamp <= CLOSE_MS:
        raise ValueError("行情时间无效")
    if kind == "book":
        traded = _integer(data["T"], "transaction time")
        if data["e"] != "depthUpdate" or not max(now - BOOK_MS, 0) <= traded <= stamp:
            raise ValueError("盘口时间无效")
        asks, bids = _levels(data["a"], False), _levels(data["b"], True)
        if Decimal(bids[0][0]) >= Decimal(asks[0][0]):
            raise ValueError("盘口买卖价交叉")
        return (traded, _integer(data["u"], "update id")), {"T": traded, "asks": asks, "bids": bids}
    if kind == "mark":
        if data["e"] != "markPriceUpdate" or now - stamp > MARK_MS:
            raise ValueError("标记价已过期")
        # T on markPriceUpdate is the next funding time, not the observation time.
        return (stamp,), {"time": stamp, "markPrice": _decimal(data["p"], "markPrice")}
    if data["e"] != "kline" or data["k"]["i"] != kind or data["k"]["s"] != symbol:
        raise ValueError("K 线订阅不匹配")
    event, candle = map_message(data, now)
    if event == "partial":
        return (stamp,), candle
    closed = candle["close_time_ms"] + 1
    if not closed <= now <= closed + CLOSE_MS or stamp < closed - 1:
        raise ValueError("收盘时间无效")
    return (closed,), candle


class LiveFeed:
    """Latest valid snapshots only. Callbacks never touch tasks, SQLite or trading APIs."""

    def __init__(self, environment, clock, wake, socket_factory=PublicSocket, *, production_market=None):
        self.origin = ORIGINS[environment]
        self.production_market = production_market if environment == "production" else None
        self.clock = clock
        self.wake = wake
        self._factory = socket_factory
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._pairs = set()
        self._connections = {}
        self._retired = []
        self._latest = {}
        self._windows = {}
        self._seen = {}
        self._watches = {}
        self._exits = {}
        self._price_ready = False
        self._next_wake = 0
        self._processed = {}
        self._stopped = False

    def sync(self, pairs):
        """Deduplicate tasks; invalidate old callbacks before replacing subscriptions."""
        pairs = set(pairs)
        with self._lock:
            if self._stopped or self._pairs == pairs:
                return
            routes = _subscriptions(pairs)
            self._retire()
            self._pairs = pairs
            self._processed = {key: value for key, value in self._processed.items() if key in pairs}
            for route, channels in routes.items():
                names = list(channels)
                for offset in range(0, len(names), MAX_STREAMS):
                    batch = {name: channels[name] for name in names[offset:offset + MAX_STREAMS]}
                    path = "/".join(quote(name, safe="@") for name in batch)
                    url = f"{self.origin}/{route}/stream?streams={path}"
                    token = object()
                    reader = self._factory(url, partial(self._receive, token), partial(self._lost, token))
                    self._connections[token] = (batch, reader)
                    reader.start()

    def _retire(self):
        self._retired = [r for r in self._retired if r.is_alive()]
        outgoing = list(self._connections.values())
        self._connections.clear()
        self._latest.clear()
        self._windows.clear()
        for watch in self._exits.values():
            watch.gap = True
        self._seen.clear()
        self._watches.clear()
        self._changed.notify_all()
        for _, reader in outgoing:
            reader.stop()
            self._retired.append(reader)

    def stop(self):
        with self._lock:
            self._stopped = True
            self._retire()
            self._pairs.clear()

    def join(self, deadline):
        for reader in self._retired:
            reader.join(max(0, deadline - time.monotonic()))

    def _forget(self, key):
        self._latest.pop(key, None)
        self._seen.pop(key, None)
        if key[1] == "mark":
            self._windows.pop(key[0], None)
            for watch in self._exits.values():
                if watch.symbol == key[0]:
                    watch.gap = True

    def _lost(self, token):
        with self._lock:
            if token in self._connections:
                for key in self._connections[token][0].values():
                    self._forget(key)
                self._changed.notify_all()

    def _receive(self, token, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("stream"), str):
            return False
        with self._lock:
            if token not in self._connections:
                return False
            key = self._connections[token][0].get(payload["stream"])
        if not key:
            return False
        now = self.clock()
        try:
            sequence, value = _parse(key, payload["data"], now)
        except (ValueError, TypeError, KeyError, ArithmeticError):
            with self._lock:
                if token in self._connections:
                    self._forget(key)
            return False
        with self._lock:
            if token not in self._connections:
                return False
            if key[1] in INTERVAL_MS:
                partial_bar = not payload["data"]["k"]["x"]
                if self.production_market is not None:
                    try:
                        self.production_market.live_frame(key, "partial" if partial_bar else "bar", value)
                    except Exception:
                        logging.getLogger(__name__).exception("Paper preview unavailable")
            else:
                partial_bar = False
            if partial_bar:
                # A partial candle is a heartbeat, never a trade signal.
                self._seen[key] = now
                return True
            previous = self._latest.get(key)
            if key[1] == "mark":
                # Even a delayed frame can prove a touch. It must never replace
                # a newer quote used for pricing or silently bridge a gap.
                gap = (not previous or sequence[0] - previous[0][0] > MARK_STEP_MS
                       or now - self._seen[key] > MARK_MS)
                price = Decimal(value["markPrice"])
                window = self._windows.get(key[0])
                if window is None or not window.push(sequence[0], price, gap):
                    gap = True
                    window = self._windows[key[0]] = MarkWindow()
                    if not previous or sequence[0] > previous[0][0]:
                        window.push(sequence[0], price, False)
                self._check_exits(key[0], sequence[0], price, gap)
            if previous and (sequence[0] < previous[0][0] or sequence[-1] <= previous[0][-1]):
                return True
            self._latest[key] = (sequence, value)
            self._seen[key] = now
            if key[1] == "mark" and sequence[0] % 60_000 < 1000:
                self._changed.notify_all()
            if key[1] in INTERVAL_MS:
                self._changed.notify_all()
                if self._processed.get(key, 0) < sequence[0]:
                    self.wake.set()
            elif key[1] == "book":
                self._check_watches(key[0], value, now)
            return True

    def _fresh(self, key, max_age, since):
        with self._lock:
            sample = self._latest.get(key)
            if sample:
                stamp = sample[0][0]
                if since <= stamp and -500 <= self.clock() - stamp <= max_age:
                    return sample[1]

    def book(self, symbol, since):
        return self._fresh((symbol, "book"), BOOK_MS, since)

    def mark(self, symbol, since):
        return self._fresh((symbol, "mark"), MARK_MS, since)

    def validate_windows(self, pool, client):
        # Never submit signed requests or wait on HTTP in the socket callback.
        with self._lock:
            now = self.clock()
            for symbol, window in self._windows.items():
                closed = window.check(now)
                if closed:
                    pool.submit(self._compare, client, symbol, window, closed, window.requested)

    def _compare(self, client, symbol, window, closed, end):
        try:
            valid = window.compare(client, symbol, closed)
        except Exception:
            valid = False
        with self._lock:
            if self._windows.get(symbol) is window and window.requested == end:
                window.validated = end if valid else None

    def mark_window(self, symbol):
        with self._lock:
            window = self._windows.get(symbol)
            return window.current(self.clock()) if window else None

    def await_first_mark(self, symbol, since):
        # At a minute boundary the close and the first mark can arrive in
        # either order. Only wait if the preceding stream was already verified.
        with self._changed:
            window = self._windows.get(symbol)
            if window and window.awaiting_first_tick(self.clock(), since):
                self._changed.wait_for(lambda: self._windows.get(symbol) is not window
                                       or not window.awaiting_first_tick(self.clock(), since),
                                       timeout=OPEN_MARK_WAIT_MS / 1000)

    def _check_exits(self, symbol, stamp, price, gap):
        for watch in self._exits.values():
            if watch.symbol != symbol or watch.hit:
                continue
            watch.gap |= gap
            if watch.touched(stamp, price):
                watch.hit = True
                self._price_ready = True
                self.wake.set()

    def monitor(self, task_id, symbol, signal):
        """Arm the signal before doing I/O. A gap requires REST evidence this round."""
        with self._lock:
            watch = self._exits.get(task_id)
            if not watch or watch.symbol != symbol or not watch.matches(signal):
                watch = self._exits[task_id] = _ExitWatch(symbol, *_ExitWatch.signature(signal))
            sample = self.mark(symbol, watch.close)
            if sample and watch.touched(sample["time"], Decimal(sample["markPrice"])):
                watch.hit = True
            if watch.hit:
                return "hit"
            gap = watch.gap or sample is None
            watch.gap = sample is None
            return "gap" if gap else "live"

    def exit_hit(self, task_id, signal):
        with self._lock:
            watch = self._exits.get(task_id)
            return bool(watch and watch.hit and watch.matches(signal))

    def exit_gap(self, task_id, signal):
        """Check continuity again before sending without consuming the gap."""
        with self._lock:
            watch = self._exits.get(task_id)
            return (not watch or not watch.matches(signal) or watch.gap
                    or self.mark(watch.symbol, watch.close) is None)

    def retain_signals(self, active_ids):
        with self._lock:
            for task_id in self._exits.keys() - set(active_ids):
                del self._exits[task_id]

    def bar(self, symbol, interval, last, expected):
        if expected - last != INTERVAL_MS[interval]:
            return None
        candle = self._fresh((symbol, interval), CLOSE_MS, expected)
        if candle and candle["open_time_ms"] == last and candle["close_time_ms"] + 1 == expected:
            return candle

    def candles(self, symbol, interval, last, expected, request):
        """Prefer a contiguous push. A slow REST fallback never blocks a live close."""
        if expected - last != INTERVAL_MS[interval]:
            rest = request()
            live_reads.wait_reads([rest])
            return rest.result()
        key = symbol, interval
        with self._changed:
            now = self.clock()
            seen = self._seen.get(key)
            if seen is not None and 0 <= now - seen < 15_000 and 0 <= now - expected < 250:
                self._changed.wait_for(lambda: self.bar(symbol, interval, last, expected) is not None
                                       or key not in self._seen, timeout=(expected + 250 - now) / 1000)
            bar = self.bar(symbol, interval, last, expected)
            if bar:
                return [bar]

        rest = request()
        def notify(_):
            with self._changed:
                self._changed.notify_all()
        rest.add_done_callback(notify)
        end = time.monotonic() + live_reads.READ_SECONDS
        with self._changed:
            self._changed.wait_for(lambda: rest.done() or self._stopped
                                   or self.bar(symbol, interval, last, expected) is not None,
                                   timeout=live_reads.remaining(rest, end))
            bar = self.bar(symbol, interval, last, expected)
            if bar:
                rest.cancel()
                return [bar]
        if not rest.done():
            raise live_reads.ReadTimeout("klines")
        return rest.result()

    def acknowledge(self, checkpoints):
        # A close arriving during risk checks can already have been consumed.
        # Avoid triggering another round of signed calls for the same close.
        with self._lock:
            self._processed = checkpoints
            if not self._stopped and not self._price_ready and not any(
                    self._latest.get(key, ((0,),))[0][0] > stamp for key, stamp in checkpoints.items()):
                self.wake.clear()

    def watch(self, task_id, symbol, signal, best):
        # Wake as soon as the best price is inside this signal's allowed range.
        long = signal["side"] == "long"
        boundary = entry_boundary(signal)
        with self._lock:
            if (best > boundary if long else best < boundary):
                self._watches[task_id] = (symbol, long, boundary, signal["expiry_ms"])
                current = self.book(symbol, signal.get("close_ms", 0))
                if current:
                    self._check_watches(symbol, current, self.clock())

    def _check_watches(self, symbol, book, now):
        for task_id, (contract, long, boundary, expiry) in list(self._watches.items()):
            if now >= expiry:
                del self._watches[task_id]
            elif symbol == contract and now >= self._next_wake:
                best = Decimal(book["asks" if long else "bids"][0][0])
                if (best <= boundary if long else best >= boundary):
                    del self._watches[task_id]
                    self._price_ready = True
                    self._next_wake = now + 2_000
                    self.wake.set()

    def clear_watches(self):
        with self._lock:
            self._price_ready = False
            self._watches.clear()

    def status(self):
        with self._lock:
            now = self.clock()
            total = sum(len(channels) for channels, _ in self._connections.values())
            active = sum(0 <= now - stamp <= {"book": BOOK_MS, "mark": MARK_MS}.get(kind, 15_000)
                         for (_, kind), stamp in self._seen.items())
            return {"streams": total, "fresh": active, "symbols": len({s for s, _ in self._pairs}),
                    "verified_marks": sum(w.current(now) is not None for w in self._windows.values())}
