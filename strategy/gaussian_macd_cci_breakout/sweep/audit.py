"""Independent audit for saved Gaussian sweep cases, including no-addition controls.

Run python3 -B sweep/audit.py after generating results. No network, simulator
imports, ledger CSV or mutation of the stored results is needed.
"""

import argparse
import csv
import hashlib
import json
import math
from array import array
from datetime import datetime
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
BASE = ROOT.parent / "15m"
DATA = BASE / "data"
REFERENCE = json.loads((BASE / "request.json").read_text())
WARM, START, END = [
    int(datetime.fromisoformat(REFERENCE[key]).timestamp())
    for key in ("warmup_start", "start", "end_exclusive")
]
CUT = int(datetime.fromisoformat("2026-09-22T00:00:00+08:00").timestamp())
TICK = D("0.01")
SLIP = D("0.0002")
FEE = D("0.0005")


class Bar(NamedTuple):
    t: int
    o: float
    h: float
    low: float
    c: float
    v: float


def match(a, b, label=None, tolerance=1e-7):
    if not math.isclose(float(a), float(b), rel_tol=0, abs_tol=tolerance):
        raise AssertionError((label, a, b))


@lru_cache(None)
def prices(filename, step):
    with (DATA / filename).open() as f:
        rows = [Bar(int(t) // 1000, *map(float, r)) for t, *r in list(csv.reader(f))[1:]]
    assert [r.t for r in rows] == list(range(WARM, END, 900))
    assert all(0 < r.low <= min(r.o, r.c) <= max(r.o, r.c) <= r.h and r.v >= 0 for r in rows)
    n = step // 900
    grouped = []
    for i in range(0, len(rows), n):
        batch = rows[i : i + n]
        assert len(batch) == n and batch[0].t % step == 0
        grouped.append(
            Bar(
                batch[0].t,
                batch[0].o,
                max(r.h for r in batch),
                min(r.low for r in batch),
                batch[-1].c,
                math.fsum(r.v for r in batch),
            )
        )
    return grouped


@lru_cache(None)
def minute_bars():
    """The minute bars only replace a parent if both brackets were touched intrabar."""
    values = array("d")
    source = DATA / "raw/optimization-minutes/candles.csv"
    receipt = json.loads(source.with_name("coverage.json").read_text())
    assert receipt["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert receipt["verified_15m_ohlc"] == 35040 and not receipt["mismatched_15m_ohlc"]
    with source.open() as f:
        rd = csv.reader(f)
        assert next(rd)[:5] == ["time", "open", "high", "low", "close"]
        for i, row in enumerate(rd):
            assert int(row[0]) == START + 60 * i
            values.extend(map(float, row[1:5]))
    assert len(values) == 4 * (END - START) // 60
    return values


@lru_cache(None)
def funding():
    settlements = {}
    with (DATA / "funding.csv").open() as f:
        for row in csv.DictReader(f):
            ms = int(row["funding_time"])
            t = (ms + 500) // 1000
            assert abs(ms - t * 1000) <= 1000 and t not in settlements
            if START <= t < END:
                settlements[t] = D(row["funding_rate"]), D(row["mark_price"])
    assert list(settlements) == list(range(START, END, 28800))
    return settlements


def smooth(values, alpha, seed):
    output = []
    for x in values:
        seed = (1 - alpha) * seed + alpha * x
        output.append(seed)
    return output


@lru_cache(None)
def common(step):
    """Market and oscillator values independent of the Gaussian parameters."""
    bars = prices("candles-15m.csv", step)
    h = [round(b.h * 100) for b in bars]
    low = [round(b.low * 100) for b in bars]
    c = [round(b.c * 100) for b in bars]
    tr, up, down, typ = [], [], [], []
    for i in range(len(bars)):
        j = max(i - 1, 0)
        tr.append(max(h[i], c[j]) - min(low[i], c[j]))
        u, d = h[i] - h[j], low[j] - low[i]
        up.append(u if u > max(d, 0) else 0)
        down.append(d if d > max(u, 0) else 0)
        typ.append((h[i] + low[i] + c[i]) / 300)

    def wilder(sequence):
        return [0.0] * 13 + smooth(sequence[13:], 1 / 14, math.fsum(sequence[:13]) / 13)

    atr = wilder(tr)
    plus, minus = [[100 * x / y if y else 0 for x, y in zip(wilder(dm), atr)] for dm in (up, down)]
    dx = [100 * abs(p - m) / (p + m) if p + m else 0 for p, m in zip(plus, minus)]
    adx = [0.0] * 13 + wilder(dx[13:])
    cci = [0.0] * 19
    for i in range(19, len(typ)):
        block = typ[i - 19 : i + 1]
        mean = math.fsum(block) / 20
        dev = math.fsum(abs(z - mean) for z in block) / 20
        cci.append((block[-1] - mean) / (0.015 * dev) if dev else 0.0)
    fast, slow = [smooth([r.c for r in bars], 2 / (period + 1), bars[0].c) for period in (12, 26)]
    return (
        typ,
        [x / 100 for x in tr],
        dict(dif=[a - b for a, b in zip(fast, slow)], cci=cci, di_plus=plus, di_minus=minus, adx=adx),
    )


@lru_cache(maxsize=6)
def indicators(step, period, poles):
    typ, width, series = common(step)
    beta = 2 * math.sin(math.pi / period) ** 2 / (1.414 ** (2 / poles) - 1)
    alpha = math.sqrt(beta * (beta + 2)) - beta
    for _ in range(poles):
        typ = smooth(typ, alpha, 0)
        width = smooth(width, alpha, 0)
    return dict(
        **series,
        mid=typ,
        upper=[a + 1.414 * b for a, b in zip(typ, width)],
        lower=[a - 1.414 * b for a, b in zip(typ, width)],
    )


def check_chart(record, bars, values, first, original):
    candles = record["candles"]
    assert len(candles) == len(bars) - first
    for i, actual in enumerate(candles, first):
        b = bars[i]
        assert (actual["time"], actual["open"], actual["high"], actual["low"], actual["close"]) == b[:5]
        match(actual["volume"], b.v)
    keys = set(values)
    if original:
        keys -= {"di_plus", "di_minus", "adx"}
    assert {r["id"] for r in record["indicators"]} == keys
    for series in record["indicators"]:
        ref = values[series["id"]]
        assert len(series["values"]) == len(candles)
        for i, z in enumerate(series["values"], first):
            assert z["time"] == bars[i].t
            match(z["value"], ref[i], (series["id"], i), tolerance=1e-6)


def first_touch(b, sign, stop, target, step, double, unresolved):
    def identify(o, h, low):
        if sign * (o - stop) <= 0:
            return True, o, True, False
        if sign * (o - target) >= 0:
            return False, target, True, False
        sl = low <= stop if sign == 1 else h >= stop
        tp = h >= target if sign == 1 else low <= target
        if sl or tp:
            return sl, stop if sl else target, False, sl and tp

    hit = identify(*b[1:4])
    if not hit:
        return
    ts = b.t
    if hit[3]:
        double.append(ts)
        raw = minute_bars()
        offset = (ts - START) // 60 * 4
        rows = [raw[j : j + 4] for j in range(offset, offset + step // 60 * 4, 4)]
        assert (rows[0][0], max(x[1] for x in rows), min(x[2] for x in rows), rows[-1][3]) == b[1:5]
        for j, row in enumerate(rows):
            hit = identify(*row[:3])
            if hit:
                ts += 60 * j
                step = 60
                break
        assert hit
        if hit[3]:
            unresolved.append(b.t)
    stopped, reference, at_open, _ = hit
    px = D(str(reference))
    if stopped:
        px = adverse(px, -sign)
    return ts, ts + step, px, stopped, at_open


def rounded(price, sign):
    return price.quantize(TICK, rounding=ROUND_CEILING if sign > 0 else ROUND_FLOOR)


def adverse(price, sign):
    return rounded(price * (1 + sign * SLIP), sign)


def check_run(case, cfg, original, base, start=START, through=END):
    if case:
        path = case / "results" / ("result-base.json" if base else "result.json")
        record = json.loads(path.read_bytes())
        meta = record["meta"]
        assert meta["interval"] == cfg["interval"] and meta["symbol"] == "ETHUSDT"
        assert meta["start_time"] == START and meta["end_time"] == END
    step = {"15m": 900, "30m": 1800, "1h": 3600}[cfg["interval"]]
    first = (start - WARM) // step
    bars = prices("candles-15m.csv", step)
    marks = prices("mark-price-15m.csv", step)
    values = indicators(step, cfg["gaussian_period"], cfg["gaussian_poles"])
    if case:
        check_chart(record, bars, values, first, original)
    rates = funding()
    gap, adx, threshold = [cfg.get(k, 0) for k in ("di_min", "adx_min", "min_stop_pct")]
    cap = D(str(cfg.get("max_stop_pct", 0)))
    rr = D(str(cfg["reward_risk"]))
    add_limit = 0 if base else cfg["max_additions"]
    if case:
        ledger, curve = record["trades"], record["equity"]
        assert len(curve) == len(bars) - first + 1 and curve[0] == dict(time=START, equity=10000)
    peak = balance = D("10000")
    dd = 0
    pos = None
    count, sign, entries, side, n_funded = 0, 0, 0, 0, 0
    qty = entry = stop = target = paid = D(0)
    pnl, double, unresolved = [], [], []
    mid, cci, dif = [values[k] for k in ("mid", "cci", "dif")]
    extreme = None
    finished = False
    for i in range(first, (through - WARM) // step):
        b = bars[i]
        direction = (mid[i] > mid[i - 1]) - (mid[i] < mid[i - 1])
        if direction and direction != sign:
            sign, entries, trend, extreme, finished = direction, 0, b.t, None, False
        if pos:
            if b.t > pos["entry_time"] and b.t in rates:
                rate, price = rates[b.t]
                charge = side * qty * rate * price
                paid += charge
                if case:
                    event = pos["funding_events"][n_funded]
                    assert event["time"] == b.t
                    for k, v in zip(("cost", "rate", "mark_price"), (charge, rate, price)):
                        match(event[k], v, k, 1e-10)
                n_funded += 1
            hit = first_touch(b, side, float(stop), float(target), step, double, unresolved)
            if hit:
                ts, end, out, stopped, at_open = hit
                if case:
                    assert (
                        pos["status"] == "closed"
                        and pos["exit_bar_start"] == ts
                        and pos["exit_bar_end"] == end
                    )
                    assert pos["exit_time"] == (ts if at_open else None)
                    assert pos["exit_reason"].startswith("止损" if stopped else "止盈")
                gross = side * qty * (out - entry)
                fees = (entry + out) * qty * FEE
                pnl.append(gross - fees - paid)
                balance += pnl[-1]
                if case:
                    assert len(pos["funding_events"]) == n_funded
                    for k, expected in dict(
                        exit_price=out,
                        gross_pnl=gross,
                        fees=fees,
                        other_costs=paid,
                        net_pnl=pnl[-1],
                        balance_after=balance,
                    ).items():
                        match(pos[k], expected, (count, k))
                pos = None
                if entries:
                    extreme = None
                    if entries > 1 and stopped:
                        finished = True

        if not pos and direction and not finished and entries <= add_limit and b.t + step < through:
            if entries and sign * cci[i] > 200:
                extreme = i
            band = values["upper" if sign > 0 else "lower"][i]
            delta = sign * (values["di_plus"][i] - values["di_minus"][i])
            strength = values["adx"][i]
            if (
                (not entries or (extreme is not None and extreme < i))
                and sign * (b.c - b.o) > 0
                and sign * (b.c - band) > 0
                and sign * dif[i] > 0
                and sign * (dif[i] - dif[i - 1]) > 0
                and 0 < sign * cci[i] <= 200
                and sign * (cci[i] - cci[i - 1]) > 0
                and (not gap or delta >= gap)
                and (not adx or strength > adx)
            ):
                stop = rounded(D(str(band if entries else mid[i])), -sign)
                reference = D(str(b.c))
                risk = sign * (reference - stop)
                pct = 100 * risk / reference
                target = rounded(reference + sign * rr * risk, sign)
                entry = adverse(reference, sign)
                qty = (D("4000") / entry).quantize(D("0.001"), rounding=ROUND_FLOOR)
                if (
                    pct >= D(str(threshold))
                    and (not cap or pct < cap)
                    and sign * (target - entry) > 0
                    and qty * entry >= 20
                    and balance >= qty * entry * (D("0.1") + FEE)
                ):
                    pos = ledger[count] if case else {"entry_time": b.t + step}
                    count += 1
                    side = sign
                    if case:
                        assert pos["id"] == count and pos["stage"] == entries and pos["side"] == side
                        assert pos["direction"] == ("long" if side > 0 else "short")
                        assert (
                            pos["key_time"] == b.t
                            and pos["entry_time"] == b.t + step
                            and pos["trend_time"] == trend
                        )
                        assert all(c["pass"] for c in pos["checks"])
                        assert pos["extreme_time"] == (bars[extreme].t if entries else None)
                        if entries:
                            match(pos["extreme_cci"], cci[extreme])
                        check = dict(
                            key_dif=dif[i],
                            key_cci=cci[i],
                            stop=stop,
                            target=target,
                            quantity=qty,
                            reference=reference,
                            entry_price=entry,
                            entry_notional=entry * qty,
                            margin_used=entry * qty / 10,
                            leverage=10,
                        )
                        if not original:
                            check.update(adx=strength, di_gap=delta, stop_pct=pct)
                        for k, expected in check.items():
                            match(pos[k], expected, (count, k))
                    paid, n_funded = D("0"), 0
                    entries += 1
        value = balance
        if pos:
            value += qty * (side * (D(str(marks[i].c)) - entry) - entry * FEE) - paid
        if case:
            point = curve[i - first + 1]
            assert point["time"] == b.t + step
            match(point["equity"], value, (i, point["time"]))
        peak = max(peak, value)
        dd = max(dd, 100 * (peak - value) / peak)
    wins = sum(p > 0 for p in pnl)
    if not case:
        net = value - D(10000)
        return dict(
            n=len(pnl),
            wins=wins,
            opened=int(bool(pos)),
            settled=sum(pnl),
            net=net,
            dd=dd,
            rate=100 * wins / len(pnl) if pnl else 0,
            ex2=net - sum(sorted((p for p in pnl if p > 0), reverse=True)[:2]),
        )
    if pos:
        assert pos["status"] == "open" and pos["net_pnl"] is None and pos["exit_price"] is None
        match(pos["fees"], entry * qty * FEE)
        match(pos["other_costs"], paid)
        assert len(pos["funding_events"]) == n_funded
    s = meta["simulation"]
    assert count == len(ledger) and s["dual_touch_bars"] == double and s["unresolved"] == unresolved
    assert s["trades"] == len(pnl) and s["wins"] == wins and s["losses"] == sum(p < 0 for p in pnl)
    assert s["open_trades"] == int(bool(pos))
    match(s["win_rate_pct"], 100 * wins / len(pnl) if pnl else 0)
    match(s["net_pnl"], sum(pnl))
    match(s["final_equity"], value)
    match(s["max_drawdown_pct"], dd)
    return count, len(double), len(unresolved), len(curve)


def check_periods(row):
    cfg = dict(
        REFERENCE,
        interval=row["interval"],
        gaussian_period=row["period"],
        gaussian_poles=row["poles"],
        reward_risk=row["rr"],
        di_min=row["di"],
        adx_min=row["adx"],
        min_stop_pct=row["stop"],
    )
    for prefix, begin, until in (
        ("", START, END),
        ("base_", START, END),
        ("train_", START, CUT),
        ("test_", CUT, END),
        ("cap8_", START, END),
        ("cap10_", START, END),
    ):
        cfg["max_stop_pct"] = {"cap8_": 8, "cap10_": 10}.get(prefix, 0)
        actual = check_run(None, cfg, False, prefix == "base_", begin, until)
        for k, v in actual.items():
            if prefix.startswith("cap") and k in {"settled", "ex2"}:
                continue
            match(row[prefix + k], v, (row["id"], prefix + k))
        print(row["id"], prefix or "adds", actual["n"], actual["wins"], round(actual["net"], 2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--original", action="store_true", help="Audit the frozen 15-minute benchmark instead"
    )
    parser.add_argument(
        "--split", action="store_true", help="Check sample full/training/holdout summaries directly"
    )
    parser.add_argument("cases", nargs="*", type=Path)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Do not disable Python assertions")
    for name, info in json.loads((DATA / "coverage.json").read_text())["series"].items():
        assert hashlib.sha256((DATA / name).read_bytes()).hexdigest() == info["sha256"]
        assert not (info["missing"] or info["duplicates"])
    if args.split:
        ids = ["15m-g250p3-r1-di15-a30-s0.5", "30m-g250p4-r1-di10-a30-s0.8", "1h-g250p4-r1.5-di10-a20-s0.5"]
        rows = {r["id"]: r for r in json.loads((ROOT / "results/raw.json").read_text())}
        for uid in ids:
            check_periods(rows[uid])
        return
    cases = [BASE] if args.original else (args.cases or sorted((ROOT / "results/cases").glob("*/")))
    if not cases:
        raise FileNotFoundError("No results to audit")
    totals = [0, 0, 0, 0]
    for case in cases:
        cfg = json.loads((case / "request.json").read_text())
        for k, v in REFERENCE.items():
            if k not in ("interval", "gaussian_period", "gaussian_poles", "reward_risk"):
                assert cfg[k] == v, (k, cfg[k], v)
        if not args.original:
            assert cfg["dmi_length"] == 14
            details = json.loads((ROOT / "results/details.json").read_text())
            ref = next(z for z in details if z["id"] == case.name)
            for key, begin, until in (("train", START, CUT), ("test", CUT, END)):
                actual = check_run(None, cfg, False, False, begin, until)
                m = ref[key]
                for name, metric in (
                    ("n", "trades"),
                    ("wins", "wins"),
                    ("opened", "open_trades"),
                    ("settled", "net_pnl"),
                    ("dd", "max_drawdown_pct"),
                    ("rate", "win_rate_pct"),
                ):
                    match(actual[name], m[metric], (case.name, key, name))
                match(actual["net"] + 10000, m["final_equity"], (case.name, key, "net"))
        for base in (False, True):
            out = check_run(case, cfg, args.original, base)
            totals = [a + b for a, b in zip(totals, out)]
            print(case.name, "base" if base else "adds", out, flush=True)
    if not args.original:
        print("PASSED", len(cases) * 2, "independent subperiod runs")
    print("PASSED", len(cases) * 2, "runs. Entries, dual hits, unresolved, equity points:", totals)


if __name__ == "__main__":
    main()
