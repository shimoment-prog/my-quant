"""Deadlines for read-only work. Never put an order or a settings write in this pool."""
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait

from .binance_execution import ExchangeError

LOGGER = logging.getLogger(__name__)
# The demo client can make two consecutive six-second requests on failover.
READ_SECONDS = 15.0


class ReadTimeout(ExchangeError):
    def __init__(self, operation):
        super().__init__("只读核验超时，等待重新对账", diagnostics={
            "error_type": "read_timeout", "operation": operation,
        })


def remaining(future, fallback):
    return max(0.0, min(fallback, getattr(future, "read_deadline", fallback)) - time.monotonic())


def overdue(futures):
    now = time.monotonic()
    return any(not f.done() and getattr(f, "read_deadline", float("inf")) <= now for f in futures)


def wait_reads(futures, *, timeout=None):
    """Share a single timeout across the batch, including time spent in the executor queue."""
    stop = time.monotonic() + (READ_SECONDS if timeout is None else timeout)
    pending = [f for f in futures if not f.done()]
    while pending:
        seconds = min(remaining(f, stop) for f in pending)
        if seconds <= 0:
            names = sorted({getattr(f, "read_name", "snapshot") for f in pending if not f.done()})
            if names:
                LOGGER.warning("Live read deadline exceeded %s", ",".join(names))
                raise ReadTimeout(",".join(names))
            break
        # Re-check completion even if a cancelled Future never signals a waiter's event.
        wait(pending, timeout=min(seconds, 0.5))
        pending = [f for f in pending if not f.done()]


class ReadPool(ThreadPoolExecutor):
    """Bound outstanding work even when a library call does not return on socket timeout."""

    def __init__(self, workers, thread_name_prefix):
        super().__init__(workers, thread_name_prefix=thread_name_prefix)
        self._capacity = threading.BoundedSemaphore(workers * 16)
        self._label = thread_name_prefix

    def submit(self, fn, /, *args, **kwargs):
        name = self._label + "." + getattr(fn, "__name__", "read")
        deadline = time.monotonic() + READ_SECONDS
        if not self._capacity.acquire(blocking=False):
            failed = Future()
            failed.set_exception(ReadTimeout(name))
            return failed

        def run():
            if time.monotonic() >= deadline:
                raise ReadTimeout(name)
            value = fn(*args, **kwargs)
            if time.monotonic() >= deadline:
                raise ReadTimeout(name)
            return value

        try:
            result = super().submit(run)
        except BaseException:
            self._capacity.release()
            raise
        result.read_deadline = deadline
        result.read_name = name
        result.add_done_callback(lambda _: self._capacity.release())
        return result
