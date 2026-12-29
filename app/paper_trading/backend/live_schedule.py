"""Timing and read-only prefetch for Binance live execution."""

from .engine import INTERVAL_MS

PREPARE_MS = 15_000
PREPARED_GRACE_MS = 5_000
POLL_MS = 3_000
RISK_PREPARE_MS = 1_000
RISK_TTL_MS = 2_000


def next_close(task, now):
    step = INTERVAL_MS[task["interval"]]
    return now - now % step + step


def next_delay(jobs, started, now, *, streaming=False):
    """Don't add a full sleep after a round that straddled a close."""
    delay = POLL_MS
    for job in jobs:
        close = next_close(job, started)
        wake = close - PREPARE_MS if started < close - PREPARE_MS else close
        if streaming and started < close - RISK_PREPARE_MS:
            wake = min(wake, close - RISK_PREPARE_MS)
        delay = min(delay, max(0, wake - now))
    return delay / 1000


class ClosePreparation:
    """One read-only preparation per symbol/close. Only the coordinator writes this map."""

    def __init__(self):
        self.pending = {}

    @staticmethod
    def _fetch(exchange, clock, draining, symbol, close):
        # Never continue a backlog of speculative calls into the next candle.
        values = {}
        for name in ("filters", "brackets", "symbol_config"):
            if draining.is_set() or clock() >= close:
                break
            values[name] = getattr(exchange, name)(symbol)
        return values

    def schedule(self, pool, exchange, clock, draining, jobs):
        now = clock()
        for key in list(self.pending):
            if key[1] + PREPARED_GRACE_MS < now:
                self.pending.pop(key).cancel()
        for task in jobs:
            close = next_close(task, now)
            key = task["symbol"], close
            if (task["control"] == "running" and not task.get("order") and not task.get("trade")
                    and close - now <= PREPARE_MS and key not in self.pending):
                self.pending[key] = pool.submit(self._fetch, exchange, clock, draining, *key)

    def invalidate(self, symbol):
        for key in list(self.pending):
            if key[0] == symbol:
                self.pending.pop(key).cancel()

    def get(self, symbol, now, name):
        # A missed or failed prefetch is never a reason to skip a required read.
        for (contract, close), future in self.pending.items():
            if (symbol == contract and close - PREPARE_MS <= now <= close + PREPARED_GRACE_MS
                    and future.done() and not future.cancelled() and future.exception() is None):
                return future.result().get(name)
        return None


# Signed reads are budgeted per environment. No credentials, orders or actual
# exchange responses are stored in the scheduler.
FLAT_MS = 30_000
POSITION_MS = 5_000
URGENT_MS = 1_000
INCOME_MS = 60_000
MODE_MS = 300_000
STREAM_FLAT_MS = 60_000
STREAM_POSITION_MS = 10_000


def due(last, now, interval):
    return last is None or not 0 <= now - last < interval


def urgent(task):
    trade = task.get("trade") or {}
    close = trade.get("manual_close")
    return bool(task.get("order") or (close and not close.get("final"))
                or (trade.get("emergency_id") and not trade.get("emergency_residual"))
                or (task["control"] == "closing" and not close)
                or (trade and task["control"] != "takeover"
                    and (task["control"] != "blocked" or not trade.get("stop_id_confirmed"))
                    and not trade.get("protection_pair_active")))


def period(task, streaming=False, factor=1):
    if urgent(task):
        return URGENT_MS
    if task.get("trade") or task.get("position"):
        if (streaming and task["control"] in {"running", "paused"}
                and (task.get("trade") or {}).get("protection_pair_active")):
            return STREAM_POSITION_MS
        return POSITION_MS
    return factor * (STREAM_FLAT_MS if streaming else FLAT_MS)


class RefreshSchedule:
    """Monotonic cadence in exchange milliseconds, with safe clock rollback."""

    def __init__(self):
        self.balance_ms = self.income_ms = None
        self.audited = {}
        self.prepared = {}
        self.revision = 0
        self.streaming = False
        self.factor = 1
        self.follow_up = {}
        self.flat_checks = {}
        self.background = None
        self.flat_reads = {}
        self.risk = None
        self.warm_close = None

    def balance_period(self, exposed):
        if self.streaming:
            return STREAM_POSITION_MS if exposed else STREAM_FLAT_MS * self.factor
        return POSITION_MS if exposed else FLAT_MS * self.factor

    def invalidate(self):
        self.revision += 1
        self.balance_ms = self.income_ms = None
        self.clear_prefetch()

    def clear_prefetch(self):
        self.risk = None
        if self.background is not None:
            self.background.cancel()
            self.background = None
        for _, futures in self.flat_reads.values():
            for future in futures:
                future.cancel()
        self.flat_reads.clear()

    def warm_risk(self, jobs, now):
        if not self.streaming:
            return False
        close = min((next_close(t, now) for t in jobs if t["control"] == "running"
                     and not t.get("trade") and not t.get("order")), default=None)
        if close and close - now <= RISK_PREPARE_MS and self.warm_close != close:
            self.warm_close = close
            return True
        return False

    def flat_audit(self, task, pool, client, hedge, wake):
        """Background workers only perform reads. The coordinator consumes the results."""
        key = task["id"]
        entry = self.flat_reads.get(key)
        if entry is not None and entry[0] == hedge:
            if all(f.done() for f in entry[1]):
                del self.flat_reads[key]
                return entry[1]
            return None
        futures = tuple(pool.submit(fn, task["symbol"]) for fn in
                        (client.positions if hedge else client.position, client.open_orders, client.open_algos))
        self.flat_reads[key] = hedge, futures
        for future in futures:
            future.add_done_callback(lambda _: wake.set())
        return None

    def preclose(self, jobs, now):
        refresh = False
        for job in jobs:
            if job["control"] != "running" or job.get("trade") or job.get("order"):
                continue
            close = next_close(job, now)
            if close - now <= PREPARE_MS and self.prepared.get(job["interval"]) != close:
                self.prepared[job["interval"]] = close
                refresh = True
        return refresh

    def audit_due(self, task, now):
        return due(self.audited.get(task["id"]), now, period(task, self.streaming, self.factor))

    def changed(self, task, now, symbols):
        # A push can beat the REST replica. Recheck the affected position once
        # more after the burst, including trades still waiting for an exit fill.
        identifier = task["id"]
        if task["symbol"] in symbols:
            if task.get("trade") or task.get("order") or task.get("position"):
                self.follow_up[identifier] = now + URGENT_MS
            return True
        if self.follow_up.get(identifier, now + 1) <= now:
            del self.follow_up[identifier]
            return True
        return False

    def confirm_flat(self, task, now, amount, algos):
        """Require a second flat observation before cancelling live protection."""
        identifier = task["id"]
        if amount or not algos:
            self.flat_checks.pop(identifier, None)
            return True
        trade = task["trade"]
        key, first = self.flat_checks.get(identifier, (None, None))
        if key != trade["id"] or now < first:
            first = now
            self.flat_checks[identifier] = (trade["id"], first)
        if now >= first + URGENT_MS:
            return True
        self.follow_up[identifier] = first + URGENT_MS
        return False

    def delay(self, jobs, now, exposed):
        """Wake for the first due check, including paused positions and exits."""
        targets = []
        for task in jobs:
            stamp = self.audited.get(task["id"])
            if stamp is not None:
                targets.append(stamp + period(task, self.streaming, self.factor))
            if task["id"] in self.follow_up:
                targets.append(self.follow_up[task["id"]])
        if self.balance_ms is not None:
            targets.append(self.balance_ms + self.balance_period(exposed))
        if self.income_ms is not None:
            targets.append(self.income_ms + INCOME_MS * self.factor)
        # Never spin while an API is down or a read took longer than its period.
        return max(0.5, (min(targets, default=now + POLL_MS) - now) / 1000)


class AccountReads:
    """One set of futures per round. A qualifying price can request missing reads.

    Both creation and upgrades run under the environment's state lock. Never
    wait for a result while holding that lock.
    """

    def __init__(self, client, pool, started, day, revision):
        self.client, self.pool = client, pool
        self.started, self.day, self.revision = started, day, revision
        self.observed = started
        self.balances = self.income = self.mode = None
        self.account = None
        self.validated = None
        self.pushed = False
        self.flat = {}
        self.risk_started = None
        self.risk_deadline = None
        self.income_checked_ms = None
        self.risk_source = "REST"

    def cancel(self):
        for future in self.futures():
            future.cancel()

    def request_risk(self, schedule, now, exposed):
        if self.risk_started is not None:
            return
        self.risk_started = self.observed if self.futures() else now
        prior = schedule.risk
        if (schedule.streaming and prior and not self.pushed and not self.futures()
                and prior.client is self.client and prior.day == self.day and prior.revision == self.revision
                and 0 <= now - prior.risk_started < RISK_TTL_MS):
            self.income, self.mode = prior.income, prior.mode
            if not exposed:
                self.balances = prior.balances
            self.risk_source = "income_mode" if exposed else "memory"
            self.risk_deadline = prior.risk_started + RISK_TTL_MS
            self.income_checked_ms = prior.account["daily_checked_ms"]
        self.request(income=True, mode=True)

    @property
    def key(self):
        return self.balances, self.income, self.mode

    def request(self, *, balance=False, income=False, mode=False):
        if (balance or income) and self.balances is None:
            self.balances = self.pool.submit(self.client.account)
        if income and self.income is None:
            self.income = self.pool.submit(self.client.income, self.day)
        if mode and self.mode is None:
            self.mode = self.pool.submit(self.client.position_mode)

    def futures(self):
        return [f for f in self.key if f is not None]
