"""Independent, standard-library replay and transaction audit of the selected ETH cases."""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import math
import struct
import sys
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
MINUTES = HERE.parent / "no_cci/results"
DATA = HERE.parent / "five_year/data"
sys.path.insert(0, str(HERE.parent))
from strategy_adapter import Bar, read_bars, read_funding  # noqa: E402

CN = timezone(timedelta(hours=8))
DATES = [int(datetime(year, 12, 22, tzinfo=CN).timestamp()) for year in range(2021, 2027)]
START, END = DATES[0], DATES[-1]
WARM = START - 14 * 86400
SECONDS = {"15m": 900, "30m": 1800, "1h": 3600}
FIELDS = (
    "组号 组合名称 交易号 方向 阶段 CCI极值时间 关键K开始时间 进场时间 参考价 成交价 止盈价 止损价 "
    "止损距离% 数量ETH 开仓名义金额 开仓保证金 杠杆 出场时间或区间 出场价 出场原因 双触发判定 "
    "毛盈亏 手续费 净资金费支出 净盈亏 胜负 平仓后余额 期末持仓净浮盈亏 "
    "高斯中轨 同侧外轨 上一根DIF DIF 上一根CCI CCI +DI −DI 顺向DI差 ADX 周期"
).split()


def stamp(t):
    return datetime.fromtimestamp(t, CN).isoformat(timespec="minutes")


def minute_reader():
    """Read just the little-endian contiguous float64 NPY layout emitted by minutes.py."""
    manifest = json.loads((MINUTES / "minutes.json").read_text())
    raw = (MINUTES / "minutes.npy").read_bytes()
    assert not manifest["missing"] and not manifest["nan_rows"]
    assert (manifest["start_ms"], manifest["end_exclusive_ms"]) == (START * 1000, END * 1000)
    assert manifest["npy_sha256"] == hashlib.sha256(raw).hexdigest()
    assert raw[:8] == b"\x93NUMPY\x01\x00"
    pos = 10 + struct.unpack_from("<H", raw, 8)[0]
    layout = ast.literal_eval(raw[10:pos].decode("ascii").strip())
    assert layout == {"descr": "<f8", "fortran_order": False, "shape": ((END - START) // 60, 4)}
    assert len(raw) - pos == 32 * layout["shape"][0]

    def read(t):
        assert START <= t < END and (t - START) % 60 == 0
        return struct.unpack_from("<ddd", raw, pos + (t - START) // 60 * 32)

    return read


@lru_cache(maxsize=1)
def inputs():
    for filename, check in json.loads((DATA / "coverage.json").read_text())["series"].items():
        assert check["sha256"] == hashlib.sha256((DATA / filename).read_bytes()).hexdigest()
        assert not check["missing"] and not check["duplicates"]
    bars = read_bars(DATA / "candles-15m.csv", WARM, END, 900)
    marks = read_bars(DATA / "mark-price-15m.csv", WARM, END, 900)
    funding = read_funding(DATA / "funding.csv", START, END, 900)
    assert len(funding) == 5478
    return bars, marks, funding


@lru_cache(maxsize=3)
def market(sec):
    src, marks, funding = inputs()
    n = sec // 900
    bars = []
    for j in range(0, len(src), n):
        block = src[j : j + n]
        bars.append(
            Bar(
                block[0].time,
                block[0].open,
                max(b.high for b in block),
                min(b.low for b in block),
                block[-1].close,
            )
        )
    return bars, [b.close for b in marks[n - 1 :: n]], funding


@lru_cache(maxsize=4)
def cci_values(sec, period):
    """Raw, unsmoothed CCI on HLC3 using mean absolute deviation."""
    prices = [(b.high + b.low + b.close) / 3 for b in market(sec)[0]]
    cci = [math.nan] * len(prices)
    for i in range(period - 1, len(prices)):
        window = prices[i + 1 - period : i + 1]
        average = sum(window) / period
        deviation = sum(abs(x - average) for x in window) / period
        if deviation > 0:
            cci[i] = (prices[i] - average) / (0.015 * deviation)
    return cci


@lru_cache(maxsize=3)
def directional(sec):
    # Wilder smoothing of directional movement and true range, in cent ticks.
    bars = market(sec)[0]
    prev = bars[0]
    tr = up = down = adx = 0.0
    result = []
    for i, bar in enumerate(bars):
        h, low = round(bar.high * 100), round(bar.low * 100)
        u = h - round(prev.high * 100)
        v = round(prev.low * 100) - low
        pc = round(prev.close * 100)
        decay = 1.0 if i < 14 else 13.0 / 14
        tr = decay * tr + max(h, pc) - min(low, pc)
        up = decay * up + (u if u > max(0, v) else 0)
        down = decay * down + (v if v > max(0, u) else 0)
        plus = 100 * up / tr if tr else 0
        minus = 100 * down / tr if tr else 0
        dx = 100 * abs(up - down) / (up + down) if up + down else 0
        if 13 <= i <= 26:
            adx += dx / 14
        elif i > 26:
            adx += (dx - adx) / 14
        result.append((plus, minus, adx))
        prev = bar
    return result


def signals(config):
    """Only closed bars feed the filter. The first 14 days initialize the indicators."""
    sec = SECONDS[config["tf"]]
    bars, marks, funding = market(sec)
    cci = cci_values(sec, config["cci"])
    dm = directional(sec)
    poles = config["poles"]
    beta = (1 - math.cos(math.tau / config["period"])) / (1.414 ** (2 / poles) - 1)
    alpha = math.sqrt(beta * beta + 2 * beta) - beta
    middle, width = [0.0] * poles, [0.0] * poles
    fast = slow = previous = bars[0].close
    af, al = (2.0 / (1 + config[name]) for name in ("fast", "slow"))
    for i, bar in enumerate(bars):
        prior, last_dif = middle[-1], fast - slow
        typ = (bar.high + bar.low + bar.close) / 3
        tr = max(previous, bar.high) - min(previous, bar.low)
        for k in range(poles):
            middle[k] += alpha * (typ - middle[k])
            width[k] += alpha * (tr - width[k])
            typ, tr = middle[k], width[k]
        fast += af * (bar.close - fast)
        slow += al * (bar.close - slow)
        previous = bar.close
        if bar.time >= START:
            d = (typ > prior) - (typ < prior)
            yield (
                bar,
                marks[i],
                funding.get(bar.time),
                d,
                typ,
                typ + d * config["mult"] * tr,
                last_dif,
                fast - slow,
                *dm[i],
                cci[i - 1],
                cci[i],
            )


def touch(p, o, high, low):
    """Return stop / target / both, trigger price and opening-gap flag."""
    d, sl, tp = p["d"], p["止损价"], p["止盈价"]
    if d * (o - sl) <= 0:
        return "止损", o, True
    if d * (o - tp) >= 0:
        return "止盈", tp, True
    bad = low <= sl if d == 1 else high >= sl
    good = high >= tp if d == 1 else low <= tp
    if bad and good:
        return "双触发", sl, False
    if good:
        return "止盈", tp, False
    return ("止损", sl, False) if bad else None


def exit_event(p, b, sec, minute):
    event = touch(p, b.open, b.high, b.low)
    if event is None:
        return None
    result, trigger, opening = event
    t, duration, resolution, unresolved = b.time, sec, "", False
    if result == "双触发":
        for ts in range(t, t + sec, 60):
            part = touch(p, *minute(ts))
            if part:
                result, trigger, opening = part
                t, duration = ts, 60
                resolution = "按分钟先后"
                if result == "双触发":
                    result, resolution, unresolved = "止损", "同分钟止损优先", True
                break
        else:
            result, resolution, unresolved = "止损", "分钟未触发，父K止损优先", True
    when = stamp(t) if opening else f"{stamp(t)} — {stamp(t + duration)}"
    if result == "止损":
        tick = round(trigger * 100)
        trigger = (tick - p["d"] * math.ceil(tick / 5000)) / 100
    return result, trigger, when, resolution, unresolved


def open_position(cfg, signal, stage, reset, cash, number):
    bar, _, _, d, mid, edge, prev, dif, plus, minus, adx, prev_cci, cci = signal
    if not (
        d * (bar.close - bar.open) > 0 and d * (bar.close - edge) > 0 and d * dif > 0 and d * (dif - prev) > 0
    ):
        return None
    if not (0 < d * cci <= cfg["limit"] and d * (cci - prev_cci) > 0):
        return None
    lead = d * (plus - minus)
    if not (lead >= cfg["di"] and adx > cfg["adx"]):
        return None
    reference = round(bar.close * 100)
    stop = round((edge if stage else mid) * 100, 9)
    stop = math.floor(stop) if d == 1 else math.ceil(stop)
    risk = d * (reference - stop)
    if risk <= 0 or risk * 1000 < round(cfg["stop"] * 10) * reference or risk * 100 >= 8 * reference:
        return None
    fill = reference + d * math.ceil(reference / 5000)
    target = reference + d * math.ceil(cfg["rr"] * risk)
    if d * (target - fill) <= 0:
        return None
    qty = (400_000_000 // fill) / 1000
    nominal = qty * (fill / 100)
    if nominal < 20 or nominal / 10 + nominal * 0.0005 > cash:
        return None
    entered = bar.time + SECONDS[cfg["tf"]]
    return {
        "组号": cfg["id"],
        "组合名称": cfg["label"],
        "交易号": number,
        "方向": "多" if d == 1 else "空",
        "阶段": f"加码 {stage}" if stage else "首单",
        "CCI极值时间": stamp(reset) if stage else "",
        "关键K开始时间": stamp(bar.time),
        "进场时间": stamp(entered),
        "参考价": bar.close,
        "成交价": fill / 100,
        "止盈价": target / 100,
        "止损价": stop / 100,
        "止损距离%": 100 * risk / reference,
        "数量ETH": qty,
        "开仓名义金额": nominal,
        "开仓保证金": nominal / 10,
        "杠杆": 10,
        "手续费": 0.0005 * nominal,
        "净资金费支出": 0.0,
        "胜负": "Open",
        "高斯中轨": mid,
        "同侧外轨": edge,
        "上一根DIF": prev,
        "DIF": dif,
        "上一根CCI": prev_cci,
        "CCI": cci,
        "+DI": plus,
        "−DI": minus,
        "顺向DI差": lead,
        "ADX": adx,
        "周期": cfg["tf"],
        "entered": entered,
        "stage": stage,
        "d": d,
    }


def replay(cfg, records, minute, max_adds=3):
    sec = SECONDS[cfg["tf"]]
    cash = peak = 10000.0
    dd = 0.0
    daily, ledger = [cash], []
    p = reset = None
    side = entries = dual = unresolved = 0
    done = False
    for record in records:
        b, mark, fee, d = record[:4]
        cci = record[-1]
        t = b.time + sec
        closed = None
        if p is not None:
            if fee and p["entered"] < b.time:
                p["净资金费支出"] += p["d"] * p["数量ETH"] * math.prod(fee)
            event = exit_event(p, b, sec, minute)
            if event:
                closed, price, when, resolution, ambiguous = event
                dual += bool(resolution)
                unresolved += ambiguous
                p["手续费"] += price * p["数量ETH"] * 0.0005
                gross = p["d"] * p["数量ETH"] * (price - p["成交价"])
                net = gross - p["手续费"] - p["净资金费支出"]
                cash += net
                p.update(
                    {
                        "出场时间或区间": when,
                        "出场价": price,
                        "出场原因": closed,
                        "双触发判定": resolution,
                        "毛盈亏": gross,
                        "净盈亏": net,
                        "胜负": "Win" if net > 0 else "Loss" if net < 0 else "Flat",
                        "平仓后余额": cash,
                    }
                )
                p = None
        if d and d != side:
            side, entries, reset, done = d, 0, None, False
        if entries and closed:
            reset = None
            done = entries > max_adds or (closed == "止损" and entries > 1)
        if d and p is None and not done:
            # Record the first qualifying close, including the bar on which the prior trade exited.
            if entries and reset is None and d * cci > cfg["limit"]:
                reset = t
            if t < END and (entries == 0 or (reset is not None and reset < t)):
                p = open_position(cfg, record, entries, reset, cash, len(ledger) + 1)
                if p:
                    ledger.append(p)
                    entries += 1
                    reset = None
        equity = cash
        if p:
            floating = p["d"] * p["数量ETH"] * (mark - p["成交价"]) - p["手续费"] - p["净资金费支出"]
            equity += floating
            if t == END:
                p["期末持仓净浮盈亏"] = floating
        peak = max(peak, equity)
        dd = max(dd, (peak - equity) * 100 / peak)
        if (t - START) % 86400 == 0:
            daily.append(equity)
    assert len(daily) == 1827
    years = [daily[(b - START) // 86400] - daily[(a - START) // 86400] for a, b in zip(DATES, DATES[1:])]
    completed = [trade for trade in ledger if "净盈亏" in trade]
    adds = [trade["净盈亏"] for trade in completed if trade["stage"]]
    results = [trade["净盈亏"] for trade in completed]
    wins = [v for v in results if v > 0]
    losses = [-v for v in results if v < 0]
    mw = ml = sw = sl = 0
    for v in results:
        sw, sl = (sw + 1 if v > 0 else 0), (sl + 1 if v < 0 else 0)
        mw, ml = max(mw, sw), max(ml, sl)
    assert math.isclose(cash - 10000, math.fsum(results), abs_tol=1e-6)
    summary = dict(
        trades=len(results),
        wins=len(wins),
        wr=len(wins) * 100 / len(results) if results else 0,
        net=daily[-1] - 10000,
        dd=dd,
        mw=mw,
        ml=ml,
        pf=sum(wins) / sum(losses) if losses else -1,
        adds=len(adds),
        add_net=sum(adds),
        dual=dual,
        unresolved=unresolved,
        open=int(p is not None),
        years=sum(v > 0 for v in years),
        **{f"y{k}": v for k, v in enumerate(years, 1)},
    )
    turnover = math.fsum(v["开仓名义金额"] + v["数量ETH"] * v.get("出场价", 0) for v in ledger)
    extra = {
        "gross": math.fsum(v["毛盈亏"] for v in completed),
        "fees": math.fsum(v["手续费"] for v in completed),
        "funding": math.fsum(v["净资金费支出"] for v in completed),
        "settled": cash - 10000,
        "stress_net": summary["net"] - turnover * 0.0003,
        "drop_best_two": summary["net"] - sum(sorted(wins, reverse=True)[:2]),
    }
    summary.update({k: val for k, val in extra.items() if k in cfg})
    return summary, daily, ledger


def main():
    selected = json.loads((OUT / "selected.json").read_text(encoding="utf-8"))
    if not selected:
        raise ValueError("没有入选组合")
    minute = minute_reader()
    curves, transactions = [], []
    for cfg in selected:
        records = list(signals(cfg))
        summary, daily, ledger = replay(cfg, records, minute)
        summary["base_net"] = replay(cfg, records, minute, 0)[0]["net"]
        for key, value in summary.items():
            if not math.isclose(value, cfg[key], abs_tol=1e-6, rel_tol=1e-10):
                raise ValueError(f"组号 {cfg['id']} 的 {key} 不一致。独立复算 {value}，主程序 {cfg[key]}")
        curves.append(dict(id=cfg["id"], label=cfg["label"], daily=daily))
        transactions.extend(ledger)
        print(f"核对通过  {cfg['id']}  {len(ledger)} 笔  {summary['net']:+.2f} USDT", flush=True)
        del records
    with (OUT / "trade-ledger.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS)
        for trade in transactions:
            cells = [trade.get(k, "") for k in FIELDS]
            writer.writerow([round(v, 10) if isinstance(v, float) else v for v in cells])
    (OUT / "focus.json").write_text(json.dumps(curves, ensure_ascii=False, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
