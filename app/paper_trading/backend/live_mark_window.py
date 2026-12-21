"""Bounded mark-price evidence for the open minute. Owned by LiveFeed's lock."""
from collections import deque
from decimal import Decimal

from .binance_execution import BinanceExecution
from .live_marks import MINUTE_MS


CHECK_MINUTES = 5
CHECK_AFTER_MS = 10_000
MARK_STEP_MS = 1_500
OPEN_MARK_WAIT_MS = 250


class MarkWindow:
    """Only a contiguous 1 Hz stream with independently matched extremes is eligible."""

    def __init__(self):
        self.minutes = deque(maxlen=CHECK_MINUTES + 1)
        self.last = None
        self.validated = None
        self.requested = None

    def push(self, stamp, price, gap):
        if self.last is not None and (gap or stamp // 1000 != self.last // 1000 + 1
                                      or stamp - self.last > MARK_STEP_MS):
            return False
        minute = stamp - stamp % MINUTE_MS
        if not self.minutes or self.minutes[-1][0] != minute:
            self.minutes.append((minute, price, price, 1))
        else:
            _, high, low, count = self.minutes.pop()
            self.minutes.append((minute, max(price, high), min(price, low), count + 1))
        self.last = stamp
        return True

    def check(self, now):
        end = now - now % MINUTE_MS
        if (now - end < CHECK_AFTER_MS or self.requested == end or len(self.minutes) != CHECK_MINUTES + 1
                or self.minutes[-1][0] != end or not 0 <= now - self.last <= MARK_STEP_MS):
            return None
        closed = tuple(self.minutes)[:-1]
        if any(count != 60 for _, _, _, count in closed):
            return None
        self.requested = end
        return closed

    @staticmethod
    def compare(exchange, symbol, closed):
        rows = exchange.mark_history(symbol, closed[0][0], closed[-1][0] + MINUTE_MS)
        if len(rows) != len(closed):
            return False
        for row, (minute, high, low, _) in zip(rows, closed):
            BinanceExecution._validate_mark_row(row, minute)
            if high != Decimal(str(row[2])) or low != Decimal(str(row[3])):
                return False
        return True

    def awaiting_first_tick(self, now, since):
        return (since % MINUTE_MS == 0 and 0 <= now - since < 1000
                and self.validated is not None and 0 <= now - self.validated <= MINUTE_MS + 2 * CHECK_AFTER_MS
                and self.last is not None and self.last // 1000 == since // 1000 - 1
                and now - self.last <= MARK_STEP_MS)

    def current(self, now):
        if (self.validated is None or not 0 <= now - self.validated <= MINUTE_MS + 2 * CHECK_AFTER_MS
                or self.last is None or not 0 <= now - self.last <= MARK_STEP_MS):
            return None
        minute, high, low, count = self.minutes[-1]
        if now - now % MINUTE_MS == minute and count == (self.last - minute) // 1000 + 1:
            return minute, high, low
        return None
