"""ETH Gaussian breakout, MACD 4C and CCI. No directional-movement filter."""

from __future__ import annotations

import csv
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
sys.path.insert(0, str(ROOT))
# Share verified input files, tick execution conventions and parameter axes.
from no_cci.grid import (  # noqa: E402
    DATA,
    DATES,
    START,
    END,
    WARM,
    TIMES,
    PERIODS,
    POLES,
    MULT,
    MACDS,
    RR,
    STOP,
    MAX_STOP,
    KEYS,
    sa,
    aggregate,
    touch,
    read_source,
    gaussian,
    dif_line,
)

CCI = (10, 14, 20, 30)
LIMITS = (100, 150, 200, 250)
PARAMS = list(product(RR, LIMITS, STOP))


@njit
def cci_line(raw, length):
    hlc3 = (raw[:, 1] + raw[:, 2] + raw[:, 3]) / 3.0
    val = np.full(len(hlc3), np.nan)
    for i in range(length - 1, len(hlc3)):
        start = i + 1 - length
        mean = 0.0
        for k in range(start, i + 1):
            mean += hlc3[k]
        mean /= length
        mad = 0.0
        for k in range(start, i + 1):
            mad += abs(hlc3[k] - mean)
        mad /= length
        if mad > 0:
            val[i] = (hlc3[i] - mean) / (0.015 * mad)
    return val


@njit
def features(raw, g, dif, cci, mult, offset):
    x = np.zeros((len(raw) - offset, 5))
    for i in range(offset, len(raw)):
        j = i - offset
        mid = g[i, 0]
        d = 1 if mid > g[i - 1, 0] else (-1 if mid < g[i - 1, 0] else 0)
        edge = mid + d * mult * g[i, 1]
        c = raw[i, 3]
        x[j, 0] = d
        x[j, 1] = d * cci[i]
        x[j, 2] = (
            d * (c - edge) > 0
            and d * (c - raw[i, 0]) > 0
            and d * dif[i] > 0
            and d * (dif[i] - dif[i - 1]) > 0
            and d * cci[i] > 0
            and d * (cci[i] - cci[i - 1]) > 0
        )
        x[j, 3] = d * math.floor(round(d * mid * 100, 9))
        x[j, 4] = d * math.floor(round(d * edge * 100, 9))
    return x


@njit(nogil=True)
def replay(raw, ix, mins, minutes, ends, i0, i1, rr, limit, dist, max_add):
    balance = peak = value = 10000.0
    direction = entries = held = stage = 0
    finished = extreme = False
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
            extreme = finished = False
        if entries and hit:
            extreme = False
            if entries > 1 and hit < 0:
                finished = True
        if d and not held and not finished and entries <= max_add:
            if entries and ix[j, 1] > limit:
                extreme = True
            if (
                (not entries or extreme)
                and ix[j, 2]
                and j + 1 < i1
                and ix[j, 1] <= limit
            ):
                stop_ticks = int(ix[j, 4 if entries else 3])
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
                        extreme = False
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
    OUT.mkdir(exist_ok=True)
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
                (
                    v.open,
                    v.high,
                    v.low,
                    v.close,
                    w.close,
                    math.prod(rates.get(v.time, (0.0, 0.0))),
                )
                for v, w in zip(b, m)
            ]
        )
        raw = full[offset:]
        osc = {n: cci_line(full, n) for n in CCI}
        difs = {pair: dif_line(full, *pair) for pair in MACDS}
        assert len(raw) == ends[-1] and len(raw) * sec == END - START

        def block(args):
            period, poles = args
            group = []
            g = gaussian(full, period, poles)
            for mult, (fast, slow), n in product(MULT, MACDS, CCI):
                ix = features(full, g, difs[fast, slow], osc[n], mult, offset)
                for rr, limit, stop in PARAMS:

                    def run(lo, hi, add):
                        values, annual = replay(
                            raw, ix, mins, sec // 60, ends, lo, hi, rr, limit, stop, add
                        )
                        return dict(zip(KEYS, values)), annual

                    values, annual = run(0, len(raw), 3)
                    assert abs(sum(annual) - values["net"]) < 1e-6
                    assert (
                        abs(
                            values["settled"]
                            - values["gross"]
                            + values["fees"]
                            + values["funding"]
                        )
                        < 1e-6
                    )
                    row = dict(
                        id=0,
                        tf=tf,
                        period=period,
                        poles=poles,
                        mult=mult,
                        fast=fast,
                        slow=slow,
                        cci=n,
                        limit=limit,
                        rr=rr,
                        stop=stop,
                        **values,
                    )
                    row["base_net"] = run(0, len(raw), 0)[0]["net"]
                    row.update({f"y{k + 1}": float(v) for k, v in enumerate(annual)})
                    row["years"] = int((annual > 0).sum())
                    for label, lo, hi in [
                        ("train", 0, int(ends[3])),
                        ("test", int(ends[3]), len(raw)),
                    ]:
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
