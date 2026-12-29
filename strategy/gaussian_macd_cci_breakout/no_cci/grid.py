"""ETHUSDT 5-year breakout study. Sequential re-entry after a channel reset."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path

import numpy as np
from numba import njit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "results"
DATA = ROOT / "five_year/data"
sys.path.insert(0, str(ROOT))
from sweep.grid import sa, aggregate, dmi, touch  # noqa: E402

WARM = sa.epoch("2021-12-08T00:00:00+08:00")
DATES = [sa.epoch(f"{y}-12-22T00:00:00+08:00") for y in range(2021, 2027)]
START, CUT, END = DATES[0], DATES[4], DATES[-1]
TIMES = ("15m", "30m", "1h")
PERIODS = (100, 144, 200, 250)
POLES = (2, 3, 4)
MULT = (1.0, 1.414, 2.0)
MACDS = ((8, 21), (12, 26), (19, 39))
DI = (0, 5, 10, 15)
ADX = (0, 20, 25, 30)
RR = (1.0, 1.5, 2.0)
STOP = (0.3, 0.5, 0.8)
MAX_STOP = 8
PARAMS = list(product(RR, DI, ADX, STOP))
KEYS = "trades wins wr net dd mw ml pf adds add_net open dual unresolved gross fees funding settled stress_net drop_best_two".split()


def read_source():
    checks = json.loads((DATA / "coverage.json").read_text())["series"]
    for name, rec in checks.items():
        assert rec["missing"] == rec["duplicates"] == 0
        assert hashlib.sha256((DATA / name).read_bytes()).hexdigest() == rec["sha256"]
    m = json.loads((OUT / "minutes.json").read_text())
    path = OUT / "minutes.npy"
    assert m["official_sha256_verified"] == m["source_count"]
    assert m["start_ms"] == START * 1000 and m["end_exclusive_ms"] == END * 1000
    assert m["missing"] == m["nan_rows"] == 0
    assert hashlib.sha256(path.read_bytes()).hexdigest() == m["npy_sha256"]
    mins = np.load(path, allow_pickle=False)
    assert mins.shape == ((END - START) // 60, 4) and np.isfinite(mins).all()
    assert (mins[:, 2] > 0).all() and (mins[:, 2] <= np.minimum(mins[:, 0], mins[:, 3])).all()
    assert (mins[:, 1] >= np.maximum(mins[:, 0], mins[:, 3])).all()
    bars, marks = [
        sa.read_bars(DATA / name, WARM, END, 900) for name in ("candles-15m.csv", "mark-price-15m.csv")
    ]
    grouped = mins.reshape(-1, 15, 4)
    rebuilt = np.column_stack(
        (grouped[:, 0, 0], grouped[:, :, 1].max(1), grouped[:, :, 2].min(1), grouped[:, -1, 3])
    )
    main = np.array([(b.open, b.high, b.low, b.close) for b in bars[(START - WARM) // 900 :]])
    idx = np.flatnonzero(np.any(rebuilt != main, axis=1))
    assert idx.tolist() == [p["index"] for p in m["mismatch_samples"]]
    return bars, marks, mins


@njit
def gaussian(raw, period, poles):
    beta = (1 - math.cos(math.tau / period)) / (1.414 ** (2 / poles) - 1)
    alpha = math.sqrt(beta * beta + 2 * beta) - beta
    state = np.zeros((2, poles))
    out = np.empty((len(raw), 2))
    prev = raw[0, 3]
    for j in range(len(raw)):
        h, lo, c = raw[j, 1], raw[j, 2], raw[j, 3]
        mid = (h + lo + c) / 3
        width = max(h - lo, abs(h - prev), abs(lo - prev))
        for k in range(poles):
            state[0, k] = mid = state[0, k] + alpha * (mid - state[0, k])
            state[1, k] = width = state[1, k] + alpha * (width - state[1, k])
        out[j, 0] = mid
        out[j, 1] = width
        prev = c
    return out


@njit
def dif_line(raw, fast, slow):
    f = s = raw[0, 3]
    dif = np.empty(len(raw))
    for i in range(len(raw)):
        f += 2.0 / (fast + 1) * (raw[i, 3] - f)
        s += 2.0 / (slow + 1) * (raw[i, 3] - s)
        dif[i] = f - s
    return dif


@njit
def features(raw, g, dif, dm, mult, offset):
    x = np.zeros((len(raw) - offset, 7))
    for i in range(offset, len(raw)):
        j = i - offset
        mid = g[i, 0]
        d = 1 if mid > g[i - 1, 0] else (-1 if mid < g[i - 1, 0] else 0)
        edge = mid + d * mult * g[i, 1]
        c = raw[i, 3]
        x[j, 0] = d
        x[j, 1] = d * (c - edge) <= 0
        x[j, 2] = (
            d * (c - edge) > 0
            and d * (c - raw[i, 0]) > 0
            and d * dif[i] > 0
            and d * (dif[i] - dif[i - 1]) > 0
        )
        x[j, 3] = d * (dm[i, 0] - dm[i, 1])
        x[j, 4] = dm[i, 2]
        x[j, 5] = d * math.floor(round(d * mid * 100, 9))
        x[j, 6] = d * math.floor(round(d * edge * 100, 9))
    return x


@njit(nogil=True)
def replay(raw, ix, mins, minutes, ends, i0, i1, rr, di, ad, dist, max_add):
    balance = peak = value = 10000.0
    direction = entries = held = stage = 0
    finished = reset = False
    entered = -1
    qty = entry = sl = tp = carry = openfee = dd = 0.0
    wins = closed = adds = dual = unresolved = sw = loss_run = mw = ml = 0
    biggest = second = winp = lossp = addsum = gross = fees = fs = turnover = 0.0
    annual = np.zeros(5)
    year = 0
    year_start = 10000.0
    for j in range(i0, i1):
        o, h, low, c, mark, charge = raw[j]
        d = int(ix[j, 0])
        hit = 0
        if held:
            if entered + 1 < j:
                carry += held * qty * charge
            hit, price = touch(o, h, low, held, sl, tp)
            if hit == -2:
                dual += 1
                for z in range(j * minutes, (j + 1) * minutes):
                    sub, p = touch(mins[z, 0], mins[z, 1], mins[z, 2], held, sl, tp)
                    if sub:
                        hit, price = sub, p
                        break
                if hit == -2:
                    unresolved += 1
            if hit:
                if hit < 0:
                    tick = round(price * 100)
                    price = (tick - held * ((tick + 4999) // 5000)) / 100
                g = held * qty * (price - entry)
                cost = openfee + qty * price * 0.0005
                total = g - cost - carry
                balance += total
                gross += g
                fees += cost
                fs += carry
                turnover += qty * price
                closed += 1
                if total > 0:
                    wins += 1
                    winp += total
                    if total > biggest:
                        second = biggest
                        biggest = total
                    elif total > second:
                        second = total
                else:
                    lossp -= total
                sw = sw + 1 if total > 0 else 0
                loss_run = loss_run + 1 if total < 0 else 0
                mw = max(mw, sw)
                ml = max(ml, loss_run)
                if stage:
                    adds += 1
                    addsum += total
                held = 0
        if d and d != direction:
            direction = d
            entries = 0
            reset = finished = False
        if entries and hit:
            reset = False
            if entries > 1 and hit < 0:
                finished = True
        if d and not held and not finished and entries <= max_add:
            if entries and ix[j, 1]:
                reset = True
            if (
                (not entries or reset)
                and ix[j, 2]
                and j + 1 < i1
                and (di == 0 or ix[j, 3] >= di)
                and (ad == 0 or ix[j, 4] > ad)
            ):
                stop_ticks = int(ix[j, 6 if entries else 5])
                ct = round(c * 100)
                risk = (ct - stop_ticks) * d
                entry_ticks = ct + d * ((ct + 4999) // 5000)
                target_ticks = ct + d * ((risk * int(2 * rr) + 1) // 2)
                if (
                    risk > 0
                    and risk * 100 < MAX_STOP * ct
                    and risk * 1000 >= round(dist * 10) * ct
                    and d * (target_ticks - entry_ticks) > 0
                ):
                    # 400 USDT at 10x. All rounding uses cents and thousandths of ETH.
                    entry = entry_ticks / 100
                    qty = (400000000 // entry_ticks) / 1000
                    openfee = qty * entry * 0.0005
                    if qty * entry >= 20 and qty * entry / 10 + openfee <= balance:
                        held = d
                        stage = entries
                        entries += 1
                        entered = j
                        sl = stop_ticks / 100
                        tp = target_ticks / 100
                        carry = 0.0
                        turnover += qty * entry
                        reset = False
        value = balance
        if held:
            value += held * (mark - entry) * qty - openfee - carry
        peak = max(peak, value)
        dd = max(dd, 100 * (peak - value) / peak)
        if j + 1 == ends[year]:
            annual[year] = value - year_start
            year_start = value
            year += 1
    net = value - 10000.0
    return (
        closed,
        wins,
        100.0 * wins / closed if closed else 0.0,
        net,
        dd,
        mw,
        ml,
        winp / lossp if lossp else -1.0,
        adds,
        addsum,
        int(held != 0),
        dual,
        unresolved,
        gross,
        fees,
        fs,
        balance - 10000.0,
        net - turnover * 0.0003,
        net - biggest - second,
    ), annual


def sweep():
    started = time.monotonic()
    candles, marks, mins = read_source()
    rows = []
    for tf in TIMES:
        sec = sa.BAR_SECONDS[tf]
        ends = np.array([(t - START) // sec for t in DATES[1:]], dtype=np.int64)
        offset = (START - WARM) // sec
        b, m = [aggregate(s, sec // 900) for s in (candles, marks)]
        rates = sa.read_funding(DATA / "funding.csv", START, END, sec)
        assert len(rates) == 5478
        full = np.array(
            [
                (v.open, v.high, v.low, v.close, w.close, math.prod(rates.get(v.time, (0.0, 0.0))))
                for v, w in zip(b, m)
            ]
        )
        raw = full[offset:]
        dm = dmi(b)
        difs = {pair: dif_line(full, *pair) for pair in MACDS}
        assert len(raw) == ends[-1] and len(raw) * sec == END - START

        def block(args):
            period, poles = args
            group = []
            g = gaussian(full, period, poles)
            for mult, (fast, slow) in product(MULT, MACDS):
                ix = features(full, g, difs[fast, slow], dm, mult, offset)
                for rr, di, adx, stop in PARAMS:

                    def run(lo, hi, add):
                        values, annual = replay(
                            raw, ix, mins, sec // 60, ends, lo, hi, rr, di, adx, stop, add
                        )
                        return dict(zip(KEYS, values)), annual

                    values, annual = run(0, len(raw), 3)
                    assert abs(sum(annual) - values["net"]) < 1e-6
                    assert (
                        abs(values["settled"] - values["gross"] + values["fees"] + values["funding"]) < 1e-6
                    )
                    row = dict(
                        id=0,
                        tf=tf,
                        period=period,
                        poles=poles,
                        mult=mult,
                        fast=fast,
                        slow=slow,
                        di=di,
                        adx=adx,
                        rr=rr,
                        stop=stop,
                        **values,
                    )
                    row["base_net"] = run(0, len(raw), 0)[0]["net"]
                    row.update({f"y{k + 1}": float(v) for k, v in enumerate(annual)})
                    row["years"] = int((annual > 0).sum())
                    for label, lo, hi in [("train", 0, int(ends[3])), ("test", int(ends[3]), len(raw))]:
                        sub = run(lo, hi, 3)[0]
                        for key in ("net", "wr", "trades"):
                            row[label + "_" + key] = sub[key]
                    group.append(row)
            return group

        # Keep load bounded on the Mac running the live service.
        with ThreadPoolExecutor(max_workers=2) as pool:
            for batch in pool.map(block, product(PERIODS, POLES)):
                for row in batch:
                    row["id"] = len(rows) + 1
                    rows.append(row)
                print(
                    tf,
                    row["period"],
                    row["poles"],
                    len(rows),
                    round(time.monotonic() - started, 1),
                    flush=True,
                )
    assert len(rows) == 46656
    with (OUT / "grid.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (OUT / "grid.json").write_text(
        json.dumps(rows, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    )


if __name__ == "__main__":
    sweep()
