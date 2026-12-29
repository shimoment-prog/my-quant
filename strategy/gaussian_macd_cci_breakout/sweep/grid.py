"""ETH trend breakouts. Full-factorial sweep with paired no-add accounts and two fresh subperiods."""

from pathlib import Path
from itertools import product
import sys
import json
import hashlib
import math
from functools import lru_cache

import numpy as np
from numba import njit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "results"
OUT.mkdir(exist_ok=True)
sys.path.insert(0, str(ROOT))
import strategy_adapter as sa  # noqa: E402

SOURCE = ROOT / "15m"
CFG = json.loads((SOURCE / "request.json").read_text())
START, WARM, END = map(sa.epoch, [CFG["start"], CFG["warmup_start"], CFG["end_exclusive"]])
CUT = sa.epoch("2026-09-22T00:00:00+08:00")
PERIODS = (100, 144, 200, 250)
POLES = (2, 3, 4)
RR = (1, 1.5, 2)
DI = (0, 5, 10, 15)
ADX = (0, 20, 25, 30)
STOP = (0, 0.3, 0.5, 0.8)
TIMES = ("15m", "30m", "1h")
MINFILE = SOURCE / "data/raw/optimization-minutes/candles.csv"


def save(path, d):
    path.write_text(json.dumps(d, ensure_ascii=False, allow_nan=False, separators=(",", ":")))


def aggregate(src, n):
    if n == 1:
        return src
    assert len(src) % n == 0
    out = []
    for i in range(0, len(src), n):
        seq = src[i : i + n]
        assert seq[0].time % (n * 900) == 0
        out.append(
            sa.Bar(
                seq[0].time,
                seq[0].open,
                max(b.high for b in seq),
                min(b.low for b in seq),
                seq[-1].close,
                sum(b.volume for b in seq),
            )
        )
    return out


def dmi(bars, n=14):
    result = []
    tr = up = down = dx_sum = adx = 0.0
    for j, b in enumerate(bars):
        h, low = round(b.high * 100), round(b.low * 100)
        if not j:
            ph, pl, pc = h, low, low
        t = max(h - low, abs(h - pc), abs(low - pc))
        u, v = h - ph, pl - low
        a = u if u > v and u > 0 else 0
        m = v if v > u and v > 0 else 0
        ph, pl, pc = h, low, round(b.close * 100)
        if j < n:
            tr += t
            up += a
            down += m
        else:
            tr = tr - tr / n + t
            up = up - up / n + a
            down = down - down / n + m
        p = 100 * up / tr if tr else 0
        q = 100 * down / tr if tr else 0
        dx = 100 * abs(p - q) / (p + q) if p + q else 0
        if n - 1 <= j <= 2 * n - 2:
            dx_sum += dx
            adx = dx_sum / n
        elif j > 2 * n - 2:
            adx = (adx * (n - 1) + dx) / n
        result.append((p, q, adx))
    return np.array(result)


@lru_cache(maxsize=1)
def source():
    path = SOURCE / "data"
    checks = json.loads((path / "coverage.json").read_text())["series"]
    for fn, item in checks.items():
        assert not item["missing"] and not item["duplicates"]
        assert item["sha256"] == hashlib.sha256((path / fn).read_bytes()).hexdigest()
    return tuple(sa.read_bars(path / fn, WARM, END, 900) for fn in ("candles-15m.csv", "mark-price-15m.csv"))


@lru_cache(maxsize=3)
def data(interval):
    sec = sa.BAR_SECONDS[interval]
    bars, marks = [aggregate(x, sec // 900) for x in source()]
    funding = sa.read_funding(SOURCE / "data/funding.csv", START, END, sec)
    assert len(funding) == 1095 and len(bars) == (END - WARM) // sec
    return bars, marks, funding, dmi(bars)


@lru_cache(maxsize=1)
def minute_prices():
    a = np.loadtxt(MINFILE, delimiter=",", skiprows=1)
    assert np.array_equal(a[:, 0], np.arange(START, END, 60))
    mins = a[:, 1:5].reshape(-1, 15, 4)
    reagg = np.column_stack((mins[:, 0, 0], mins[:, :, 1].max(1), mins[:, :, 2].min(1), mins[:, -1, 3]))
    assert np.array_equal(
        reagg, np.array([(b.open, b.high, b.low, b.close) for b in source()[0] if b.time >= START])
    )
    return np.ascontiguousarray(a[:, 1:5])


@njit
def touch(o, h, low, d, sl, tp):
    if d * (o - sl) <= 0:
        return -1, o
    if d * (o - tp) >= 0:
        return 1, tp
    bad = low <= sl if d > 0 else h >= sl
    good = h >= tp if d > 0 else low <= tp
    if bad:
        return (-2 if good else -1), sl
    return (1 if good else 0), tp


@njit
def replay(raw, ix, mins, minutes, i0, i1, rr, di, ad, dist, add, cap=0):
    # Price ticks, lot increments and slip/fee are asserted before this kernel runs.
    value = balance = peak = 10000.0
    direction = entries = held = stage = 0
    finish = extreme = False
    entered = -1
    qty = entry = sl = tp = carry = openfee = dd = 0.0
    wins = closed = adds = addwins = dual = ambig = sw = sloss = mw = ml = wide = over = 0
    biggest = second = winp = lossp = longsum = addsum = gross = fees = fs = turnover = maxstop = 0.0
    lastnet = 0.0
    quarters = np.zeros(4)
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
                    hit, price = touch(mins[z, 0], mins[z, 1], mins[z, 2], held, sl, tp)
                    if hit:
                        break
                assert hit != 0
                if hit == -2:
                    ambig += 1
            if hit:
                if hit < 0:
                    # 2 bps of adverse slippage, rounded outward to whole cents.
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
                over += g < -400
                if held == 1:
                    longsum += total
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
                sloss = sloss + 1 if total < 0 else 0
                mw = max(mw, sw)
                ml = max(ml, sloss)
                if stage:
                    adds += 1
                    addwins += total > 0
                    addsum += total
                held = 0
        if d and d != direction:
            direction = d
            entries = 0
            extreme = finish = False
        if d and not held and not finish:
            if entries:
                if hit:
                    extreme = False
                    if entries > 1 and hit < 0:
                        finish = True
                if entries > add:
                    finish = True
                if ix[j, 1] > 200:
                    extreme = True
            if (
                not finish
                and (not entries or extreme)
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
                    and (not cap or risk * 100 < cap * ct)
                    and risk * 1000 >= round(dist * 10) * ct
                    and d * (target_ticks - entry_ticks) > 0
                ):
                    entry = entry_ticks / 100
                    qty = (400000000 // entry_ticks) / 1000
                    openfee = qty * entry * 0.0005
                    if qty * entry >= 20 and (qty * entry) / 10 + openfee <= balance:
                        held = d
                        stage = entries
                        entries += 1
                        entered = j
                        sl = stop_ticks / 100
                        tp = target_ticks / 100
                        carry = 0.0
                        turnover += qty * entry
                        maxstop = max(maxstop, risk * 100 / ct)
                        wide += risk * 10 >= ct
        value = balance
        if held:
            value += held * (mark - entry) * qty - openfee - carry
        peak = max(peak, value)
        dd = max(dd, 100 * (peak - value) / peak)
        quarters[((j - i0) * 4) // (i1 - i0)] += value - 10000 - lastnet
        lastnet = value - 10000
    return (
        closed,
        wins,
        value - 10000,
        dd,
        closed and 100.0 * wins / closed,
        balance - 10000,
        int(held != 0),
        adds,
        addwins,
        addsum,
        longsum,
        winp / lossp if lossp else -1.0,
        fees,
        fs,
        gross,
        dual,
        ambig,
        mw,
        ml,
        wide,
        over,
        maxstop,
        value - 10000 - biggest - second,
        value - 10000 - turnover * 0.0003,
        quarters[0],
        quarters[1],
        quarters[2],
        quarters[3],
    )


KEYS = "n wins net dd rate settled opened adds addwins addnet long pf fees funding gross dual ambig mw ml wide over maxstop ex2 stress q1 q2 q3 q4".split()


def features(bars, tech, directional, start):
    rows = []
    for j in range(start, len(bars)):
        b, now, prev = bars[j], tech[j], tech[j - 1]
        d = sa.direction(now.mid, prev.mid)
        mid = sa.tick_round(now.mid, 0.01, d < 0)
        edge = sa.tick_round(now.upper if d > 0 else now.lower, 0.01, d < 0)
        p, q, adx = directional[j]
        rows.append(
            (
                d,
                d * now.cci,
                sa.eligible(b, now, prev, d, 200),
                d * (p - q),
                adx,
                round(100 * mid),
                round(100 * edge),
            )
        )
    return np.array(rows, dtype="float64")


def main():
    assert tuple(
        CFG[k]
        for k in (
            "margin",
            "leverage",
            "tick_size",
            "quantity_step",
            "market_slippage_bps",
            "fee_rate",
            "initial_capital",
            "cci_limit",
            "count_exit_bar",
        )
    ) == (400, 10, 0.01, 0.001, 2, 0.0005, 10000, 200, True)
    minutes = minute_prices()
    rows = []
    for interval in TIMES:
        bars, marks, rates, directional = data(interval)
        sec = sa.BAR_SECONDS[interval]
        offset, cut = (START - WARM) // sec, (CUT - START) // sec
        raw = np.array(
            [
                (b.open, b.high, b.low, b.close, m.close, math.prod(rates.get(b.time, (0.0, 0.0))))
                for b, m in zip(bars[offset:], marks[offset:])
            ]
        )
        for period, poles in product(PERIODS, POLES):
            tech = sa.calculate_indicators(bars, dict(CFG, gaussian_period=period, gaussian_poles=poles))
            x = features(bars, tech, directional, offset)
            for rr, di, adx, stop in product(RR, DI, ADX, STOP):
                uid = f"{interval}-g{period}p{poles}-r{rr}-di{di}-a{adx}-s{stop}"

                def run(lo, hi, add, cap=0):
                    a = dict(
                        zip(KEYS, replay(raw, x, minutes, sec // 60, lo, hi, rr, di, adx, stop, add, cap))
                    )
                    assert abs(a["settled"] - a["gross"] + a["fees"] + a["funding"]) < 1e-6
                    return a

                row = dict(
                    id=uid,
                    interval=interval,
                    period=period,
                    poles=poles,
                    rr=rr,
                    di=di,
                    adx=adx,
                    stop=stop,
                    main=bool(di and adx and stop),
                )
                row.update(run(0, len(raw), 3))
                for prefix, z in [
                    ("base", run(0, len(raw), 0)),
                    ("train", run(0, cut, 3)),
                    ("test", run(cut, len(raw), 3)),
                ]:
                    row.update(
                        {
                            prefix + "_" + k: z[k]
                            for k in ("n", "wins", "net", "dd", "rate", "opened", "settled", "ex2")
                        }
                    )
                for cap in (7, 8, 9, 10):
                    sub = run(0, len(raw), 3, cap)
                    row.update(
                        {
                            f"cap{cap}_" + k: sub[k]
                            for k in ("n", "wins", "net", "rate", "dd", "opened", "over", "maxstop")
                        }
                    )
                for prefix, z in [
                    ("cap8_base", run(0, len(raw), 0, 8)),
                    ("cap8_train", run(0, cut, 3, 8)),
                    ("cap8_test", run(cut, len(raw), 3, 8)),
                ]:
                    row.update({prefix + "_" + k: z[k] for k in ("n", "wins", "net", "dd", "rate")})
                row["increment"] = row["net"] - row["base_net"]
                rows.append(row)
                if uid == "15m-g144p2-r1-di0-a0-s0":
                    print("baseline", row, flush=True)
                    checks = json.loads((SOURCE / "results/comparison.json").read_text())
                    for prefix, s in zip(["", "base_"], checks):
                        for k, v in [
                            ("n", "trades"),
                            ("wins", "wins"),
                            ("dd", "max_drawdown_pct"),
                            ("settled", "net_pnl"),
                        ]:
                            assert abs(row[prefix + k] - s[v]) < 1e-5, (k, v, row, s)
                        assert abs(row[prefix + "net"] + 10000 - s["final_equity"]) < 1e-5
            print(interval, period, poles, len(rows), flush=True)
    assert len(rows) == 6912 and sum(r["main"] for r in rows) == 2916
    save(OUT / "raw.json", rows)


if __name__ == "__main__":
    main()
