"""Incremental mark-price checks for pending live entries."""
from decimal import Decimal

from .binance_execution import BinanceExecution, ExchangeError
from .market import _decimal, _integer


MINUTE_MS = 60_000
MARK_CURSOR_KEY = "mark_checked_until_ms"


class MarkDataUnavailable(ValueError):
    """Defer only the affected signal until its mark history is complete."""


def mark_cursor(signal, now_ms):
    first = signal["close_ms"] // MINUTE_MS * MINUTE_MS
    cursor = signal.get(MARK_CURSOR_KEY, first)
    if type(cursor) is not int or not first <= cursor <= now_ms or cursor % MINUTE_MS:
        return first
    return cursor


def checked_marks(exchange, symbol, signal, now_ms):
    """Return the unchecked range, retaining the open minute for the next poll."""
    close_ms = _integer(signal["close_ms"], "close_ms")
    now_ms = _integer(now_ms, "now_ms")
    if now_ms <= close_ms:
        raise MarkDataUnavailable("等待信号收盘后的标记价格 K 线")
    lower, upper = sorted(Decimal(_decimal(signal[key], key)) for key in ("stop", "target"))
    first = close_ms // MINUTE_MS * MINUTE_MS
    cursor = mark_cursor(signal, now_ms)
    if cursor == first:
        signal.pop(MARK_CURSOR_KEY, None)
    if cursor == now_ms:
        return []

    try:
        rows = exchange.mark_history(symbol, cursor, now_ms)
    except ExchangeError as exc:
        if str(exc) != "币安标记价格 K 线存在缺口":
            raise
        raise MarkDataUnavailable("标记价格 K 线暂不完整，等待下一次核验") from exc

    # The API's end is exclusive. Validate continuity across page boundaries
    # and advance only through fully closed minutes inside the original exits.
    expected = (now_ms - cursor + MINUTE_MS - 1) // MINUTE_MS
    if not isinstance(rows, list) or len(rows) != expected:
        raise MarkDataUnavailable("标记价格 K 线暂不完整，等待下一次核验")
    checked = cursor
    for offset, row in enumerate(rows):
        opened = cursor + offset * MINUTE_MS
        try:
            BinanceExecution._validate_mark_row(row, opened)
        except ExchangeError as exc:
            raise MarkDataUnavailable("标记价格 K 线暂不完整，等待下一次核验") from exc
        if opened + MINUTE_MS > now_ms or Decimal(str(row[3])) <= lower or Decimal(str(row[2])) >= upper:
            break
        checked = opened + MINUTE_MS
    if checked > first:
        signal[MARK_CURSOR_KEY] = checked
    return rows
