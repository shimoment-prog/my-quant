"""Replay the Gaussian breakout and sequential re-entry on linear Binance perpetual candles."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import json
import math
from pathlib import Path


BAR_SECONDS = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600}


@dataclass(frozen=True)
class Bar:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Indicators:
    mid: float
    upper: float
    lower: float
    dif: float
    cci: float | None


def epoch(value):
    return int(datetime.fromisoformat(value).timestamp())


def read_bars(path, start, end, bar_seconds):
    with path.open(newline="") as source:
        rows = csv.DictReader(source)
        time_column = "open_time" if "open_time" in rows.fieldnames else "time"
        bars = []
        for row in rows:
            stamp = int(row[time_column])
            time = stamp // 1000 if stamp >= 10**12 else stamp
            if start <= time < end:
                bars.append(
                    Bar(
                        time,
                        *(float(row[k]) for k in ("open", "high", "low", "close")),
                        float(row.get("volume") or 0),
                    )
                )
    if [bar.time for bar in bars] != list(range(start, end, bar_seconds)):
        raise ValueError(f"{path} does not cover the requested regular {bar_seconds // 60}-minute grid")
    for bar in bars:
        if (
            not all(math.isfinite(x) for x in (bar.open, bar.high, bar.low, bar.close, bar.volume))
            or not (0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high)
            or bar.volume < 0
        ):
            raise ValueError(f"Invalid OHLCV in {path} at {bar.time}")
    return bars


def read_funding(path, start, end, bar_seconds):
    funding = {}
    with path.open(newline="") as source:
        for row in csv.DictReader(source):
            raw = int(row["funding_time"])
            seconds = raw / 1000 if raw >= 10**12 else raw
            time = round(seconds / bar_seconds) * bar_seconds
            if abs(seconds - time) > 1:
                raise ValueError(f"Funding timestamp is off the {bar_seconds // 60}-minute grid: {row}")
            if start <= time < end:
                rate = float(row["funding_rate"])
                mark = float(row["mark_price"])
                if time in funding or not (math.isfinite(rate) and math.isfinite(mark) and mark > 0):
                    raise ValueError(f"Invalid or duplicate funding event: {row}")
                funding[time] = rate, mark
    expected = list(range((start + 28799) // 28800 * 28800, end, 28800))
    if sorted(funding) != expected:
        raise ValueError(
            f"Funding schedule differs from 8-hour grid: {len(funding)} events vs {len(expected)}"
        )
    return funding


def ema_step(previous, value, alpha):
    return previous + alpha * (value - previous)


def calculate_indicators(bars, config):
    poles = config["gaussian_poles"]
    beta = (1 - math.cos(math.tau / config["gaussian_period"])) / (1.414 ** (2 / poles) - 1)
    alpha = -beta + math.sqrt(beta * beta + 2 * beta)
    multiplier = config["gaussian_multiplier"]
    cci_n = config["cci_period"]
    fast_alpha, slow_alpha = (2 / (1 + config[f"macd_{k}"]) for k in ("fast", "slow"))
    price_stages, range_stages = [0.0] * poles, [0.0] * poles
    fast = slow = bars[0].close
    previous_close = bars[0].close
    typical_prices, output = [], []
    for bar in bars:
        typical = (bar.high + bar.low + bar.close) / 3
        typical_prices.append(typical)
        width = max(bar.high - bar.low, abs(bar.high - previous_close), abs(bar.low - previous_close))
        price = typical
        for i in range(poles):
            price_stages[i] = price = ema_step(price_stages[i], price, alpha)
            range_stages[i] = width = ema_step(range_stages[i], width, alpha)
        fast = ema_step(fast, bar.close, fast_alpha)
        slow = ema_step(slow, bar.close, slow_alpha)
        dif = fast - slow
        cci = None
        if len(typical_prices) >= cci_n:
            window = typical_prices[-cci_n:]
            average = sum(window) / cci_n
            deviation = sum(abs(value - average) for value in window) / cci_n
            if deviation > 0:
                cci = (typical - average) / (0.015 * deviation)
        output.append(Indicators(price, price + multiplier * width, price - multiplier * width, dif, cci))
        previous_close = bar.close
    return output


def tick_round(value, step, up):
    units = round(value / step, 9)
    return round((math.ceil(units) if up else math.floor(units)) * step, 10)


def describe(label, value, passed=True):
    return {"label": label, "value": value, "pass": passed}


def protective_exit(bar, side, stop, target):
    if side * (bar.open - stop) <= 0:
        return bar.open, "止损（开盘越过保护价）", True, True, False
    if target is not None and side * (bar.open - target) >= 0:
        return target, "止盈", True, False, False
    adverse, favorable = (bar.low, bar.high) if side == 1 else (bar.high, bar.low)
    hit_stop = side * (adverse - stop) <= 0
    hit_target = target is not None and side * (favorable - target) >= 0
    if hit_stop:
        reason = "止损（同根双触发）" if hit_target else "止损"
        return stop, reason, False, True, hit_target
    if hit_target:
        return target, "止盈", False, False, False
    return None


def close_signal(ind, i, side, limit, *, use_dif=True):
    """Confirmed 4C bars use DIF itself, independent of the standard MACD histogram."""
    cci = ind[i].cci
    if cci is not None and side * cci > limit:
        return "CCI"
    if use_dif and i >= 2 and abs(ind[i - 2].dif) < abs(ind[i - 1].dif) > abs(ind[i].dif):
        return "DIF"
    return None


def settle_funding(trade, funding, time):
    if time in funding and trade["entry_time"] < time:
        rate, price = funding[time]
        charge = trade["side"] * trade["quantity"] * price * rate
        trade["other_costs"] += charge
        trade["funding_events"].append(dict(time=time, rate=rate, mark_price=price, cost=charge))


def local_time(stamp):
    return datetime.fromtimestamp(stamp, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def direction(a, b):
    return int(a > b) - int(a < b)


def eligible(bar, x, prev, d, limit):
    edge = x.upper if d > 0 else x.lower
    return (
        d * (bar.close - bar.open) > 0
        and d * (bar.close - edge) > 0
        and d * x.dif > 0
        and d * (x.dif - prev.dif) > 0
        and x.cci is not None
        and prev.cci is not None
        and 0 < d * x.cci <= limit
        and d * (x.cci - prev.cci) > 0
    )


@dataclass
class Trend:
    side: int = 0
    start: int = -1
    entries: int = 0
    extreme: int = -1
    finished: bool = False
    last_exit: int = -1

    def can_enter(self, i, bars, ind, cfg, held, closed):
        d = direction(ind[i].mid, ind[i - 1].mid)
        if d and d != self.side:
            self.side, self.start = d, i
            self.entries, self.extreme, self.last_exit, self.finished = 0, -1, -1, False
        if not d or held or self.finished:
            return False
        if self.entries:
            if closed:
                self.last_exit = i
                self.extreme = -1
                if self.entries > 1 and closed["exit_reason"].startswith("止损"):
                    self.finished = True
                    return False
                if not cfg["count_exit_bar"]:
                    return False
            if self.entries > cfg["max_additions"]:
                self.finished = True
                return False
            if ind[i].cci is not None and d * ind[i].cci > cfg["cci_limit"]:
                self.extreme = i
            if self.extreme < 0 or i <= self.extreme or self.last_exit < 0:
                return False
        return eligible(bars[i], ind[i], ind[i - 1], d, cfg["cci_limit"])


def make_entry(seq, bars, ind, i, trend, config, balance):
    b, x, prev = bars[i], ind[i], ind[i - 1]
    d, stage = trend.side, trend.entries
    bar_sec = BAR_SECONDS[config["interval"]]
    tick, fee, slip = config["tick_size"], config["fee_rate"], config["market_slippage_bps"] / 10000
    edge = x.upper if d == 1 else x.lower
    stop = tick_round(edge if stage else x.mid, tick, d < 0)
    risk = d * (b.close - stop)
    if risk <= 0:
        return None
    target = None
    if config.get("exit_rule") != "cci_dif_turn":
        target = tick_round(b.close + d * risk * config["reward_risk"], tick, d > 0)
    entry = tick_round(b.close * (1 + d * slip), tick, d > 0)
    if target is not None and d * (target - entry) <= 0:
        return None
    lev = config["leverage"]
    budget = config["margin"] * lev
    qty = tick_round(budget / entry, config["quantity_step"], False)
    notional = qty * entry
    if notional < 20 or notional / lev + notional * fee > balance:
        return None
    label = f"加码 {stage}" if stage else "首单"
    extreme = trend.extreme
    def when(j):
        return local_time(bars[j].time + bar_sec)

    checks = [
        describe("轮次与方向", f"{label} · {when(trend.start)} 转" + ("绿" if d > 0 else "红")),
        describe("高斯中轨", f"{prev.mid:.5f} → {x.mid:.5f}", d * (x.mid - prev.mid) > 0),
        describe("开盘 → 收盘", f"{b.open:.2f} → {b.close:.2f}", d * (b.close - b.open) > 0),
        describe(
            "收盘突破" + ("上轨" if d == 1 else "下轨"),
            f"{b.close:.2f} " + (">" if d == 1 else "<") + f" {edge:.5f}",
            d * (b.close - edge) > 0,
        ),
        describe(
            "MACD 4C · DIF", f"{prev.dif:.6f} → {x.dif:.6f}", d * x.dif > 0 and d * (x.dif - prev.dif) > 0
        ),
        describe(
            "CCI 区间与方向",
            f"{prev.cci:.4f} → {x.cci:.4f}",
            0 < d * x.cci <= config["cci_limit"] and d * (x.cci - prev.cci) > 0,
        ),
        describe("固定止损与目标", f"止损 {stop:.2f}，目标 {target:.2f}，参考距离 {risk:.2f}")
        if target is not None
        else describe("固定中轨止损", f"关键 K 中轨 {x.mid:.5f}，止损 {stop:.2f}", d * (entry - stop) > 0),
    ]
    if stage:
        checks.insert(
            1,
            describe(
                "上次平仓后 CCI 极值",
                f"{when(extreme)} · {ind[extreme].cci:.4f}",
                trend.last_exit <= extreme < i and d * ind[extreme].cci > config["cci_limit"],
            ),
        )
    return dict(
        id=seq,
        side=d,
        direction="long" if d == 1 else "short",
        status="open",
        phase=label,
        stage=stage,
        trend_time=bars[trend.start].time,
        extreme_time=bars[extreme].time if stage else None,
        extreme_cci=ind[extreme].cci if stage else None,
        key_time=b.time,
        entry_time=b.time + bar_sec,
        reference=b.close,
        entry_price=entry,
        stop=stop,
        target=target,
        quantity=qty,
        margin_used=notional / lev,
        entry_notional=notional,
        leverage=lev,
        fees=fee * notional,
        other_costs=0.0,
        funding_events=[],
        key_dif=x.dif,
        previous_dif=prev.dif,
        key_cci=x.cci,
        previous_cci=prev.cci,
        checks=checks,
        exit_time=None,
        exit_bar_start=None,
        exit_bar_end=None,
        exit_price=None,
        gross_pnl=None,
        net_pnl=None,
        balance_after=None,
        exit_reason=None,
    )


def simulate(bars, marks, ind, funding, cfg, intraday=None):
    seconds = BAR_SECONDS[cfg["interval"]]
    use_dif = cfg.get("exit_rule") == "cci_dif_turn"
    dynamic = use_dif or cfg.get("exit_rule") == "cci_fixed_rr"
    if dynamic and (cfg["max_additions"] != 0 or not cfg["exit_cci_limit"] > 0):
        raise ValueError("CCI exit requires first entries only and a positive CCI threshold")
    if dynamic and not use_dif and not cfg["reward_risk"] > 0:
        raise ValueError("A fixed target requires a positive reward/risk multiple")
    start, end = epoch(cfg["start"]), epoch(cfg["end_exclusive"])
    capital = balance = peak = cfg["initial_capital"]
    fee, tick, slip = cfg["fee_rate"], cfg["tick_size"], cfg["market_slippage_bps"] / 10000
    trend = Trend()
    position = None
    dd = 0.0
    trades, equity = [], [dict(time=start, equity=capital)]
    ambiguous, unresolved = [], []
    skipped = 0
    for i, (bar, mark) in enumerate(zip(bars, marks)):
        if bar.time < start:
            continue
        close = bar.time + seconds
        closed = None
        if position:
            t = position
            side, qty = t["side"], t["quantity"]
            # Only positions carried into the settlement boundary owe funding.
            settle_funding(t, funding, bar.time)

            def outcome(candle):
                return protective_exit(candle, side, t["stop"], t["target"])

            hit = outcome(bar)
            exit_bar, duration = bar, seconds
            if hit and hit[-1]:
                ambiguous.append(bar.time)
                if intraday and bar.time in intraday:
                    for sub in intraday[bar.time]:
                        hit = outcome(sub)
                        if hit:
                            exit_bar, duration = sub, 60
                            break
                    assert hit is not None
                if hit[-1]:
                    unresolved.append(bar.time)
            # Both resting orders take precedence over any information from the close.
            signal = None
            if dynamic and not hit:
                signal = close_signal(ind, i, side, cfg["exit_cci_limit"], use_dif=use_dif)
                if signal:
                    # A carried position pays at the boundary before its market exit.
                    settle_funding(t, funding, close)
                    reason = "CCI 提前平仓" if signal == "CCI" else "DIF 绝对值由增转减"
                    hit = bar.close, reason, False, False, False
                    t["exit_cci"] = ind[i].cci
                    if use_dif:
                        t["exit_abs_dif"] = [abs(x.dif) for x in ind[i - 2:i + 1]]
            if hit:
                price, reason, at_open, stopped, both = hit
                if dynamic:
                    t.update(exit_kind=signal or ("止损" if stopped else "止盈"), exit_reference=price)
                if stopped or signal:
                    price = tick_round(price * (1 - side * slip), tick, side < 0)
                gross = side * qty * (price - t["entry_price"])
                fees = t["fees"] + qty * price * fee
                net = gross - fees - t["other_costs"]
                balance += net
                t.update(
                    status="closed",
                    gross_pnl=gross,
                    fees=fees,
                    net_pnl=net,
                    balance_after=balance,
                    exit_time=close if signal else exit_bar.time if at_open else None,
                    exit_bar_start=exit_bar.time,
                    exit_bar_end=exit_bar.time + duration,
                    exit_price=price,
                    exit_reason=reason,
                )
                closed, position = t, None
        # Color changes while in a trade invalidate the prior re-entry sequence.
        if trend.can_enter(i, bars, ind, cfg, position, closed) and close < end:
            position = make_entry(len(trades) + 1, bars, ind, i, trend, cfg, balance)
            if position:
                trend.entries += 1
                trades.append(position)
            else:
                skipped += 1
        value = balance
        if position:
            value += (
                position["side"] * (mark.close - position["entry_price"]) * position["quantity"]
                - position["fees"]
                - position["other_costs"]
            )
        peak = max(peak, value)
        dd = max(dd, 100 * (peak - value) / peak)
        equity.append(dict(time=close, equity=value))
    s = stats(trades)
    s.update(
        final_equity=equity[-1]["equity"],
        max_drawdown_pct=dd,
        name="首单＋最多三次加码" if cfg["max_additions"] else "仅首单",
        dual_touch_bars=ambiguous,
        unresolved=unresolved,
        skipped=skipped,
    )
    return trades, equity, s


def stats(trades):
    items = [t for t in trades if t["status"] == "closed"]
    wins = [t["net_pnl"] for t in items if t["net_pnl"] > 0]
    losses = [t["net_pnl"] for t in items if t["net_pnl"] < 0]
    win_run = loss_run = mw = ml = 0
    for t in items:
        win_run = win_run + 1 if t["net_pnl"] > 0 else 0
        loss_run = loss_run + 1 if t["net_pnl"] < 0 else 0
        mw, ml = max(mw, win_run), max(ml, loss_run)
    return dict(
        trades=len(items),
        open_trades=len(trades) - len(items),
        wins=len(wins),
        losses=len(losses),
        net_pnl=sum(wins) + sum(losses),
        win_rate_pct=100 * len(wins) / len(items) if items else 0,
        profit_factor=-sum(wins) / sum(losses) if losses else None,
        win_streak=mw,
        loss_streak=ml,
        gross_pnl=sum(t["gross_pnl"] for t in items),
        fees=sum(t["fees"] for t in items),
        funding_paid_net=sum(t["other_costs"] for t in items),
    )


def inputs(base):
    cfg = json.loads((base / "request.json").read_text())
    step = BAR_SECONDS[cfg["interval"]]
    warm, start, end = map(epoch, (cfg["warmup_start"], cfg["start"], cfg["end_exclusive"]))
    bars, marks = [
        read_bars(base / "data" / f"{prefix}-{cfg['interval']}.csv", warm, end, step)
        for prefix in ["candles", "mark-price"]
    ]
    rates = read_funding(base / "data/funding.csv", start, end, step)
    return cfg, bars, marks, calculate_indicators(bars, cfg), rates


def resolve_minutes(base, bars, required):
    """Only read official lower-timeframe candles for ambiguous 15-minute exits."""
    import importlib.util
    from concurrent.futures import ThreadPoolExecutor

    path = base / "data/download_binance.py"
    spec = importlib.util.spec_from_file_location("data_source", path)
    src = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(src)
    data, records = {}, []
    by_time = {b.time: b for b in bars}
    daily = base / "data/raw/1m"
    monthly = base / "data/raw/optimization-minutes"

    def archive_key(t):
        day = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
        if not (daily / f"ETHUSDT-1m-{day}.zip").exists() and (monthly / f"ETHUSDT-1m-{day[:7]}.zip").exists():
            return day[:7]
        return day

    sources = {t: archive_key(t) for t in required}
    periods = sorted(set(sources.values()))

    def read(period):
        freq, cache = ("monthly", monthly) if len(period) == 7 else ("daily", daily)
        fname = f"ETHUSDT-1m-{period}.zip"
        url = f"{src.history.BASE_URL}/{freq}/klines/ETHUSDT/1m/{fname}"
        raw, info = src.history.archive_bytes(url, cache)
        return src.history.archive_rows(raw, fname, 60000), info

    with ThreadPoolExecutor(max_workers=4) as pool:
        for period, (rows, info) in zip(periods, pool.map(read, periods)):
            records.append(info)
            for row in rows:
                minute = row[0] // 1000
                parent = minute - minute % 900
                if sources.get(parent) == period:
                    data.setdefault(parent, []).append(Bar(minute, *map(float, row[1:6])))
    for t in required:
        parts = data[t]
        parent = by_time[t]
        assert [p.time for p in parts] == list(range(t, t + 900, 60))
        assert (parts[0].open, max(p.high for p in parts), min(p.low for p in parts), parts[-1].close) == (
            parent.open,
            parent.high,
            parent.low,
            parent.close,
        )
    return data, records


def run_pair(base, cfg, b, m, x, f):
    cache = {}
    while True:
        runs = [simulate(b, m, x, f, dict(cfg, max_additions=n), cache) for n in (cfg["max_additions"], 0)]
        needed = {t for _, _, s in runs for t in s["dual_touch_bars"]}
        if needed <= cache.keys():
            return runs
        cache, sources = resolve_minutes(base, b, set(cache) | needed)
        (base / "data/raw/1m/coverage.json").write_text(json.dumps(sources, indent=2))


def chart_payload(bars, ind):
    candles = [vars(bar) for bar in bars]
    fields = [
        ("mid", "高斯中轨", "price", "#258871"),
        ("upper", "高斯上轨", "price", "#42ac89"),
        ("lower", "高斯下轨", "price", "#42ac89"),
        ("dif", "MACD 4C · DIF", "oscillator", "#5081e8"),
        ("cci", "CCI 20", "oscillator", "#5988dd"),
    ]
    series = []
    for key, name, pane, color in fields:
        series.append(
            dict(
                id=key,
                name=name,
                pane=pane,
                color=color,
                levels=[-200, 0, 200] if key == "cci" else [0] if key == "dif" else [],
                values=[dict(time=b.time, value=round(getattr(p, key), 9)) for b, p in zip(bars, ind)],
            )
        )
    return candles, series


def metadata(cfg, summary, comparison, main):
    desc = (
        "高斯中轨上升看多、下降看空，每段趋势只找一笔首单。阳线收在上轨外且 DIF 为正并上升、CCI 大于 0 且不超过 200 并上升时做多。"
        "空单反向。首单止损固定在信号中轨，按收盘参考价设置 1R。"
    )
    if main:
        desc += (
            "前单平仓后同色趋势延续，先见 CCI 超出同向 200 阈值，再等新关键 K。加码止损改在同侧外轨。"
            "首单盈亏均可继续，加码止损或完成三次即停止本轮。"
        )
    return dict(
        strategy_name="高斯通道 + MACD 4C + CCI · " + summary["name"],
        strategy_description=desc,
        symbol=cfg["symbol"],
        market=cfg["market"],
        currency="USDT",
        quantity_unit="ETH",
        interval=cfg["interval"],
        timezone=cfg["timezone"],
        start_time=epoch(cfg["start"]),
        end_time=epoch(cfg["end_exclusive"]),
        initial_capital=cfg["initial_capital"],
        price_step=cfg["tick_size"],
        quantity_step=cfg["quantity_step"],
        sizing=dict(
            mode="fixed_margin",
            value=cfg["margin"],
            leverage=cfg["leverage"],
            description=f"单笔目标保证金 {cfg['margin']} USDT，{cfg['leverage']} 倍杠杆，数量向下取整至 0.001 ETH，同一时间只持一笔。",
        ),
        parameters={
            "高斯通道": "HLC3，2 极点，144 周期，1.414 倍，关闭减滞后及快速模式",
            "MACD 4C": "收盘价 EMA12 减 EMA26，比对相邻两根 DIF",
            "CCI": "HLC3，20 周期，包含 ±200 边界，排除 0",
            "止盈止损": "信号收盘价计算 1R，止损按 0.01 向外取整，保护价固定",
            "加码规则": "平仓 K 可登记极值，之后才可再开，每笔平仓重新等待" if main else "禁用",
        },
        costs={
            "单边手续费": "0.05%，双边收取",
            "滑点": "入场、止损各 2 个基点不利滑点，按价格精度向不利方向取整。止盈触价限价成交",
            "资金费": "用币安实际费率及结算标记价，整点先结算已有持仓，再开新仓。",
        },
        source_description="币安 USD-M ETHUSDT 永续原生 15 分钟成交价和标记价，资金费率接口及 1 分钟成交价日档。北京时间，区间结束时间不含。",
        limitations=[
            "关键 K 收盘价作为入场基准，无法按相同时间保证真实成交。成交价判断止盈止损，权益按每根收盘标记价估算。",
            f"同根双触发 {len(summary['dual_touch_bars'])} 次，用 1 分钟 K 线还原，仍不明确 {len(summary['unresolved'])} 次按止损先到。",
            f"跳过 {summary['skipped']} 个预计成交价达到或越过目标、仓位或资金不足的信号。未模拟订单簿、延迟和交易所强平。",
            "资金图按 UTC 日终汇总，逐笔表用北京时间。期末未平仓计入权益，不计入胜率。",
        ],
        accounting_mode="closed_pnl",
        final_equity=summary["final_equity"],
        equity_time_basis="bar_close",
        comparison=comparison,
        simulation=summary,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=Path, default=Path(__file__).resolve().parent / "15m")
    args = parser.parse_args()
    cfg, b, m, x, f = inputs(args.base)
    first = (epoch(cfg["start"]) - epoch(cfg["warmup_start"])) // BAR_SECONDS[cfg["interval"]]
    candles, series = chart_payload(b[first:], x[first:])
    runs = run_pair(args.base, cfg, b, m, x, f)
    comp = [r[-1] for r in runs]
    dest = args.base / "results"
    dest.mkdir(parents=True, exist_ok=True)

    def save(name, data):
        (dest / name).write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")))

    for (trades, equity, summary), file in zip(runs, ("result.json", "result-base.json")):
        summary["by_stage"] = [stats([t for t in trades if t["stage"] == stage]) for stage in range(4)]
        summary["by_side"] = {
            name: stats([t for t in trades if t["direction"] == name]) for name in ["long", "short"]
        }
        summary["additions"] = stats([t for t in trades if t["stage"]])
        meta = metadata(cfg, summary, comp, file == "result.json")
        save(
            file,
            dict(
                schema_version=1, meta=meta, candles=candles, indicators=series, trades=trades, equity=equity
            ),
        )
        print(summary["name"], summary["trades"], summary["net_pnl"], summary["final_equity"])
    save("comparison.json", comp)


if __name__ == "__main__":
    main()
