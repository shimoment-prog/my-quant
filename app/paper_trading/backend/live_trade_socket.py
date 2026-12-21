"""Dedicated Binance USD-M IOC transport. No queues or automatic message replay."""
import json
import threading
import time
import uuid
from concurrent.futures import Future
from contextlib import suppress
from importlib import import_module

ORIGINS = {
    "demo": "wss://testnet.binancefuture.com/ws-fapi/v1",
    "production": "wss://ws-fapi.binance.com/ws-fapi/v1",
}
PING_INTERVAL = 10
PONG_TIMEOUT = 5
SLOW_MS = 750


class NotSent(Exception):
    """The channel declined an order before handing it to the socket."""


class Unconfirmed(Exception):
    """Only reconciliation by client order ID may resolve this outcome."""


class TradeSocket(threading.Thread):
    def __init__(self, environment):
        super().__init__(name=environment + "-order-stream", daemon=True)
        self._origin = ORIGINS[environment]
        self._stop_requested = threading.Event()
        self._lock = threading.Lock()
        self._socket = None
        self._pending = {}
        self._pong = None
        self._rtt = None
        self._slow = 0
        self._failures = 0
        self._trace_enabled = lambda: False

    def _health(self):
        if self._stop_requested.is_set():
            return "off"
        if self._socket is None or self._pong is None:
            return "reconnecting" if self._failures else "connecting"
        if time.monotonic() - self._pong > PING_INTERVAL + PONG_TIMEOUT:
            return "stale"
        return "slow" if self._slow >= 2 else "ready"

    def status(self):
        with self._lock:
            return {"state": self._health(), "ping_ms": self._rtt}

    def retire(self):
        # Mode changes may retire a socket with orders in flight. Keep receiving
        # their acknowledgements until completion or the original timeout.
        self._stop_requested.set()
        with self._lock:
            sock = self._socket if not self._pending else None
        if sock:
            with suppress(Exception):
                sock.abort()

    def _done(self):
        with self._lock:
            return self._stop_requested.is_set() and not self._pending

    def submit(self, params, before_send, timeout):
        identifier = uuid.uuid4().hex
        frame = json.dumps({"id": identifier, "method": "order.place", "params": params},
                           separators=(",", ":"), allow_nan=False)
        pending = Future()
        with self._lock:
            if self._health() != "ready" or self._trace_enabled():
                raise NotSent()
            sock = self._socket
            self._pending[identifier] = pending
        try:
            # No transport lock across service callbacks, socket I/O or response waits.
            before_send()
            try:
                sock.send(frame)
                return pending.result(timeout=timeout)
            except Exception:
                # Even a send exception may mean a partial or completed write.
                with self._lock:
                    if self._socket is sock:
                        self._pong = None
                with suppress(Exception):
                    sock.abort()
                raise Unconfirmed() from None
        finally:
            with self._lock:
                self._pending.pop(identifier, None)

    def _receive(self, data):
        identifier = data.get("id")
        if not isinstance(identifier, str):
            return
        with self._lock:
            pending = self._pending.get(identifier)
            if pending is not None and not pending.done():
                pending.set_result(data)

    def _disconnect(self):
        with self._lock:
            sock, self._socket = self._socket, None
            self._pong = self._rtt = None
            self._slow = 0
            self._failures = min(self._failures + 1, 6)
            for pending in self._pending.values():
                if not pending.done():
                    pending.set_exception(Unconfirmed())
        if sock:
            with suppress(Exception):
                sock.shutdown()

    def run(self):
        while not self._stop_requested.is_set():
            try:
                self._connect()
            except Exception:
                # Never print a handshake, frame, credentials or server error text.
                pass
            finally:
                self._disconnect()
            self._stop_requested.wait(min(30, 2 ** (self._failures - 1)))

    def _connect(self):
        ws = import_module("websocket")
        self._trace_enabled = ws.isEnabledForTrace
        if self._trace_enabled():
            raise RuntimeError("Unsafe WebSocket tracing")
        sock = ws.create_connection(self._origin, timeout=4, redirect_limit=0,
                                    http_no_proxy=["*"], enable_multithread=True)
        with self._lock:
            self._socket = sock
        if sock.getstatus() != 101:
            return
        sock.settimeout(1)
        sent = None
        ping = None
        due = 0
        while not self._done():
            now = time.monotonic()
            if sent is not None and now - sent >= PONG_TIMEOUT:
                return
            if now >= due:
                ping = uuid.uuid4().hex.encode()
                sent, due = now, now + PING_INTERVAL
                sock.ping(ping)
            try:
                opcode, raw = sock.recv_data(control_frame=True)
            except ws.WebSocketTimeoutException:
                continue
            if opcode == ws.ABNF.OPCODE_CLOSE:
                return
            if opcode == ws.ABNF.OPCODE_PONG and sent is not None and raw == ping:
                stamp = time.monotonic()
                with self._lock:
                    self._pong = stamp
                    self._rtt = round((stamp - sent) * 1000)
                    self._slow = self._slow + 1 if self._rtt > SLOW_MS else 0
                    self._failures = 0
                sent = None
            elif opcode == ws.ABNF.OPCODE_TEXT:
                if len(raw) > 512 * 1024:
                    return
                self._receive(json.loads(raw))
