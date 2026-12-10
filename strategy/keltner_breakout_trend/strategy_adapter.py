#!/usr/bin/env python3
"""Hourly Keltner trend breakout with four entry-filter configurations."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from itertools import groupby
from pathlib import Path
from statistics import median

STRATEGIES = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STRATEGIES.parent))
sys.path.insert(0, str(STRATEGIES / "double_keltner_reversal"))
from strategy.double_keltner_reversal.strategy_adapter import (
    Candle, decimal, direction, json_record, summarize, utc_seconds,
)

HOUR = 3600
HIGHER_INTERVAL = 4 * HOUR
VARIANTS = {
    "A": ("基础规则", False, False),
    "B": ("基础规则 + ADX", True, False),
    "C": ("基础规则 + 相对成交额", False, True),
    "D": ("基础规则 + ADX + 相对成交额", True, True),
}
ADX_MIN = Decimal("20")
RELATIVE_QUOTE_MIN = Decimal("1.2")


@dataclass(frozen=True)
class HigherTrend:
    time: int
    close: Decimal
    ema: Decimal
    previous_ema: Decimal

    def direction(self):
        if self.close > self.ema > self.previous_ema:
            return 1
        if self.close < self.ema < self.previous_ema:
            return -1
        return 0


@dataclass(frozen=True)
class Features:
    middle: Decimal
    upper: Decimal | None
    lower: Decimal | None
    atr14: Decimal | None
    adx: Decimal | None
    relative_quote_volume: Decimal | None
    higher: HigherTrend | None


def load_candles(path, start, end, tick):
    candles, quote_volumes = [], []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = ("open", "high", "low", "close", "volume", "quote_volume")
        for row in reader:
            opened_ms = int(row["open_time_ms"])
            opened = opened_ms // 1000
            if not start <= opened < end:
                continue
            expected = start + len(candles) * HOUR
            if opened_ms != expected * 1000 or int(row["close_time_ms"]) + 1 != (opened + HOUR) * 1000:
                raise ValueError(f"Missing, repeated or misaligned candle at UTC {opened}")
            opening, high, low, close, volume, turnover = (decimal(row[key]) for key in fields)
            if not all(value.is_finite() for value in (opening, high, low, close, volume, turnover)):
                raise ValueError(f"Nonfinite candle values at UTC {opened}")
            if not 0 < low <= min(opening, close) <= max(opening, close) <= high or min(volume, turnover) < 0:
                raise ValueError(f"Invalid OHLC or volume at UTC {opened}")
            if any(value % tick for value in (opening, high, low, close)):
                raise ValueError(f"Off-tick candle prices at UTC {opened}")
            candles.append(Candle(opened, opened + HOUR, opening, high, low, close, volume))
            quote_volumes.append(turnover)
    if not candles or candles[-1].end != end:
        raise ValueError("The input does not cover the requested window")
    return candles, quote_volumes


def wilder_atr_and_adx(candles, length):
    """Both smoothing stages use arithmetic-mean seeds in Decimal precision."""
    zero = Decimal(0)
    totals = (zero, zero, zero)
    dx_seed = []
    adx = None
    previous = candles[0]
    points = []
    for count, bar in enumerate(candles, 1):
        tr = max(bar.high - bar.low, abs(bar.high - previous.close), abs(bar.low - previous.close))
        up = bar.high - previous.high
        down = previous.low - bar.low
        plus = up if up > down and up > 0 else zero
        minus = down if down > up and down > 0 else zero
        previous = bar
        values = (tr, plus, minus)
        if count <= length:
            totals = tuple(total + value for total, value in zip(totals, values))
            if count < length:
                points.append((None, None))
                continue
            averages = tuple(total / length for total in totals)
        else:
            averages = tuple(((length - 1) * average + value) / length
                             for average, value in zip(averages, values))
        atr, smoothed_plus, smoothed_minus = averages
        plus_di = 100 * smoothed_plus / atr if atr else zero
        minus_di = 100 * smoothed_minus / atr if atr else zero
        total_di = plus_di + minus_di
        dx = 100 * abs(plus_di - minus_di) / total_di if total_di else zero
        if adx is None:
            dx_seed.append(dx)
            if len(dx_seed) == length:
                adx = sum(dx_seed) / length
        else:
            adx = ((length - 1) * adx + dx) / length
        points.append((atr, adx))
    return points


def calculate_features(candles, quote_volumes):
    channel_volatility = wilder_atr_and_adx(candles, 20)
    directional = wilder_atr_and_adx(candles, 14)
    middle = candles[0].close
    alpha_hourly = Decimal(2) / 21
    alpha_higher = Decimal(2) / 51
    higher_ema = None
    higher = None
    features = []
    for index, bar in enumerate(candles):
        if index:
            middle += alpha_hourly * (bar.close - middle)

        # Four complete UTC hours end on each epoch-aligned 4h boundary.
        if index >= 3 and bar.end % HIGHER_INTERVAL == 0:
            previous_ema = higher_ema
            higher_ema = bar.close if higher_ema is None else higher_ema + alpha_higher * (bar.close - higher_ema)
            if previous_ema is not None:
                higher = HigherTrend(bar.end, bar.close, higher_ema, previous_ema)

        prior_median = median(quote_volumes[index - 20:index]) if index >= 20 else None
        relative = quote_volumes[index] / prior_median if prior_median else None
        atr20 = channel_volatility[index][0]
        upper = middle + 2 * atr20 if atr20 is not None else None
        lower = middle - 2 * atr20 if atr20 is not None else None
        atr14, adx = directional[index]
        features.append(Features(middle, upper, lower, atr14, adx, relative, higher))
    return features


def breakout(bar, previous_bar, feature, previous_feature):
    if feature.higher is None or previous_feature.upper is None:
        return 0
    side = feature.higher.direction()
    if side == 1 and previous_bar.close <= previous_feature.upper and bar.close > feature.upper:
        return side
    if side == -1 and previous_bar.close >= previous_feature.lower and bar.close < feature.lower:
        return side
    return 0


def round_price(price, tick, side):
    rounding = ROUND_CEILING if side == 1 else ROUND_FLOOR
    return (price / tick).to_integral_value(rounding=rounding) * tick


def adverse_fill(reference, side, settings):
    return round_price(reference * (1 + side * settings["slippage"]), settings["tick_size"], side)


def start_position(bar, signal_bar, signal, side, settings, cash, identifier, use_adx, use_volume):
    fill = adverse_fill(bar.open, side, settings)
    tick = settings["tick_size"]
    stop = round_price(fill - side * 2 * signal.atr14, tick, -side)
    if fill <= 0 or stop <= 0 or side * (fill - stop) < tick:
        return None, "invalid_risk"

    step = settings["qty_step"]
    quantity = (settings["notional"] / fill / step).to_integral_value(rounding=ROUND_FLOOR) * step
    notional = quantity * fill
    margin = notional / settings["leverage"]
    fee = notional * settings["fee_rate"]
    if not settings["min_qty"] <= quantity <= settings["max_qty"] or notional < settings["min_notional"]:
        return None, "filters"
    if margin + fee > cash:
        return None, "funds"

    higher = signal.higher
    compare = ">" if side == 1 else "<"
    rail = signal.upper if side == 1 else signal.lower
    checks = [
        ("最近已收盘 4 小时趋势",
         f"收盘 {higher.close} {compare} EMA50 {higher.ema:.5f} {compare} 前值 {higher.previous_ema:.5f}",
         higher.time <= signal_bar.end and higher.direction() == side),
        ("1 小时收盘突破肯特纳通道",
         f"收盘 {signal_bar.close} {compare} 通道边界 {rail:.5f}", side * (signal_bar.close - rail) > 0),
        ("下一根 K 线开盘价加不利滑点成交",
         f"开盘 {bar.open}，成交 {fill}", signal_bar.end == bar.time and side * (fill - bar.open) >= 0),
        ("初始止损取入场价外 2 × ATR14，并按价格步长取整",
         f"ATR14 {signal.atr14:.5f}，止损 {stop}", side * (fill - stop) >= 2 * signal.atr14),
    ]
    if use_adx:
        checks.append(("ADX14 至少 20", f"ADX14 {signal.adx:.5f} ≥ {ADX_MIN}", signal.adx >= ADX_MIN))
    if use_volume:
        checks.append(("相对成交额至少 1.2",
                       f"相对成交额 {signal.relative_quote_volume:.5f} ≥ {RELATIVE_QUOTE_MIN}",
                       signal.relative_quote_volume >= RELATIVE_QUOTE_MIN))

    return {
        "id": identifier, "direction": direction(side), "status": "open", "ambiguous": False,
        "key_time": signal_bar.time, "signal_time": signal_bar.end,
        "entry_time": bar.time, "entry_price": fill, "entry_reference": bar.open,
        "stop": stop, "target": None, "quantity": quantity, "entry_notional": notional,
        "margin_used": margin, "leverage": settings["leverage"], "initial_risk_amount": abs(fill - stop) * quantity,
        "signal_atr": signal.atr14, "adx": signal.adx, "relative_quote_volume": signal.relative_quote_volume,
        "four_hour_close_time": higher.time, "four_hour_close": higher.close,
        "four_hour_ema": higher.ema, "four_hour_previous_ema": higher.previous_ema,
        "fees": fee, "entry_fee": fee, "exit_fee": None, "other_costs": 0, "net_r": None,
        "entry_slippage_cost": abs(fill - bar.open) * quantity,
        "exit_time": None, "exit_price": None, "exit_bar_start": None, "exit_bar_end": None,
        "gross_pnl": None, "net_pnl": None, "balance_after": None, "exit_reason": "open",
        "checks": [{"label": rule, "value": value, "pass": passed} for rule, value, passed in checks],
    }, "entry"


def exit_reference(bar, side, stop, middle_exit, *, opened_this_bar):
    if not opened_this_bar and side * (bar.open - stop) <= 0:
        reason = "stop_gap" if bar.open != stop else "stop_at_open"
        return bar.open, reason, bar.time
    if middle_exit:
        return bar.open, "middle_exit", bar.time
    extreme = bar.low if side == 1 else bar.high
    if side * (extreme - stop) <= 0:
        return stop, "stop", None
    return None


def close_position(position, bar, side, execution, settings, cash):
    reference, reason, time = execution
    fill = adverse_fill(reference, -side, settings)
    if fill <= 0:
        raise ValueError(f"Nonpositive exit price for trade {position['id']}")
    quantity = position["quantity"]
    fee = fill * quantity * settings["fee_rate"]
    gross = side * (fill - position["entry_price"]) * quantity
    total_fees = position["entry_fee"] + fee
    net = gross - total_fees
    cash += gross - fee
    position.update(status="closed", exit_reason=reason, exit_time=time, exit_price=fill,
                    exit_reference=reference, exit_bar_start=bar.time, exit_bar_end=bar.end,
                    gross_pnl=gross, fees=total_fees, exit_fee=fee, net_pnl=net, balance_after=cash,
                    net_r=net / position["initial_risk_amount"], exit_slippage_cost=abs(fill - reference) * quantity)
    return cash


def simulate(candles, features, first, end, settings, variant):
    _, use_adx, use_volume = VARIANTS[variant]
    trades, equity, events = [], [], []
    cash = settings["initial_capital"]
    position = None
    queued_side = active_side = 0
    queued_exit = False
    for index in range(first, len(candles)):
        bar, feature = candles[index], features[index]
        opened_now = False
        if queued_side:
            position, outcome = start_position(bar, candles[index - 1], features[index - 1], queued_side,
                                               settings, cash, len(trades) + 1, use_adx, use_volume)
            events.append({"time": bar.time, "event": outcome, "direction": direction(queued_side)})
            active_side = queued_side
            queued_side = 0
            if position is not None:
                opened_now = True
                cash -= position["entry_fee"]

        if position is not None:
            execution = exit_reference(bar, active_side, position["stop"], queued_exit, opened_this_bar=opened_now)
            if execution is not None:
                cash = close_position(position, bar, active_side, execution, settings, cash)
                trades.append(position)
                position = None
            queued_exit = position is not None and active_side * (bar.close - feature.middle) < 0

        side = breakout(bar, candles[index - 1], feature, features[index - 1])
        if side:
            adx_pass = feature.adx is not None and feature.adx >= ADX_MIN
            volume_pass = feature.relative_quote_volume is not None and feature.relative_quote_volume >= RELATIVE_QUOTE_MIN
            if position is not None:
                outcome = "held_position"
            elif bar.end >= end:
                outcome = "end_cutoff"
            elif (use_adx and not adx_pass) or (use_volume and not volume_pass):
                outcome = "entry_filtered"
            else:
                queued_side = side
                outcome = "entry_scheduled"
            events.append({"time": bar.end, "event": outcome, "direction": direction(side),
                           "signal_bar_time": bar.time, "adx": feature.adx,
                           "relative_quote_volume": feature.relative_quote_volume})

        floating = active_side * (bar.close - position["entry_price"]) * position["quantity"] if position else 0
        equity.append({"time": bar.end, "cash": cash, "equity": cash + floating})
    if position is not None:
        trades.append(position)
    return trades, equity, events


def make_indicators(candles, features, first, variant):
    _, use_adx, use_volume = VARIANTS[variant]
    specs = (
        ("kc_mid", "肯特纳中轨 EMA20", "price", "#f0ab5b", lambda feature: feature.middle, []),
        ("kc_up", "肯特纳上轨", "price", "#5a9fee", lambda feature: feature.upper, []),
        ("kc_down", "肯特纳下轨", "price", "#5a9fee", lambda feature: feature.lower, []),
        ("ema_4h", "4 小时已收盘 EMA50", "price", "#b689f6",
         lambda feature: feature.higher.ema if feature.higher else None, []),
        ("atr14", "ATR14", "oscillator", "#ffaa75", lambda feature: feature.atr14, []),
        ("adx14", "ADX14", "oscillator", "#c2a2ff", lambda feature: feature.adx, [ADX_MIN] if use_adx else []),
        ("relative_quote", "相对成交额", "oscillator", "#4fcba0",
         lambda feature: feature.relative_quote_volume, [RELATIVE_QUOTE_MIN] if use_volume else []),
    )
    return [
        {"id": name, "name": label, "pane": pane, "color": color, "levels": levels,
         "values": [{"time": candles[index].time, "value": value}
                    for index in range(first, len(candles)) if (value := extract(features[index])) is not None]}
        for name, label, pane, color, extract, levels in specs
    ]


def summarize_trend(trades, equity, events, account):
    summary = summarize(trades, equity, account, events)
    closed = [trade for trade in trades if trade["status"] == "closed"]
    wins, losses = 0, 0
    for sign, sequence in groupby(closed, lambda trade: (trade["net_pnl"] > 0) - (trade["net_pnl"] < 0)):
        length = sum(1 for _ in sequence)
        if sign > 0:
            wins = max(wins, length)
        if sign < 0:
            losses = max(losses, length)
    summary.update(
        average_net_r=sum(trade["net_r"] for trade in closed) / len(closed) if closed else None,
        longest_winning_streak=wins, longest_losing_streak=losses,
        gross_losses_over_entry_margin=sum(-trade["gross_pnl"] > trade["margin_used"] for trade in closed),
        slippage_cost=sum(trade["entry_slippage_cost"] + trade.get("exit_slippage_cost", 0) for trade in trades),
        exit_reasons=dict(Counter(trade["exit_reason"] for trade in trades)),
        signal_counts=dict(Counter(event["event"] for event in events)),
    )
    return summary


def make_result(candles, features, request, start, end, settings, variant, provenance):
    first = (start - candles[0].time) // HOUR
    chart_first = max(0, first - int(request.get("warmup_bars", 744)))
    trades, equity, events = simulate(candles, features, first, end, settings, variant)
    summary = summarize_trend(trades, equity, events, request["account"])
    label, use_adx, use_volume = VARIANTS[variant]
    symbol = request["symbol"]
    rules = [
        "使用最近一根已经收盘的 UTC 4 小时 K 线。多单要求收盘高于 EMA50 且 EMA50 上升，空单反向。",
        "1 小时价格收盘穿越肯特纳上轨或下轨后，在下一根开盘按模拟价格入场。",
        "初始止损设在实际入场价外 2 ATR14，按价格步长向远离入场方向取整。ATR14 取信号收盘值。",
        "多单收盘低于肯特纳中轨或空单收盘高于中轨时，在下一根开盘退出。",
    ]
    if use_adx:
        rules.append("信号 K 的 ADX14 至少为 20。")
    if use_volume:
        rules.append("信号 K 的 USDT 成交额至少为前 20 根收盘 K 成交额中位数的 1.2 倍。")
    meta = {
        "strategy_name": f"肯特纳突破顺势 · {variant} 组 · {label}", "strategy_version": "1.0.0",
        "strategy_description": "".join(rules), "variant": variant,
        "symbol": symbol, "market": request["market"], "interval": "1h",
        "timezone": request.get("timezone", "Asia/Shanghai"), "currency": "USDT", "price_currency": "USDT",
        "quantity_unit": request.get("quantity_unit", symbol.removesuffix("USDT")),
        "start_time": start, "end_time": end, "initial_capital": settings["initial_capital"],
        "price_step": settings["tick_size"], "quantity_step": settings["qty_step"], "warmup_bars": first,
        "sizing": {"mode": "fixed_margin", "value": settings["fixed_margin"], "leverage": settings["leverage"],
                   "description": f"目标名义金额 {settings['notional']:g} USDT，数量按步长向下取整，每笔固定金额。"},
        "costs": {"fee_percent_per_side": settings["fee_rate"] * 100,
                  "adverse_slippage_bps_per_side": settings["slippage"] * 10000,
                  "funding": "未计"},
        "parameters": {"trend_timeframe": "4h", "trend_ema_length": 50, "channel_ema_length": 20,
                       "channel_atr_length": 20, "channel_atr_multiplier": 2, "stop_atr_length": 14,
                       "stop_atr_multiplier": 2, "adx_length": 14, "adx_min": ADX_MIN if use_adx else None,
                       "relative_quote_volume_window": 20, "relative_quote_volume_min": RELATIVE_QUOTE_MIN if use_volume else None},
        "source_description": f"币安 {symbol} USDT 本位永续官方 1 小时 K 线，成交额采用官方 USDT 成交额字段。",
        "limitations": [
            "盘中触价止损仅记录所在 K 线区间。开盘碰到或跳过止损时按开盘价执行止损，优先于预定的中轨退出。",
            "所有成交价计入不利方向滑点及价格步长取整。滑点已体现在成交价与盈亏中。",
            "期末保留未平仓并按最后收盘价估值。最大回撤按每小时收盘权益计算。",
            "成交模型未计资金费、标记价、强平、盘口深度和部分成交。",
        ],
        "accounting_mode": "closed_pnl", "balance_basis": "cash", "equity_time_basis": "bar_close",
        "final_equity": summary["final_equity"], **provenance,
    }
    return {"schema_version": 1, "meta": meta, "candles": [bar.chart_record() for bar in candles[chart_first:]],
            "indicators": make_indicators(candles, features, chart_first, variant),
            "trades": trades, "equity": equity, "signal_events": events, "engine_summary": summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--csv", type=Path, required=True)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--output-dir", type=Path)
    destination.add_argument("--output", type=Path, help="Standard result path for a single variant")
    parser.add_argument("--start", help="Override account start with an ISO-8601 hour")
    parser.add_argument("--end", help="Override account end with an ISO-8601 hour")
    parser.add_argument("--slippage-bps", type=Decimal, default=Decimal("2"))
    parser.add_argument("--variants", nargs="+", choices=tuple(VARIANTS), default=list(VARIANTS))
    args = parser.parse_args()
    if len(set(args.variants)) != len(args.variants) or (args.output and len(args.variants) != 1):
        parser.error("Choose distinct variants, or one variant with --output")

    request = json.loads(args.request.read_bytes())
    history = utc_seconds(request["warmup_start"], HOUR)
    start = utc_seconds(args.start or request["start"], HOUR)
    end = utc_seconds(args.end or request["end"], HOUR)
    account = request["account"]
    settings = {key: decimal(request["filters"][key]) for key in ("tick_size", "qty_step", "min_qty", "min_notional", "max_qty")}
    settings.update({key: decimal(account[key]) for key in ("initial_capital", "fixed_margin", "leverage")})
    settings.update(fee_rate=decimal(account["fee_percent"]) / 100, slippage=args.slippage_bps / 10000)
    if (request["interval"] != "1h" or start - history < 51 * HIGHER_INTERVAL or start >= end
            or not all(value.is_finite() for value in settings.values()) or settings["leverage"] < 1
            or not 0 <= settings["fee_rate"] < 1 or not 0 <= settings["slippage"] < 1
            or min(settings[key] for key in settings.keys() - {"fee_rate", "slippage"}) <= 0
            or settings["max_qty"] < settings["min_qty"]):
        raise ValueError("Invalid hourly coverage, warmup, account or exchange filters")
    settings["notional"] = settings["fixed_margin"] * settings["leverage"]

    data_hash = hashlib.sha256(args.csv.read_bytes()).hexdigest()
    source_path = args.csv.with_suffix(args.csv.suffix + ".metadata.json")
    source = json.loads(source_path.read_bytes()) if source_path.exists() else None
    if source and source.get("output_sha256") and source["output_sha256"] != data_hash:
        raise ValueError("Input CSV does not match its recorded SHA-256")
    provenance = {"data_sha256": data_hash, "data_file": str(args.csv.resolve()), "data_source_metadata": source}
    candles, quote_volumes = load_candles(args.csv, history, end, settings["tick_size"])
    features = calculate_features(candles, quote_volumes)

    summaries = {}
    for variant in args.variants:
        result = make_result(candles, features, request, start, end, settings, variant, provenance)
        path = args.output or args.output_dir / variant / "result.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json_record(result), encoding="utf-8")
        summaries[variant] = result["engine_summary"]
        del result
        summary = summaries[variant]
        print(variant, f"平仓 {summary['closed_trades']} 笔，净收益 {summary['net_mark_to_market']:+.2f} USDT", flush=True)
    if args.output_dir:
        (args.output_dir / "summary.json").write_text(json_record(summaries, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
