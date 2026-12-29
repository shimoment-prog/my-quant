"""Binance request weight shared by clients using the same exchange environment."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
from datetime import timezone
from email.utils import parsedate_to_datetime

LOGGER = logging.getLogger(__name__)


class MarketDataError(ValueError):
    """An upstream response is unavailable or not safe to use as market data."""


class BudgetUnavailable(MarketDataError):
    """Rejected locally, before sending any bytes to the exchange."""


def header(headers, name):
    if headers:
        for key, value in headers.items():
            if str(key).lower() == name:
                return value


def retry_seconds(value, status, now):
    """HTTP delta seconds / HTTP-date, or a Binance absolute epoch in s or ms."""
    fallback = 120 if status == 418 else 60
    try:
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return fallback
        if number >= 10**12:
            number /= 1000
        if number >= 10**9:
            number -= now
        return math.ceil(number) if 0 < number < 10**9 else fallback
    except (ValueError, TypeError, OverflowError):
        try:
            date = parsedate_to_datetime(str(value))
            if not date.tzinfo:
                date = date.replace(tzinfo=timezone.utc)
            delay = math.ceil(date.timestamp() - now)
            return delay if 0 < delay < 10**9 else fallback
        except (TypeError, ValueError, OverflowError, OSError):
            return fallback


class RequestWeightBudget:
    """Local rolling window plus Binance's latest fixed-minute IP counter."""

    def __init__(self, capacity=1800, window_seconds=60, clock=None, wait=None, *, reserve=0, wall=None):
        if capacity <= 0 or window_seconds <= 0 or not 0 <= reserve < capacity:
            raise ValueError("invalid budget or reserve")
        self.capacity, self.reserve, self.window_seconds = capacity, reserve, window_seconds
        self._clock, self._wait, self._wall = clock or time.monotonic, wait or time.sleep, wall or time.time
        self._requests = deque()
        self._lock = threading.Lock()
        self._used = 0
        self._paper_used = 0
        self._estimate = 0
        self._blocked_until = 0.0
        self._cause = self._path = None
        self._generation = 0
        self._reported = self._reported_at = self._limit = None

    def bind(self, path):
        """Restore an exchange cooldown before starting any market or account workers."""
        self._path = path
        try:
            data = json.loads(path.read_text())
            delay = data["until"] - self._wall()
            if 0 < delay < 10**9 and data["status"] in (429, 418):
                self.defer(delay, status=data["status"], persist=False)
        except FileNotFoundError:
            pass
        except (KeyError, ValueError, TypeError, OSError):
            LOGGER.warning("Unreadable cooldown state for %s, waiting 120 seconds", path.name)
            self.defer(120, persist=False)

    def defer(self, seconds, *, status=None, persist=True):
        with self._lock:
            end = self._clock() + seconds
            if end <= self._blocked_until:
                return
            self._blocked_until, self._cause = end, status
            self._generation += 1
            if persist and self._path and status:
                staged = self._path.with_suffix(".tmp")
                try:
                    staged.write_text(json.dumps({"until": self._wall() + seconds, "status": status}))
                    os.replace(staged, self._path)
                except OSError:
                    LOGGER.error("Cannot persist cooldown for %s", self._path.name)

    def observe(self, headers, status=None):
        raw = header(headers, "x-mbx-used-weight-1m")
        if raw is not None and str(raw).isascii() and str(raw).isdigit() and len(str(raw)) <= 10:
            with self._lock:
                now = self._wall()
                same_minute = self._reported_at is not None and int(self._reported_at // 60) == int(now // 60)
                self._reported = max(self._reported if same_minute else 0, int(raw))
                # Multiple workers can submit before the next response arrives.
                self._estimate = max(self._estimate if same_minute else 0, self._reported)
                self._reported_at = now
        if status in (418, 429):
            seconds = retry_seconds(header(headers, "retry-after"), status, self._wall())
            self.defer(seconds, status=status)
            return seconds

    def exchange_info(self, data):
        limits = data.get("rateLimits") if isinstance(data, dict) else None
        for item in limits if isinstance(limits, list) else ():
            if (isinstance(item, dict) and item.get("rateLimitType") == "REQUEST_WEIGHT"
                    and item.get("interval") == "MINUTE" and item.get("intervalNum") == 1
                    and type(item.get("limit")) is int and item["limit"] > 0):
                with self._lock:
                    self._limit = item["limit"]
                break

    def ban_notice(self, status, data):
        # Some Binance 418 responses carry a longer ban in the error message.
        # Only keep the expiry, never the message (which can contain the IP).
        if status != 418 or not isinstance(data, dict) or not isinstance(data.get("msg"), str):
            return
        match = re.search(r"\bbanned until (\d{13}|\d{10})\b", data["msg"], re.IGNORECASE)
        if match:
            expiry = int(match[1]) / (1000 if len(match[1]) == 13 else 1)
            delay = math.ceil(expiry - self._wall())
            if 0 < delay < 10**9:
                self.defer(delay, status=status)

    def _remaining(self, now, wall):
        while self._requests and self._requests[0][0] <= now - self.window_seconds:
            _, weight, paper = self._requests.popleft()
            self._used -= weight
            if paper:
                self._paper_used -= weight
        available = self.capacity - self._used
        current = self._reported_at is not None and int(self._reported_at // 60) == int(wall // 60)
        remote = self._limit - self._estimate if current and self._limit else None
        if remote is not None:
            available = min(available, remote)
        return max(0, available), max(0, remote) if remote is not None else None

    def snapshot(self):
        with self._lock:
            now, wall = self._clock(), self._wall()
            available, remote = self._remaining(now, wall)
            delay = max(0, self._blocked_until - now)
            pressure = self._used / self.capacity
            if remote is not None:
                pressure = max(pressure, 1 - remote / self._limit)
            return {
                "factor": 4 if pressure >= .85 else 2 if pressure >= .65 else 1,
                "capacity": self.capacity, "used": self._used, "reserve": self.reserve,
                "paper_used": self._paper_used,
                "remaining": self.capacity - self._used,
                "regular_available": 0 if delay else max(0, available - self.reserve),
                "exchange_used": self._reported, "exchange_limit": self._limit,
                "exchange_remaining": max(0, self._limit - self._reported) if remote is not None else None,
                "observed_ms": int(self._reported_at * 1000) if self._reported_at is not None else None,
                "cooldown_until_ms": math.ceil((wall + delay) * 1000) if delay else None,
                "status": self._cause if delay else None, "generation": self._generation,
            }

    def acquire(self, weight, stop_event=None, *, priority=False, wait=True, paper=False):
        if type(weight) is not int or not 0 < weight <= self.capacity:
            raise ValueError("request weight exceeds available budget")
        reserve = 0 if priority else self.reserve
        # Paper REST shares the production IP. Leave half the rolling window
        # free for live execution even when all feeds are replaying at once.
        if paper:
            reserve = max(self.reserve, self.capacity // 2)
        if weight + reserve > self.capacity:
            raise BudgetUnavailable("请求权重超过普通额度")
        while True:
            if stop_event is not None and stop_event.is_set():
                raise MarketDataError("historical market request cancelled")
            with self._lock:
                now, wall = self._clock(), self._wall()
                available, remote = self._remaining(now, wall)
                delay = max(0.0, self._blocked_until - now)
                if not delay and weight + reserve <= available:
                    self._requests.append((now, weight, paper))
                    self._used += weight
                    if paper:
                        self._paper_used += weight
                    if remote is not None:
                        self._estimate += weight
                    return
                if not wait:
                    raise BudgetUnavailable("币安限流冷却中" if delay else "可用请求权重不足")
                if self._used + weight + reserve > self.capacity:
                    delay = max(delay, self._requests[0][0] + self.window_seconds - now)
                if remote is not None and weight + reserve > remote:
                    delay = max(delay, 60 - wall % 60)
            delay = min(max(delay, .001), 1.0)
            if stop_event is None:
                self._wait(delay)
            elif stop_event.wait(delay):
                raise MarketDataError("historical market request cancelled")


# Paper data comes from the production host. A demo failover does not change its quota.
PRODUCTION = RequestWeightBudget(reserve=180)
DEMO = RequestWeightBudget(reserve=180)


def bind_cooldowns(runtime):
    PRODUCTION.bind(runtime / "rate-limit-production.json")
    DEMO.bind(runtime / "rate-limit-demo.json")
