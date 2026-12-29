"""Per-client direct HTTPS keep-alive. One request per lease, no automatic replay."""

from collections import defaultdict
from contextlib import contextmanager
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
import select
import ssl
import threading
from time import monotonic
from urllib.error import HTTPError


MAX_ERROR_BYTES = 8192


class RestPool:
    """Bound idle sockets by host. Callers already bound concurrency with worker pools."""

    def __init__(self, hosts, factory=HTTPSConnection):
        self._hosts = frozenset(hosts)
        self._factory = factory
        self._lock = threading.Lock()
        self._tls = None
        self._idle = defaultdict(list)
        self._closed = False

    @staticmethod
    def _usable(conn):
        # EOF, unexpected bytes, or readable TLS data on an idle socket:
        # discard instead of risking a write on an ambiguous connection.
        try:
            return conn.sock is not None and not select.select([conn.sock], [], [], 0)[0]
        except (ValueError, OSError):
            return False

    def _take(self, host, timeout):
        with self._lock:
            if self._closed:
                raise OSError("REST transport stopped")
            idle = self._idle[host]
            while idle:
                stamp, conn = idle.pop()
                if 0 <= monotonic() - stamp < 25 and self._usable(conn):
                    conn.timeout = timeout
                    conn.sock.settimeout(timeout)
                    return conn
                conn.close()
            if self._tls is None:
                self._tls = ssl.create_default_context()
        return self._factory(host, timeout=timeout, context=self._tls)

    @contextmanager
    def open(self, request, *, timeout):
        if request.type != "https" or request.host not in self._hosts:
            raise ValueError("Unexpected REST origin")
        conn = self._take(request.host, timeout)
        try:
            # Never follow redirects, use environment proxies or retry a write.
            conn.request(request.get_method(), request.selector, request.data, dict(request.header_items()))
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                # Closing a persistent connection also closes its HTTPResponse.
                # Capture a complete, bounded error body before releasing it.
                # Retain the status and rate-limit headers even on read failure.
                with response:
                    try:
                        body = response.read(MAX_ERROR_BYTES + 1)
                        if len(body) > MAX_ERROR_BYTES or response.length not in (None, 0):
                            body = b""
                    except (HTTPException, OSError, ValueError):
                        body = b""
                raise HTTPError("", response.status, "", response.headers, BytesIO(body))
            with response:
                yield response
                complete = response.isclosed() and not response.will_close and response.length in (None, 0)
            if complete and conn.sock is not None:
                with self._lock:
                    idle = self._idle[request.host]
                    if not self._closed and len(idle) < 12:
                        idle.append((monotonic(), conn))
                        conn = None
        finally:
            if conn is not None:
                conn.close()

    def close(self):
        with self._lock:
            self._closed = True
            for idle in self._idle.values():
                for _, conn in idle:
                    conn.close()
            self._idle.clear()
