"""Nonblocking history reads, isolated from order and live quote workers."""

from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
import threading


class RecoveryReads:
    """Keep at most one in-flight and one replacement read per task and kind."""

    def __init__(self, wake):
        self._wake = wake
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(2, thread_name_prefix="live-recovery")
        self._requests = {}
        self._busy = set()
        self._completed = False
        self._closed = False

    def poll(self, task_id, key, fn, *args, **kwargs):
        """Submit once per stable key. Return a completed Future once, else None."""
        slot = task_id, key[0]
        with self._lock:
            if self._closed:
                return None
            previous = self._requests.get(slot)
            if previous and previous[0] == key:
                if isinstance(previous[1], Future):
                    return self._requests.pop(slot)[1]
                return None
            self._requests[slot] = (key, partial(fn, *args, **kwargs))
            if slot not in self._busy:
                self._busy.add(slot)
                self._pool.submit(self._run, slot)
            return None

    def _run(self, slot):
        with self._lock:
            request = self._requests.get(slot)
            if request is None:
                self._busy.remove(slot)
                return
        result = Future()
        try:
            result.set_result(request[1]())
        except BaseException as exc:
            result.set_exception(exc)
        with self._lock:
            current = self._requests.get(slot)
            if current is request:
                self._requests[slot] = (request[0], result)
                self._completed = True
                self._wake.set()
            elif current is not None:
                # Superseded reads go to the back of the queue. Intermediate
                # versions never consume pool threads or exchange request weight.
                self._pool.submit(self._run, slot)
                return
            self._busy.remove(slot)

    def consume_wake(self):
        """Restore a wake lost during a tick, at most once per completion batch."""
        with self._lock:
            completed, self._completed = self._completed, False
            return completed

    def discard(self, task_id, kind=None):
        with self._lock:
            for slot in list(self._requests):
                if slot[0] == task_id and (kind is None or slot[1] == kind):
                    del self._requests[slot]

    def close(self):
        with self._lock:
            self._closed = True
            self._requests.clear()
            self._completed = False
        self._pool.shutdown(wait=False, cancel_futures=True)
