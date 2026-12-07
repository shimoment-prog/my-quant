#!/usr/bin/env python3
"""Compare known-at-entry features of baseline Double Keltner wins and losses."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from bisect import bisect_right
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from statistics import median
import sys

HOUR = 3600
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1]))

from directional_movement import wilder_indicators

FEATURES = {
    "wait_bars": "从首次破蓝轨到信号 K 的完整 1h 间隔数",
    "body_atr": "信号 K 顺交易方向的实体除以当前 1h ATR50",
    "body_fraction": "信号 K 实体占该 K 总振幅的比例",
    "reclaim_atr": "信号 K 收盘进入橙轨的距离除以当前 1h ATR50",
    "edge_close": "信号 K 顺交易方向的收盘位置（0 最弱，1 最强）",
    "breach_atr": "基础 K 收盘突破蓝轨的深度除以基础 K 的 1h ATR50",
    "stop_atr": "进场到原止损的距离除以当前 1h ATR50",
    "stop_pct": "进场到原止损的距离占进场价的百分比",
    "atr_pct": "当前 1h ATR50 占进场价的百分比",
    "slope_6h_atr": "去掉信号 K 的 EMA50 过去 6 小时变化，乘交易方向，再除以 1h ATR50",
    "trend_4h_atr": "最后已收盘的 4h EMA20 与 12 小时前相比的变化，乘交易方向，再除以 4h ATR14",
    "market_slope_6h_atr": "去掉信号 K 的 EMA50 过去 6 小时变化，除以 1h ATR50。正值代表市场均线上升",
    "market_trend_4h_atr": "最后已收盘的 4h EMA20 与 12 小时前相比的变化，除以 4h ATR14。正值代表市场均线上升",
    "adx14": "信号 K 收盘确认的 1h Wilder ADX14",
    "aligned_di": "1h 正负 DI 之差乘交易方向，正值代表 DI 顺该单方向",
    "volume_multiple": "信号 K 成交量除以之前 20 根成交量中位数",
}


def higher_frames(candles):
    higher = []
    for start, bunch in groupby(candles, key=lambda item: item["time"] // (4 * HOUR) * (4 * HOUR)):
        bars = list(bunch)
        if [bar["time"] for bar in bars] != [start + i * HOUR for i in range(4)]:
            continue
        higher.append({
            "time": start, "end_time": start + 4 * HOUR,
            "high": max(bar["high"] for bar in bars), "low": min(bar["low"] for bar in bars),
            "close": bars[-1]["close"],
        })
    return higher


def ema(bars, length):
    previous = bars[0]["close"]
    alpha = 2 / (length + 1)
    values = []
    for bar in bars:
        previous = alpha * bar["close"] + (1 - alpha) * previous
        values.append(previous)
    return values


def collect(result, cutoff):
    candles = result["candles"]
    if any(a["end_time"] != b["time"] for a, b in zip(candles, candles[1:])):
        raise ValueError("Expected a contiguous hourly candle series, including warmup")
    indices = {bar["time"]: i for i, bar in enumerate(candles)}
    channel = {series["id"]: {point["time"]: point["value"] for point in series["values"]}
               for series in result["indicators"]}
    mid = channel["kc_inner_middle"]
    atr50 = {t: (upper - mid[t]) / result["meta"]["parameters"]["inner_multiplier"]
             for t, upper in channel["kc_inner_upper"].items()}
    h4 = higher_frames(candles)
    h4_times = [bar["end_time"] for bar in h4]
    h4_ema = ema(h4, 20)
    h4_wilder, h1_wilder = wilder_indicators(h4, 14), wilder_indicators(candles, 14)
    rows = []
    for trade in result["trades"]:
        if trade["status"] != "closed":
            continue
        entry = trade["entry_time"]
        exit_bound = trade["exit_time"] if trade["exit_time"] is not None else trade["exit_bar_end"]
        if entry >= cutoff:
            sample = "holdout"
        elif exit_bound <= cutoff:
            sample = "train"
        else:
            sample = "boundary"
        key, base = trade["key_time"], trade["base_time"]
        idx = indices[key]
        bar = candles[idx]
        if not base <= key < entry or bar["end_time"] != entry:
            raise ValueError(f"Trade {trade['id']} is not a signal-close fill")
        j = bisect_right(h4_times, entry) - 1
        if j < 3 or not h4_times[j] <= entry < h4_times[j] + 4 * HOUR or h4_wilder[j][0] is None:
            raise ValueError(f"Insufficient or misaligned higher timeframe at {entry}")
        side = 1 if trade["direction"] == "long" else -1
        boundary = channel["kc_inner_lower" if side == 1 else "kc_inner_upper"][key]
        body = side * (bar["close"] - bar["open"])
        span = bar["high"] - bar["low"]
        atr = atr50[key]
        if abs(atr - trade["signal_atr"]) > 1e-8:
            raise ValueError(f"Rebuilt ATR differs from signal ATR on {trade['id']}")
        risk = trade["planned_risk"]
        net = trade["net_pnl"]
        volume_base = median(prior["volume"] for prior in candles[idx - 20:idx])
        slope = (mid[candles[idx - 1]["time"]] - mid[candles[idx - 7]["time"]]) / atr
        h4_trend = (h4_ema[j] - h4_ema[j - 3]) / h4_wilder[j][0]
        rows.append({
            "trade_id": trade["id"], "side": trade["direction"], "sample": sample,
            "entry_utc": datetime.fromtimestamp(entry, timezone.utc).isoformat(),
            "last_confirmed_4h_close_utc": datetime.fromtimestamp(h4_times[j], timezone.utc).isoformat(),
            "outcome": "win" if net > 0 else "loss" if net < 0 else "flat",
            "net_usdt": net, "exit_reason": trade["exit_reason"],
            "wait_bars": (key - base) // HOUR,
            "body_atr": body / atr, "body_fraction": body / span if span else 0,
            "reclaim_atr": side * (bar["close"] - boundary) / atr,
            "edge_close": (bar["close"] - bar["low"] if side == 1 else bar["high"] - bar["close"]) / span if span else 0.5,
            "breach_atr": side * (trade["base_boundary"] - trade["base_close"]) / atr50[base],
            "stop_atr": risk / atr, "stop_pct": 100 * risk / trade["entry_price"],
            "atr_pct": 100 * atr / trade["entry_price"],
            "slope_6h_atr": side * slope, "trend_4h_atr": side * h4_trend,
            "market_slope_6h_atr": slope, "market_trend_4h_atr": h4_trend,
            "adx14": h1_wilder[idx][1], "aligned_di": side * h1_wilder[idx][2],
            "volume_multiple": bar["volume"] / volume_base,
        })
    return rows


def stats(rows):
    wins = sum(row["outcome"] == "win" for row in rows)
    return {"trades": len(rows), "wins": wins, "losses": sum(row["outcome"] == "loss" for row in rows),
            "win_rate": round(wins / len(rows), 4) if rows else None,
            "net_usdt": round(sum(row["net_usdt"] for row in rows), 2)}


def diagnostic(rows):
    samples = {part: [row for row in rows if part == "all" or row["sample"] == part]
               for part in ("all", "train", "holdout", "boundary")}
    by_side = {
        part: {side: stats([r for r in group if side == "all" or r["side"] == side])
               for side in ("all", "long", "short")}
        for part, group in samples.items()
    }
    shifts = {}
    for part in ("train", "holdout"):
        shifts[part] = {}
        for side in ("all", "long", "short"):
            subset = [r for r in samples[part] if side == "all" or r["side"] == side]
            shifts[part][side] = {}
            for outcome in ("win", "loss"):
                feature_rows = [r for r in subset if r["outcome"] == outcome]
                shifts[part][side][outcome] = (
                    {key: round(median(row[key] for row in feature_rows), 4) for key in FEATURES}
                    if feature_rows else {})
    cutoffs = {
        "wait <= 8": ("wait_bars", "le", 8),
        "wait 3..18": ("wait_bars", "range", (3, 18)),
        "body >= 0.5 ATR": ("body_atr", "ge", 0.5),
        "body >= 0.8 ATR": ("body_atr", "ge", 0.8),
        "reclaim >= 0.25 ATR": ("reclaim_atr", "ge", 0.25),
        "entry edge >= 0.7": ("edge_close", "ge", 0.7),
        "shorter stop <= 2 ATR": ("stop_atr", "le", 2),
        "stop <= 3 ATR": ("stop_atr", "le", 3),
        "stop <= 4 ATR": ("stop_atr", "le", 4),
        "ATR >= 1%": ("atr_pct", "ge", 1),
        "ADX <= 25": ("adx14", "le", 25),
        "ADX <= 35": ("adx14", "le", 35),
        "EMA50 no steep contrary trend": ("slope_6h_atr", "ge", -0.5),
        "4h direction aligned": ("trend_4h_atr", "ge", 0),
        "4h no steep contrary trend": ("trend_4h_atr", "ge", -0.5),
        "1h directional index aligned": ("aligned_di", "ge", 0),
        "volume >= previous median": ("volume_multiple", "ge", 1),
        "long only": ("side", "eq", "long"),
        "short only": ("side", "eq", "short"),
    }
    predicates = {
        "le": lambda value, limit: value <= limit,
        "ge": lambda value, limit: value >= limit,
        "eq": lambda value, limit: value == limit,
        "range": lambda value, limit: limit[0] <= value <= limit[1],
    }
    hypotheses = {}
    for label, (column, op, threshold) in cutoffs.items():
        predicate = predicates[op]
        hypotheses[label] = {
            part: {"kept": stats([row for row in group if predicate(row[column], threshold)]),
                   "excluded": stats([row for row in group if not predicate(row[column], threshold)])}
            for part, group in samples.items() if part != "boundary"
        }
    hypotheses_by_side = {}
    for label in ("wait <= 8", "reclaim >= 0.25 ATR", "stop <= 3 ATR", "4h no steep contrary trend"):
        column, op, threshold = cutoffs[label]
        predicate = predicates[op]
        hypotheses_by_side[label] = {}
        for part in ("train", "holdout"):
            hypotheses_by_side[label][part] = {}
            for side in ("long", "short"):
                group = [row for row in samples[part] if row["side"] == side]
                hypotheses_by_side[label][part][side] = {
                    "kept": stats([row for row in group if predicate(row[column], threshold)]),
                    "excluded": stats([row for row in group if not predicate(row[column], threshold)]),
                }
    return {"by_sample_and_side": by_side, "feature_medians": shifts,
            "baseline_trade_subsets": hypotheses, "selected_subsets_by_side": hypotheses_by_side,
            "subsets_caution": "过滤旧单是特征筛查，改变持仓占用后的交易路径必须重新回测。"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result", type=Path, default=ROOT.parent / "results/result.json")
    parser.add_argument("--output", type=Path, default=ROOT)
    parser.add_argument("--cutoff", default="2026-08-02T00:00:00Z")
    args = parser.parse_args()
    cutoff_time = datetime.fromisoformat(args.cutoff.replace("Z", "+00:00"))
    if cutoff_time.tzinfo is None:
        raise ValueError("Use a timezone-aware cutoff")
    cutoff = int(cutoff_time.timestamp())
    raw = args.result.read_bytes()
    result = json.loads(raw)
    rows = collect(result, cutoff)
    if not rows:
        raise ValueError("No closed baseline trades to diagnose")
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "trade-features.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = {
        "cutoff_utc": datetime.fromtimestamp(cutoff, timezone.utc).isoformat(),
        "source_result_sha256": hashlib.sha256(raw).hexdigest(),
        "sample_assignment": "训练交易在切点前进场且不晚于切点平仓。留出交易于切点起进场。跨切点单单列。",
        "features": FEATURES,
        **diagnostic(rows),
    }
    (args.output / "loss-diagnostics.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
