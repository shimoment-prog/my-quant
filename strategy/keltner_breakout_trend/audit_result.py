#!/usr/bin/env python3
"""Verify trend backtests by independently replaying the verified hourly candles."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from itertools import groupby
from pathlib import Path
from statistics import median


HOUR = 3600
FOUR_HOURS = 4 * HOUR
D = Decimal
ZERO = D(0)
INDICATOR_TOLERANCE = D("0.00000001")
ACCOUNT_TOLERANCE = D("0.0000001")
FILTERS = {
    "A": (None, None), "B": (D(20), None),
    "C": (None, D("1.2")), "D": (D(20), D("1.2")),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_value(actual, expected, label, tolerance=ACCOUNT_TOLERANCE):
    if isinstance(expected, Decimal):
        require(actual is not None and abs(D(actual) - expected) <= tolerance,
                f"{label}: got {actual}, expected {expected}")
    else:
        require(actual == expected, f"{label}: got {actual}, expected {expected}")


def utc_seconds(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def load_hours(data_file, start, end, tick):
    hours = []
    keys = ("open", "high", "low", "close", "volume", "quote_volume")
    with data_file.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            opened_ms = int(row["open_time_ms"])
            expected_ms = (start + HOUR * len(hours)) * 1000
            require(opened_ms == expected_ms and int(row["close_time_ms"]) == opened_ms + HOUR * 1000 - 1,
                    f"Unexpected candle boundary: {opened_ms}")
            prices = {key: D(row[key]) for key in keys}
            open_price, high, low, close = (prices[key] for key in keys[:4])
            require(all(value.is_finite() for value in prices.values())
                    and 0 < low <= min(open_price, close) <= max(open_price, close) <= high
                    and prices["volume"] >= 0 and prices["quote_volume"] >= 0
                    and all(prices[key] % tick == 0 for key in keys[:4]),
                    f"Invalid OHLCV at {opened_ms}")
            hours.append({"time": opened_ms // 1000, **prices})
    require(start + HOUR * len(hours) == end, "Candle coverage does not match the request")
    return hours


def smooth(values, length, *, exponential=False):
    """Evaluate one time series with an explicit EMA or Wilder seed."""
    divisor = length + 1 if exponential else length
    weight = 2 if exponential else 1
    seed = 1 if exponential else length
    base = [None] * (seed - 1)
    if len(values) < seed:
        return [None] * len(values)
    value = sum(values[:seed]) / seed
    base.append(value)
    for sample in values[seed:]:
        value += (sample - value) * weight / divisor
        base.append(value)
    return base


def calculate_indicators(hours):
    closes = [hour["close"] for hour in hours]
    middles = smooth(closes, 20, exponential=True)
    true_ranges, positive_movement, negative_movement = [], [], []
    for bar, previous in zip(hours, [hours[0], *hours[:-1]]):
        true_ranges.append(max(bar["high"], previous["close"]) - min(bar["low"], previous["close"]))
        rise = bar["high"] - previous["high"]
        fall = previous["low"] - bar["low"]
        positive_movement.append(rise if rise > max(fall, ZERO) else ZERO)
        negative_movement.append(fall if fall > max(rise, ZERO) else ZERO)
    atr20 = smooth(true_ranges, 20)
    atr14 = smooth(true_ranges, 14)
    upward = smooth(positive_movement, 14)
    downward = smooth(negative_movement, 14)
    directional_strength = [
        100 * abs(up - down) / (up + down) if up + down else ZERO
        for up, down in zip(upward[13:], downward[13:])
    ]
    adx = [None] * 13 + smooth(directional_strength, 14)
    higher_closes = {
        bar["time"] + HOUR: bar["close"]
        for index, bar in enumerate(hours)
        if index >= 3 and (bar["time"] + HOUR) % FOUR_HOURS == 0
    }
    higher_emas = dict(zip(higher_closes, smooth(list(higher_closes.values()), 50, exponential=True)))
    volumes = [hour["quote_volume"] for hour in hours]
    points = []
    for index, bar in enumerate(hours):
        time = bar["time"] + HOUR
        confirmed = (time // FOUR_HOURS) * FOUR_HOURS
        prior_ema = higher_emas.get(confirmed - FOUR_HOURS)
        median_volume = median(volumes[index - 20:index]) if index >= 20 else None
        points.append({
            "kc_mid": middles[index],
            "kc_up": middles[index] + 2 * atr20[index] if atr20[index] is not None else None,
            "kc_down": middles[index] - 2 * atr20[index] if atr20[index] is not None else None,
            "atr14": atr14[index],
            "adx14": adx[index],
            "relative_quote": volumes[index] / median_volume if median_volume else None,
            "four_hour_close": higher_closes.get(confirmed) if prior_ema is not None else None,
            "ema_4h": higher_emas[confirmed] if prior_ema is not None else None,
            "previous_ema_4h": prior_ema,
            "confirmed_4h_time": confirmed if prior_ema is not None else None,
        })
    return points


def qualifying_cross(hours, points, index, minimum_adx, minimum_volume):
    current, previous = points[index], points[index - 1]
    close, previous_close = hours[index]["close"], hours[index - 1]["close"]
    trend_ema, prior_ema, higher_close = (current[key] for key in ("ema_4h", "previous_ema_4h", "four_hour_close"))
    if trend_ema is None or previous["kc_up"] is None:
        return 0

    direction = 0
    if higher_close > trend_ema > prior_ema and previous_close <= previous["kc_up"] and close > current["kc_up"]:
        direction = 1
    elif higher_close < trend_ema < prior_ema and previous_close >= previous["kc_down"] and close < current["kc_down"]:
        direction = -1
    if minimum_adx is not None and (current["adx14"] is None or current["adx14"] < minimum_adx):
        return 0
    if minimum_volume is not None and (current["relative_quote"] is None or current["relative_quote"] < minimum_volume):
        return 0
    return direction


def round_to_tick(price, tick, direction):
    rounding = ROUND_CEILING if direction > 0 else ROUND_FLOOR
    return (price / tick).to_integral_value(rounding=rounding) * tick


def opening_trade(signal_hour, signal, bar, direction, account, limits, cash, trade_number):
    tick, quantity_step = limits["tick_size"], limits["qty_step"]
    opening = bar["open"]
    fill = round_to_tick(opening + direction * opening * account["slip_fraction"], tick, direction)
    stop = round_to_tick(fill - 2 * direction * signal["atr14"], tick, -direction)
    if fill <= 0 or stop <= 0 or direction * (fill - stop) < tick:
        return None
    quantity = (account["fixed_margin"] * account["leverage"] / (fill * quantity_step)).to_integral_value(
        rounding=ROUND_FLOOR
    ) * quantity_step
    notional = fill * quantity
    margin = notional / account["leverage"]
    opening_fee = notional * account["fee_fraction"]
    if (quantity < limits["min_qty"] or quantity > limits["max_qty"]
            or notional < limits["min_notional"] or margin + opening_fee > cash):
        return None

    return {
        "id": trade_number, "key_time": signal_hour["time"], "signal_time": bar["time"],
        "direction": "long" if direction > 0 else "short", "status": "open",
        "entry_time": bar["time"], "entry_reference": opening, "entry_price": fill,
        "stop": stop, "target": None, "quantity": quantity, "entry_fee": opening_fee,
        "fees": opening_fee, "entry_notional": notional, "margin_used": margin,
        "leverage": account["leverage"], "initial_risk_amount": abs(fill - stop) * quantity,
        "signal_atr": signal["atr14"], "adx": signal["adx14"],
        "relative_quote_volume": signal["relative_quote"], "four_hour_close": signal["four_hour_close"],
        "four_hour_close_time": signal["confirmed_4h_time"], "four_hour_ema": signal["ema_4h"],
        "four_hour_previous_ema": signal["previous_ema_4h"],
        "entry_slippage_cost": abs(fill - opening) * quantity,
        "other_costs": 0, "exit_reason": "open", "exit_time": None, "exit_price": None,
        "exit_bar_start": None, "exit_bar_end": None, "exit_fee": None, "gross_pnl": None,
        "net_pnl": None, "net_r": None, "balance_after": None,
    }


def evaluate_exit(position, hour, previous, previous_middle):
    direction = 1 if position["direction"] == "long" else -1
    stop, open_price = position["stop"], hour["open"]
    if position["entry_time"] < hour["time"]:
        if (open_price - stop) * direction <= 0:
            return ("stop_at_open" if open_price == stop else "stop_gap"), open_price, hour["time"]
        if (previous["close"] - previous_middle) * direction < 0:
            return "middle_exit", open_price, hour["time"]
    bound = hour["low"] if direction > 0 else hour["high"]
    if (bound - stop) * direction <= 0:
        return "stop", stop, None
    return None


def replay(hours, points, start, end, config, variant):
    account = {name: D(str(value)) for name, value in config["account"].items()}
    account["fee_fraction"] = account["fee_percent"] / 100
    account["slip_fraction"] = account["slippage_bps"] / 10_000
    filters = {name: D(str(value)) for name, value in config["filters"].items()}
    initial = account["initial_capital"]
    cash = initial
    trades, equity = [], []
    position = None
    can_signal = False
    for index in range((start - hours[0]["time"]) // HOUR, (end - hours[0]["time"]) // HOUR):
        hour, previous = hours[index], hours[index - 1]
        direction = qualifying_cross(hours, points, index - 1, *FILTERS[variant]) if can_signal else 0
        if direction:
            position = opening_trade(previous, points[index - 1], hour, direction, account, filters, cash, len(trades) + 1)
            if position:
                cash -= position["entry_fee"]

        if position:
            execution = evaluate_exit(position, hour, previous, points[index - 1]["kc_mid"])
            if execution:
                reason, reference, time = execution
                side = 1 if position["direction"] == "long" else -1
                fill = round_to_tick(reference - side * reference * account["slip_fraction"], filters["tick_size"], -side)
                quantity = position["quantity"]
                fee = fill * quantity * account["fee_fraction"]
                gross = side * quantity * (fill - position["entry_price"])
                fees = position["entry_fee"] + fee
                net = gross - fees
                cash += gross - fee
                trades.append({
                    **position, "status": "closed", "exit_time": time, "exit_price": fill,
                    "exit_bar_start": hour["time"], "exit_bar_end": hour["time"] + HOUR,
                    "exit_reference": reference, "exit_reason": reason, "exit_fee": fee, "fees": fees,
                    "gross_pnl": gross, "net_pnl": net, "balance_after": cash,
                    "net_r": net / position["initial_risk_amount"],
                    "exit_slippage_cost": abs(fill - reference) * quantity,
                })
                position = None
        can_signal = position is None
        floating = ZERO
        if position:
            side = 1 if position["direction"] == "long" else -1
            floating = side * position["quantity"] * (hour["close"] - position["entry_price"])
        equity.append((hour["time"] + HOUR, cash, cash + floating))
    if position:
        trades.append(position)
    return trades, equity


def verify_summary(summary, trades, equity, initial):
    closed = [trade for trade in trades if trade["status"] == "closed"]
    outcomes = Counter((trade["net_pnl"] > 0) - (trade["net_pnl"] < 0) for trade in closed)
    streak = Counter()
    sequence = ((trade["net_pnl"] > 0) - (trade["net_pnl"] < 0) for trade in closed)
    for outcome, group in groupby(sequence):
        streak[outcome] = max(streak[outcome], sum(1 for _ in group))
    peak, drawdown = initial, ZERO
    for _, _, value in equity:
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak * 100)
    _, final_cash, final_equity = equity[-1]
    expected = {
        "closed_trades": len(closed), "open_trades": len(trades) - len(closed),
        "winning_trades": outcomes[1], "losing_trades": outcomes[-1], "flat_trades": outcomes[0],
        "win_rate_percent": D(100) * outcomes[1] / len(closed) if closed else None,
        "closed_net_pnl": sum(trade["net_pnl"] for trade in closed),
        "fees_paid": sum(trade["fees"] for trade in trades),
        "final_cash": final_cash, "final_equity": final_equity,
        "net_mark_to_market": final_equity - initial, "unrealized_pnl": final_equity - final_cash,
        "max_drawdown_percent_at_bar_close": drawdown,
        "average_net_r": sum(trade["net_r"] for trade in closed) / len(closed) if closed else None,
        "longest_winning_streak": streak[1], "longest_losing_streak": streak[-1],
        "exit_reasons": dict(Counter(trade["exit_reason"] for trade in trades)),
        "gross_losses_over_entry_margin": sum(-trade["gross_pnl"] > trade["margin_used"] for trade in closed),
    }
    for key, value in expected.items():
        verify_value(summary[key], value, f"summary {key}")


def verify_case(result_file, hours, points, config, variant, start, end, data_hash):
    content = result_file.read_bytes()
    actual = json.loads(content, parse_float=D)
    meta = actual["meta"]
    require(meta["variant"] == variant and meta["start_time"] == start and meta["end_time"] == end,
            f"Wrong variant or time range in {result_file}")
    require(meta["data_sha256"] == data_hash and meta["symbol"] == config["symbol"],
            f"Wrong data source in {result_file}")
    require(meta["costs"]["adverse_slippage_bps_per_side"] == D(str(config["account"]["slippage_bps"])),
            f"Wrong slippage in {result_file}")
    require((meta["parameters"]["adx_min"], meta["parameters"]["relative_quote_volume_min"]) == FILTERS[variant],
            f"Wrong filters in {result_file}")

    trades, equity = replay(hours, points, start, end, config, variant)
    require(len(actual["trades"]) == len(trades), f"{variant} trade count mismatch")
    for output, trade in zip(actual["trades"], trades):
        for key, value in trade.items():
            verify_value(output[key], value, f"{variant} trade {trade['id']} {key}")
        require(output["checks"] and all(check["pass"] is True for check in output["checks"]),
                f"{variant} trade {trade['id']} reports a failed check")
    require(len(actual["equity"]) == len(equity), f"{variant} equity points mismatch")
    for output, (time, cash, value) in zip(actual["equity"], equity):
        verify_value(output["time"], time, f"{variant} equity time")
        verify_value(output["cash"], cash, f"{variant} cash at {time}")
        verify_value(output["equity"], value, f"{variant} equity at {time}")

    first_chart_time = max(hours[0]["time"], start - config["warmup_bars"] * HOUR)
    chart_first = (first_chart_time - hours[0]["time"]) // HOUR
    chart_end = (end - hours[0]["time"]) // HOUR
    chart_hours = hours[chart_first:chart_end]
    require(len(actual["candles"]) == len(chart_hours), f"{variant} chart candle count mismatch")
    for row, bar in zip(actual["candles"], chart_hours):
        for key in ("time", "open", "high", "low", "close", "volume"):
            verify_value(row[key], bar[key], f"{variant} chart {key} at {bar['time']}")
    features = points[chart_first:chart_end]
    indicator_count = 0
    indicator_ids = {"kc_mid", "kc_up", "kc_down", "ema_4h", "atr14", "adx14", "relative_quote"}
    require({series["id"] for series in actual["indicators"]} == indicator_ids
            and len(actual["indicators"]) == len(indicator_ids), f"{variant} chart indicator set mismatch")
    for series in actual["indicators"]:
        identifier = series["id"]
        expected = [(bar["time"], feature[identifier]) for bar, feature in zip(chart_hours, features)
                    if feature[identifier] is not None]
        require(len(series["values"]) == len(expected), f"{variant} indicator {identifier} point count mismatch")
        for row, (time, value) in zip(series["values"], expected):
            verify_value(row["time"], time, f"{variant} indicator {identifier} time")
            verify_value(row["value"], value, f"{variant} {identifier} at {time}", INDICATOR_TOLERANCE)
        indicator_count += len(expected)
    verify_summary(actual["engine_summary"], trades, equity, D(str(config["account"]["initial_capital"])))
    return {
        "status": "pass", "result_sha256": hashlib.sha256(content).hexdigest(),
        "closed_trades_checked": sum(trade["status"] == "closed" for trade in trades),
        "open_trades_checked": sum(trade["status"] == "open" for trade in trades),
        "equity_points_checked": len(equity), "chart_candles_checked": len(chart_hours),
        "indicator_points_checked": indicator_count,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path)
    args = parser.parse_args()
    run = args.run.resolve()
    request_file = run / "request.json"
    config = json.loads(request_file.read_bytes())
    history, start, end = (utc_seconds(config[key]) for key in ("warmup_start", "start", "end"))
    data_file = run / "data/candles-1h.csv"
    data_hash = hashlib.sha256(data_file.read_bytes()).hexdigest()
    data_meta = json.loads(data_file.with_suffix(data_file.suffix + ".metadata.json").read_bytes())
    require(data_meta["output_sha256"] == data_hash, "Input does not match the source hash")
    hours = load_hours(data_file, history, end, D(str(config["filters"]["tick_size"])))
    points = calculate_indicators(hours)
    scopes = [("five_years", start, run / "cases", "results/result.json")]
    if (run / "validation").exists():
        scopes.append(("last_two_years", utc_seconds(config["validation_start"]), run / "validation", "result.json"))
    verified = {}
    for label, first, folder, relative in scopes:
        verified[label] = {}
        for variant in FILTERS:
            checked = verify_case(folder / variant / relative, hours, points, config, variant, first, end, data_hash)
            verified[label][variant] = checked
            print(label, variant, f"{checked['closed_trades_checked']} closed, {checked['open_trades_checked']} open", flush=True)
    receipt = {
        "status": "pass", "data_sha256": data_hash,
        "request_sha256": hashlib.sha256(request_file.read_bytes()).hexdigest(), "verified": verified,
    }
    (run / "audit.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
