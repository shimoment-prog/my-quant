"""Read-only transport for Binance public combined streams."""

import json
import logging
import threading
from contextlib import suppress
from importlib import import_module
from time import monotonic
from urllib.parse import urlsplit


LOGGER = logging.getLogger(__name__)
PING = b"live-feed"


class PublicSocket(threading.Thread):
    def __init__(self, url, on_data, on_disconnect):
        super().__init__(name="public-market-stream", daemon=True)
        parts = urlsplit(url)
        if parts.scheme != "wss" or not parts.hostname or parts.username is not None:
            raise ValueError("公开行情须使用无凭据的 WSS 地址")
        self._url = url
        self._on_data = on_data
        self._on_disconnect = on_disconnect
        self._ending = threading.Event()
        self._socket = None
        self._delay = 1

    def stop(self):
        self._ending.set()
        # The reader owns cleanup. Wake recv without waiting for a close frame
        # or for callbacks that may need a lock held by the caller.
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
                ws = import_module("websocket")
                sock = self._socket = ws.create_connection(
                    self._url, timeout=4, redirect_limit=0, http_no_proxy=["*"], enable_multithread=True)
                # websocket-client can return a redirect response even with a zero limit.
                if sock.getstatus() != 101:
                    raise ConnectionError("websocket upgrade failed")
                sock.settimeout(1)
                self._read(ws, sock)
            except Exception as exc:
                if not self._ending.is_set():
                    LOGGER.debug("Public market stream unavailable (%s)", type(exc).__name__)
            finally:
                sock, self._socket = self._socket, None
                if sock is not None:
                    with suppress(OSError):
                        sock.shutdown()
                try:
                    self._on_disconnect()
                except Exception as exc:
                    LOGGER.warning("Public stream disconnect callback failed (%s)", type(exc).__name__)
            if self._ending.wait(self._delay):
                return
            self._delay = min(self._delay * 2, 30)

    def _read(self, ws, sock):
        now = monotonic()
        data_deadline = now + 10
        ping_at = now + 20
        pong_deadline = None
        while not self._ending.is_set():
            now = monotonic()
            if now >= data_deadline or (pong_deadline is not None and now >= pong_deadline):
                raise TimeoutError("public stream inactive")
            if now >= ping_at:
                sock.ping(PING)
                ping_at, pong_deadline = now + 20, now + 10
            try:
                opcode, raw = sock.recv_data(control_frame=True)
            except ws.WebSocketTimeoutException:
                continue
            if self._ending.is_set() or opcode == ws.ABNF.OPCODE_CLOSE:
                return
            if opcode == ws.ABNF.OPCODE_PONG and raw == PING:
                pong_deadline = None
            if opcode != ws.ABNF.OPCODE_TEXT:
                continue  # websocket-client automatically answers server pings.
            if len(raw) > 512 * 1024:
                raise ValueError("oversized public frame")
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if (isinstance(payload, dict) and isinstance(payload.get("stream"), str)
                    and "data" in payload and self._on_data(payload)):
                self._delay = 1
                data_deadline = monotonic() + 60
