"""Compare entry filters on chronological ETH samples using the original fill rules."""
from __future__ import annotations

import csv
import json
import sys
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE.parent
sys.path.insert(0, str(RUN.parent))
import strategy_adapter as kc
from diagnose_losses import ema, higher_frames, wilder_indicators

HOUR = 3600
CUT = int(datetime.fromisoformat("2026-08-02T00:00:00+00:00").timestamp())
MID = int(datetime.fromisoformat("2026-04-02T00:00:00+00:00").timestamp())


@dataclass(frozen=True)
class Rule:
    family: str
    threshold: float = 0

    @property
    def name(self):
        return self.family if self.family in ("baseline", "long_only", "short_only", "di_eases") else f"{self.family}:{self.threshold:g}"

    def accepts(self, bar, level, setup, slope, adx, di, prior_di, trend_4h):
        side = setup.side
        close = float(bar.close)
        rail = level.inner_lower if side == 1 else level.inner_upper
        if self.family == "baseline":
            return True
        if self.family == "long_only":
            return side == 1
        if self.family == "short_only":
            return side == -1
        if self.family == "wait_max":
            return bar.time - setup.base.time <= self.threshold * HOUR
        if self.family == "stop_pct_max":
            return side * float(bar.close - setup.stop) / close * 100 <= self.threshold
        if self.family == "stop_atr_max":
            return side * float(bar.close - setup.stop) / level.atr <= self.threshold
        if self.family == "long_trend_4h_min":
            return side == -1 or trend_4h >= self.threshold
        if self.family == "wait_expire":
            return True
        if self.family == "counter_slope_max":
            return -side * slope / level.atr <= self.threshold
        if self.family == "adx_max":
            return adx <= self.threshold
        if self.family == "di_eases":
            return -side * di < -side * prior_di
        if self.family == "body_atr_min":
            return side * float(bar.close - bar.open) / level.atr >= self.threshold
        if self.family == "rail_depth_min":
            return side * (close - rail) / level.atr >= self.threshold
        raise ValueError(self.family)


def replay(bars, levels, adx_di, trend_4h, request, start, end, rule):
    account = request["account"]
    cash = kc.decimal(account["initial_capital"])
    fee = kc.decimal(account["fee_percent"]) / 100
    setup = position = None
    trades, equity, events = [], [], []
    blocked = Counter()
    for i, bar in enumerate(bars):
        if bar.time < start:
            continue
        if bar.time >= end:
            break
        level = levels[i]
        if position is not None:
            exited, cash = kc.close_on_bar(position, bar, cash, fee, request["intrabar"])
            if exited:
                trades.append(position)
                position = None
        else:
            if (setup is not None and rule.family == "wait_expire"
                    and bar.time - setup.base.time > rule.threshold * HOUR):
                blocked[kc.direction(setup.side)] += 1
                setup = None
            close = float(bar.close)
            breach = 1 if close < level.outer_lower else -1 if close > level.outer_upper else 0
            if breach and (setup is None or setup.side != breach):
                boundary = level.outer_lower if breach == 1 else level.outer_upper
                setup = kc.Setup(breach, bar, boundary, bar)
            elif setup is not None:
                setup.extend(bar)
                side = setup.side
                boundary = level.inner_lower if side == 1 else level.inner_upper
                if side * (bar.close - bar.open) > 0 and side * (close - boundary) > 0:
                    if bar.end < end:
                        adx, di = adx_di[i]
                        slope = level.middle - levels[i - 24].middle
                        if rule.accepts(bar, level, setup, slope, adx, di, adx_di[i - 1][1], trend_4h[i]):
                            position, reason = kc.enter(bar, level, setup, cash, request, len(trades) + 1)
                            events.append({"event": reason or "entry"})
                            if position is not None:
                                cash -= position["entry_fee"]
                        else:
                            blocked[kc.direction(side)] += 1
                    setup = None
        floating = 0
        if position is not None:
            side = 1 if position["direction"] == "long" else -1
            floating = side * (bar.close - position["entry_price"]) * position["quantity"]
        equity.append({"time": bar.end, "cash": cash, "equity": cash + floating})
    if position is not None:
        trades.append(position)
    return trades, equity, kc.summarize(trades, equity, account, events), blocked


def metrics(run):
    _, _, summary, blocked = run
    keep = ("closed_trades", "winning_trades", "losing_trades", "open_trades", "win_rate_percent",
            "closed_net_pnl", "net_mark_to_market", "max_drawdown_percent_at_bar_close",
            "profit_factor_net", "fees_paid", "ambiguous_trades", "rejected_entries")
    return {**{key: summary[key] for key in keep}, "suppressed_candidates": dict(blocked),
            "long": summary["long"], "short": summary["short"]}


def main():
    request = json.loads((RUN / "request.json").read_text())
    start, end, warmup = (kc.utc_seconds(request[key], HOUR) for key in ("start", "end", "warmup_start"))
    bars = kc.load_candles(RUN / "data/candles-1h.csv", warmup, end, HOUR,
                           kc.decimal(request["filters"]["tick_size"]))
    settings = request["parameters"]
    levels = kc.channels(bars, settings["ema_length"], settings["atr_length"],
                         settings["inner_multiplier"], settings["outer_multiplier"])
    chart_bars = [
        {"time": bar.time, **{key: float(getattr(bar, key)) for key in ("high", "low", "close")}}
        for bar in bars
    ]
    adx_di = [point[1:] for point in wilder_indicators(chart_bars, 14)]
    hours_4 = higher_frames(chart_bars)
    closes_4 = [bar["end_time"] for bar in hours_4]
    ema_4 = ema(hours_4, 20)
    wilder_4 = wilder_indicators(hours_4, 14)
    trend_4h = []
    for bar in bars:
        index = bisect_right(closes_4, bar.end) - 1
        atr = wilder_4[index][0] if index >= 3 else None
        trend_4h.append((ema_4[index] - ema_4[index - 3]) / atr if atr else None)

    def run(rule, left, right):
        return replay(bars, levels, adx_di, trend_4h, request, left, right, rule)

    base = Rule("baseline")
    whole = run(base, start, end)
    canonical = kc.backtest(bars, request, start, end, HOUR)
    assert whole[0] == canonical["trades"], "baseline trades differ"
    assert whole[1] == canonical["equity"], "baseline equity differs"
    stored = json.loads((RUN / "results/result.json").read_text())
    assert json.loads(kc.json_record(whole[0])) == stored["trades"], "stored trade history differs"

    # Candidate families and selection rules are fixed before evaluating the final segment.
    grid = {
        "wait_max": [6, 12, 18, 24, 36],
        "stop_pct_max": [2, 3, 4, 5],
        "counter_slope_max": [0.5, 1, 1.5, 2],
        "adx_max": [25, 30, 35],
        "body_atr_min": [0.25, 0.5, 0.75],
        "rail_depth_min": [0.25, 0.5, 0.75],
        "di_eases": [0],
    }
    train = {}
    finalists = {}
    for family, thresholds in grid.items():
        eligible = []
        for threshold in thresholds:
            rule = Rule(family, threshold)
            half1 = metrics(run(rule, start, MID))
            half2 = metrics(run(rule, MID, CUT))
            full = metrics(run(rule, start, CUT))
            train[rule.name] = {"first": half1, "second": half2, "full": full}
            if full["closed_trades"] >= 30 and min(half1["closed_trades"], half2["closed_trades"]) >= 10:
                floor = min(half1["net_mark_to_market"], half2["net_mark_to_market"])
                eligible.append((floor, full["net_mark_to_market"], rule))
        if eligible:
            _, _, choice = max(eligible, key=lambda row: row[:2])
            finalists[family] = choice
    comparisons = {}
    for rule in [base, Rule("long_only"), Rule("short_only"), *finalists.values()]:
        comparisons[rule.name] = {
            "train": metrics(run(rule, start, CUT)),
            "validation": metrics(run(rule, CUT, end)),
            "whole": metrics(whole if rule == base else run(rule, start, end)),
        }
    exploratory_rules = (Rule("stop_atr_max", 3), Rule("long_trend_4h_min", -0.5), Rule("wait_expire", 12))
    exploratory = {}
    for rule in exploratory_rules:
        exploratory[rule.name] = {
            "train": metrics(run(rule, start, CUT)),
            "validation": metrics(run(rule, CUT, end)),
            "whole": metrics(run(rule, start, end)),
        }
    stricter_fees = {**request, "account": {**request["account"], "fee_percent": 0.06}}
    cost_stress = {}
    for rule in (base, Rule("short_only"), *finalists.values(), *exploratory_rules):
        cost_stress[rule.name] = {
            period: metrics(replay(bars, levels, adx_di, trend_4h, stricter_fees, left, right, rule))
            for period, left, right in (("train", start, CUT), ("validation", CUT, end), ("whole", start, end))
        }

    output = {
        "selection": "At least 30 train closures and 10 per independent train half. Rank within each family by worse half net PnL, then whole train net PnL.",
        "periods": {"start": request["start"], "train_mid": "2026-04-02T00:00:00Z",
                    "validation_start": "2026-08-02T00:00:00Z", "end": request["end"]},
        "baseline_exact": {"trades": len(stored["trades"]), "equity_points": len(whole[1])},
        "locked_finalists": {family: rule.name for family, rule in finalists.items()},
        "training_grid": train,
        "comparisons": comparisons,
        "exploratory_after_diagnostics": exploratory,
        "fee_stress_percent_per_side": 0.06,
        "fee_stress": cost_stress,
    }
    (HERE / "filter-replay.json").write_text(kc.json_record(output, indent=2))
    columns = ("closed_trades", "winning_trades", "losing_trades", "open_trades",
               "win_rate_percent", "net_mark_to_market", "max_drawdown_percent_at_bar_close", "profit_factor_net")
    with (HERE / "filter-replay.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("rule", "period", *columns))
        for name, periods in {**comparisons, **exploratory}.items():
            for period, data in periods.items():
                writer.writerow((name, period, *(data[key] for key in columns)))
    for name, periods in {**comparisons, **exploratory}.items():
        print(name, *[(period, data["closed_trades"], round(data["win_rate_percent"] or 0, 2),
                       round(data["net_mark_to_market"], 2),
                       round(data["max_drawdown_percent_at_bar_close"], 2))
                      for period, data in periods.items()])


if __name__ == "__main__":
    main()
