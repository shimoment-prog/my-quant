"""Binance USD-M user data transport. Listen keys stay inside the transport."""

import json
import logging
import threading
from contextlib import suppress
from importlib import import_module
from time import monotonic

from .binance_execution import LISTEN_KEY_PATTERN
from .live_feed import ORIGINS


LOGGER = logging.getLogger(__name__)
PING = b"live-user"
RENEW_SECONDS = 25 * 60


class UserSocket(threading.Thread):
    def __init__(self, exchange, on_data, on_status):
        super().__init__(name="private-account-stream", daemon=True)
        self._origin = ORIGINS[exchange.environment]
        self._exchange = exchange
        self._on_data = on_data
        self._on_status = on_status
        self._ending = threading.Event()
        self._socket = None
        self._delay = 1

    def stop(self):
        self._ending.set()
        sock = self._socket
        if sock is not None:
            with suppress(OSError, AttributeError):
                sock.abort()

    def join(self, timeout=None):
        if self.ident is not None and threading.current_thread() is not self:
            super().join(timeout)

    def run(self):
        while not self._ending.is_set():
            try:
                self._connect()
            except Exception as exc:
                # The exception, frames and handshake URL can contain account secrets.
                if not self._ending.is_set():
                    LOGGER.debug("Account stream unavailable (%s)", type(exc).__name__)
            finally:
                sock, self._socket = self._socket, None
                if sock is not None:
                    with suppress(OSError):
                        sock.shutdown()
                # A key can be shared by other clients. Never DELETE it on exit.
                try:
                    self._on_status(False)
                except Exception as exc:
                    LOGGER.warning("Account stream disconnect callback failed (%s)", type(exc).__name__)
            if self._ending.wait(self._delay):
                return
            self._delay = min(self._delay * 2, 30)

    def _renew(self, key, failed):
        try:
            if self._exchange.keepalive_user_stream() not in ("", key):
                failed.set()
        except Exception:
            failed.set()

    def _connect(self):
        ws = import_module("websocket")
        if ws.isEnabledForTrace():
            raise RuntimeError("Unsafe websocket tracing")
        key = self._exchange.start_user_stream()
        if not isinstance(key, str) or not LISTEN_KEY_PATTERN.fullmatch(key):
            raise ValueError("Invalid listen key")
        if self._ending.is_set():
            return
        sock = self._socket = ws.create_connection(
            f"{self._origin}/private/ws/{key}", timeout=4, redirect_limit=0,
            http_no_proxy=["*"], enable_multithread=True)
        if sock.getstatus() != 101 or self._ending.is_set():
            return
        sock.settimeout(1)
        self._on_status(True)
        now = monotonic()
        renew_at, ping_at = now + RENEW_SECONDS, now + 20
        renewal_failed = threading.Event()
        renewal = None
        pong_deadline = None
        while not self._ending.is_set() and not renewal_failed.is_set():
            now = monotonic()
            # Hours without trades are normal. Check the connection, not event volume.
            if pong_deadline is not None and now >= pong_deadline:
                raise TimeoutError("Account stream inactive")
            if now >= renew_at:
                # REST rate limits must not stall account events. A late result
                # can only invalidate the socket that initiated this refresh.
                if renewal is not None and renewal.is_alive():
                    return
                renewal = threading.Thread(target=self._renew, args=(key, renewal_failed),
                                           name="account-stream-renewal", daemon=True)
                renewal.start()
                renew_at = now + RENEW_SECONDS
            if now >= ping_at:
                sock.ping(PING)
                ping_at, pong_deadline = now + 20, now + 10
            try:
                opcode, raw = sock.recv_data(control_frame=True)
            except ws.WebSocketTimeoutException:
                continue
            if self._ending.is_set() or renewal_failed.is_set() or opcode == ws.ABNF.OPCODE_CLOSE:
                return
            if opcode == ws.ABNF.OPCODE_PONG and raw == PING:
                self._delay, pong_deadline = 1, None
            if opcode != ws.ABNF.OPCODE_TEXT:
                continue  # websocket-client answers server pings.
            if len(raw) > 512 * 1024:
                raise ValueError("Oversized account frame")
            event = json.loads(raw)
            if isinstance(event, dict) and "stream" in event:
                if event["stream"] != key:
                    raise ValueError("Unexpected account stream")
                event = event.get("data")
            if not isinstance(event, dict) or not isinstance(event.get("e"), str):
                raise ValueError("Invalid account frame")
            if event["e"] in {"listenKeyExpired", "serverShutdown"}:
                return
            event.pop("listenKey", None)
            self._on_data(event)
            self._delay = 1
