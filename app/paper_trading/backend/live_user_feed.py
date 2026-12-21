"""Coalesce private USD-M events into read-only reconciliation requests."""
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import partial
from hashlib import blake2s
import json
import threading
import time

from .live_user_socket import UserSocket
from .market import _symbol


@dataclass
class Changes:
    full: bool = False
    balance: bool = False
    income: bool = False
    config: bool = False
    symbols: set = field(default_factory=set)

    def include(self, event):
        """Never use pushed quantities, prices or order states for execution."""
        kind = event["e"]
        self.balance = True
        if kind == "ACCOUNT_UPDATE":
            update = event["a"]
            self.symbols.update(_symbol(p["s"]) for p in update.get("P", []))
            self.income = True
            if update.get("m") == "MARGIN_TYPE_CHANGE":
                self.config = True
        elif kind in {"ORDER_TRADE_UPDATE", "ALGO_UPDATE"}:
            order = event["o"]
            self.symbols.add(_symbol(order["s"]))
            if order.get("x") == "TRADE" or order.get("X") in {"FILLED", "PARTIALLY_FILLED"}:
                self.income = True
        elif kind == "TRADE_LITE":
            self.symbols.add(_symbol(event["s"]))
            self.income = True
        elif kind == "CONDITIONAL_ORDER_TRIGGER_REJECT":
            self.symbols.add(_symbol(event["or"]["s"]))
        elif kind == "ACCOUNT_CONFIG_UPDATE":
            self.config = True
            if "ac" in event:
                self.symbols.add(_symbol(event["ac"]["s"]))
            else:
                self.full = True
        else:
            # Margin calls and new unrecognised event formats merit a full check.
            self.full = True
        if len(self.symbols) > 256:
            self.symbols.clear()
            self.full = True


class UserFeed:
    """One socket per active environment. No trading lock, database or HTTP in callbacks."""

    def __init__(self, environment, clock, wake, socket_factory=UserSocket):
        self.environment, self.clock, self.wake = environment, clock, wake
        self._factory = socket_factory
        self._lock = threading.RLock()
        self._stopped = False
        self._client = self._reader = self._token = None
        self._retired = []
        self._state = "idle"
        self._last_event = None
        self._seen = OrderedDict()
        self._changes = Changes()

    def _retire(self):
        self._token = self._client = None
        self._retired = [r for r in self._retired if r.is_alive()]
        if self._reader:
            self._reader.stop()
            self._retired.append(self._reader)
            self._reader = None
        self._state, self._last_event = "idle", None
        self._changes = Changes()
        self._seen.clear()

    def sync(self, client):
        with self._lock:
            if self._stopped or (self._client is client and (client is None or self._reader.is_alive())):
                return
            self._retire()
            if client is None:
                return
            if client.environment != self.environment:
                raise ValueError("账户推送环境不匹配")
            token = object()
            reader = self._factory(client, partial(self._receive, token), partial(self._status, token))
            self._client, self._reader, self._token = client, reader, token
            self._state = "connecting"
            reader.start()

    def _status(self, token, connected):
        with self._lock:
            if token is not self._token:
                return
            was_connected = self._state == "connected"
            self._state = "connected" if connected else "fallback"
            if connected != was_connected:
                self._seen.clear()
                self._changes.full = True
                self.wake.set()

    def _receive(self, token, event):
        # Deduplicate identical frames, including replays within a burst. Different
        # orders can share a timestamp. Late unique events still trigger REST.
        digest = blake2s(json.dumps(event, sort_keys=True).encode(), digest_size=16).digest()
        with self._lock:
            if token is not self._token or self._state != "connected" or digest in self._seen:
                return
            self._seen[digest] = None
            if len(self._seen) > 256:
                self._seen.popitem(last=False)
            self._last_event = self.clock()
            try:
                self._changes.include(event)
            except (KeyError, TypeError, ValueError, AttributeError):
                self._changes.full = True
            self.wake.set()

    def drain(self):
        with self._lock:
            changes, self._changes = self._changes, Changes()
            return self._state == "connected", changes

    def pending(self):
        with self._lock:
            return self._changes.full or self._changes.balance

    def status(self):
        with self._lock:
            return {"state": self._state, "last_event_ms": self._last_event}

    def stop(self):
        with self._lock:
            self._stopped = True
            self._retire()

    def join(self, deadline):
        for reader in self._retired:
            reader.join(max(0, deadline - time.monotonic()))
