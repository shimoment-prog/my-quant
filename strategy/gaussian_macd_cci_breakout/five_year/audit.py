"""Independent checks of all five ETH parameters over 2021-12-22 through 2026-12-22.

Run python3 -B five_year/audit.py after creating all 10 ledgers. The independent
Decimal audit in sweep/audit.py is loaded privately with five-year input paths.
The prices for dual-touch bars are looked up by UTC timestamp. There is no need
to fetch or interpolate the intervening one-minute trading days.
"""

import csv
import hashlib
import importlib.util
import json
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SWEEP = ROOT.parent / "sweep"
WARMUP = "2021-12-08T00:00:00+08:00"
DATES = [f"{year}-12-22T00:00:00+08:00" for year in range(2021, 2027)]
GROUPS = [
    "15m-g250p3-r1-di15-a30-s0.5-cap8",
    "30m-g144p4-r1-di10-a30-s0.5-cap8",
    "15m-g250p4-r1-di15-a30-s0.3-cap8",
    "15m-g200p4-r2-di15-a20-s0.5-cap8",
    "1h-g100p4-r1-di10-a30-s0.3-cap8",
]


def stamp(value):
    return int(datetime.fromisoformat(value).timestamp())


WARM, START, END = map(stamp, [WARMUP, DATES[0], DATES[-1]])


def read(file):
    return json.loads(file.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class MinuteWindows:
    """Expose a sparse UTC time map as the one-minute OHLC slices used by the checker."""

    def __init__(self):
        source = DATA / "raw/optimization-minutes/candles.csv"
        receipt = read(source.with_name("coverage.json"))
        assert receipt["sha256"] == sha(source)
        self.windows = {}
        with source.open() as handle:
            reader = csv.reader(handle)
            assert next(reader) == ["time", "open", "high", "low", "close"]
            for key, *values in reader:
                t = int(key)
                assert START <= t < END and t % 60 == 0 and t not in self.windows
                op, hi, low, close = map(float, values)
                assert 0 < low <= min(op, close) <= max(op, close) <= hi
                self.windows[t] = op, hi, low, close
        assert len(self.windows) == receipt["rows"]

    def __getitem__(self, index):
        assert index.start % 4 == 0 and index.stop == index.start + 4 and index.step is None
        t = START + (index.start // 4) * 60
        return self.windows[t]


def independent_audit():
    spec = importlib.util.spec_from_file_location("gaussian_reference", SWEEP / "audit.py")
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    checker.WARM, checker.START, checker.END, checker.DATA = WARM, START, END, DATA
    checker.minute_bars = lru_cache(maxsize=1)(MinuteWindows)
    return checker


def inputs(checker):
    series = read(DATA / "coverage.json")["series"]
    assert set(series) == {"candles-15m.csv", "mark-price-15m.csv", "funding.csv"}
    for name, info in series.items():
        assert sha(DATA / name) == info["sha256"] and info["missing"] == info["duplicates"] == 0
    assert len(checker.prices("candles-15m.csv", 900)) == (END - WARM) // 900
    fees = checker.funding()
    assert len(fees) == (END - START) // 28800
    native = {}
    for path in (DATA / "raw").glob("funding-*.json"):
        for item in read(path):
            t = (item["fundingTime"] + 500) // 1000
            if START <= t < END:
                assert item["symbol"] == "ETHUSDT" and t not in native
                native[t] = item
    assert native.keys() == fees.keys()
    marks = checker.prices("mark-price-15m.csv", 900)
    estimated = 0
    for t, (rate, price) in fees.items():
        original = native[t]
        assert rate == Decimal(original["fundingRate"])
        quoted = original.get("markPrice")
        if quoted:
            assert price == Decimal(quoted)
        else:
            estimated += 1
            assert price == Decimal(str(marks[(t - WARM) // 900].o))
    print("Settlement events, estimated opening marks", len(fees), estimated, flush=True)


def verify_totals(path, summary, match):
    """Check annual aggregates without assigning an open trade's unrealized PnL to wins."""
    record = read(path)
    stats = record["meta"]["simulation"]
    for k in stats:
        assert summary[k] == stats[k], k
    trades = record["trades"]
    eq = record["equity"]
    by_time = {row["time"]: row["equity"] for row in eq}
    match(summary["min_equity"], min(by_time.values()))
    match(summary["max_distance"], max(t["stop_pct"] for t in trades))
    assert summary["max_distance"] < 8
    assert len(summary["years"]) == 5
    for bucket in summary["years"] + [summary["early"]]:
        a, b = [stamp(bucket[k] + "T00:00:00+08:00") for k in ("begin", "end")]
        closed = [t for t in trades if t["status"] == "closed" and a <= t["exit_bar_start"] < b]
        match(bucket["net"], by_time[b] - by_time[a])
        match(bucket["initial"], by_time[a])
        match(bucket["final"], by_time[b])
        match(bucket["net_pnl"], sum(t["net_pnl"] for t in closed))
        assert len(closed) == bucket["trades"]
        assert sum(t["net_pnl"] > 0 for t in closed) == bucket["wins"]
        assert sum(t["net_pnl"] < 0 for t in closed) == bucket["losses"]
        peak, dd = by_time[a], 0
        for t in range(a, b + 1, eq[1]["time"] - START):
            peak = max(peak, by_time[t])
            dd = max(dd, 100 * (1 - by_time[t] / peak))
        match(bucket["dd"], dd)
    match(sum(row["net"] for row in summary["years"]), summary["net"])


def main():
    if not __debug__:
        raise RuntimeError("Python assertions must be enabled")
    checker = independent_audit()
    inputs(checker)
    totals = [0] * 4
    for i, source in enumerate(GROUPS, 1):
        case = ROOT / "results/cases" / f"{i:02}"
        cfg = read(case / "request.json")
        expected = read(SWEEP / "results/cases" / source / "request.json")
        expected.update(start=DATES[0], warmup_start=WARMUP)
        assert cfg == expected and cfg["max_stop_pct"] == 8 and cfg["dmi_length"] == 14
        assert cfg["end_exclusive"] == DATES[-1]
        stats = read(case / "summary.json")
        assert stats["config"] == cfg and stats["source"] == source
        for key, name in [("main", "result.json"), ("base", "result-base.json")]:
            checked = checker.check_run(case, cfg, False, key == "base", START, END)
            verify_totals(case / "results" / name, stats[key], checker.match)
            totals = [a + b for a, b in zip(totals, checked)]
            print(case.name, key, checked, round(stats[key]["net"], 2), flush=True)
        checker.indicators.cache_clear()
    print("PASSED 10 runs. Entries, dual-touch exits, unresolved, equity points", totals)


if __name__ == "__main__":
    main()
