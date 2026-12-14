#!/usr/bin/env python3
"""双肯特纳通道逆势策略的 USDT 永续历史回测。"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
from statistics import mean, stdev

from directional_movement import wilder_indicators

INTERVAL_SECONDS = {"1h": 3600}
CANDLE_FIELDS = ("open", "high", "low", "close", "volume")
COLORS = {"orange": "#f2a444", "blue": "#539cf6"}


def utc_seconds(value, step):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() is None or result.timestamp() % step:
        raise ValueError("The backtest requires timezone-aware candle boundaries")
    return int(result.timestamp())


def decimal(value):
    return Decimal(str(value))


@dataclass(frozen=True)
class Candle:
    time: int
    end: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def chart_record(self):
        return {"time": self.time, "end_time": self.end,
                **{key: getattr(self, key) for key in CANDLE_FIELDS}}


@dataclass(frozen=True)
class Channel:
    middle: float
    atr: float
    inner_upper: float
    inner_lower: float
    outer_upper: float
    outer_lower: float


@dataclass
class Setup:
    side: int
    base: Candle
    base_boundary: float
    extreme: Candle

    def extend(self, bar):
        if self.side == 1 and bar.low < self.extreme.low:
            self.extreme = bar
        if self.side == -1 and bar.high > self.extreme.high:
            self.extreme = bar

    @property
    def stop(self):
        return self.extreme.low if self.side == 1 else self.extreme.high


def load_candles(path, start, end, step, tick, *, order_start=None):
    candles = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            opened_ms = int(row["open_time_ms"])
            if opened_ms % (step * 1000) or int(row["close_time_ms"]) + 1 != opened_ms + step * 1000:
                raise ValueError(f"Misaligned candle at {opened_ms}")
            opened = opened_ms // 1000
            if not start <= opened < end:
                continue
            bar = Candle(opened, opened + step, **{key: decimal(row[key]) for key in CANDLE_FIELDS})
            if not all(getattr(bar, key).is_finite() for key in CANDLE_FIELDS):
                raise ValueError(f"Nonfinite OHLCV at {opened}")
            if not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high or bar.volume < 0:
                raise ValueError(f"Invalid OHLCV at {opened}")
            if (order_start is None or opened >= order_start) and any(
                getattr(bar, key) % tick for key in CANDLE_FIELDS[:-1]
            ):
                raise ValueError(f"OHLC is off the configured price tick at {opened}")
            expected = candles[-1].end if candles else start
            if opened != expected:
                raise ValueError(f"Expected candle {expected}, received {opened}")
            candles.append(bar)
    if not candles or candles[-1].end != end:
        raise ValueError("Historical data does not cover the requested end")
    return candles


def channels(candles, ema_length, atr_length, inner, outer):
    middle = float(candles[0].close)
    alpha = 2 / (ema_length + 1)
    seed = []
    atr = None
    previous_close = candles[0].close
    result = []
    for i, bar in enumerate(candles):
        if i:
            middle = alpha * float(bar.close) + (1 - alpha) * middle
        tr = float(max(bar.high - bar.low,
                       abs(bar.high - previous_close), abs(bar.low - previous_close)))
        previous_close = bar.close
        if atr is None:
            seed.append(tr)
            if len(seed) == atr_length:
                atr = math.fsum(seed) / atr_length
        else:
            atr = (atr * (atr_length - 1) + tr) / atr_length
        if atr is None:
            result.append(None)
        else:
            result.append(Channel(middle, atr, middle + inner * atr, middle - inner * atr,
                                  middle + outer * atr, middle - outer * atr))
    return result


def direction(side):
    return "long" if side == 1 else "short"


def directional_series(candles, parameters, warmup):
    length = parameters.get("dmi_length")
    if length is None:
        if "max_adverse_di_points" in parameters or "adx_strict_max" in parameters:
            raise ValueError("A DI or ADX threshold requires dmi_length")
        return None
    if type(length) is not int or length < 1:
        raise ValueError("dmi_length must be a positive integer")
    limit = decimal(parameters.get("max_adverse_di_points", 15))
    adx_max = parameters.get("adx_strict_max")
    threshold = decimal(adx_max) if adx_max is not None else None
    if not limit.is_finite() or not 0 <= limit <= 100:
        raise ValueError("max_adverse_di_points must be between 0 and 100")
    if threshold is not None and (not threshold.is_finite() or not 0 < threshold <= 100):
        raise ValueError("adx_strict_max must be in (0, 100]")
    minimum_warmup = 2 * length - 1 if threshold is not None else length
    if warmup < minimum_warmup:
        raise ValueError("Insufficient DMI warmup bars")
    prices = [{key: getattr(bar, key) for key in ("high", "low", "close")} for bar in candles]
    return wilder_indicators(prices, length, include_directional=True)


def directional_check(values, side, parameters):
    _, adx, raw_gap, plus, minus = values
    gap = side * raw_gap
    limit = decimal(parameters.get("max_adverse_di_points", 15))
    adx_max = parameters.get("adx_strict_max")
    metrics = {"dmi_plus": plus, "dmi_minus": minus, "di_gap": gap, "adx": adx}
    label = f"DMI{parameters['dmi_length']} 反向领先最多 {limit:g} 点"
    value = f"+DI {plus:.4f}，−DI {minus:.4f}，按交易方向的 DI 差 {gap:+.4f}，要求 ≥ {(-limit):g}"
    passed = gap >= -limit
    if adx_max is not None:
        adx_max = decimal(adx_max)
        label += f"，ADX < {adx_max:g}"
        value += f"，ADX {adx:.4f}，要求 < {adx_max:g}"
        passed = passed and adx < adx_max
    return metrics, {"label": label, "value": value, "pass": passed}


def enter(bar, level, setup, cash, request, sequence):
    side = setup.side
    entry, stop = bar.close, setup.stop
    risk = side * (entry - stop)
    target = entry + side * risk
    account = request["account"]
    filters = request["filters"]
    tick, step = decimal(filters["tick_size"]), decimal(filters["qty_step"])
    margin_budget, leverage = decimal(account["fixed_margin"]), decimal(account["leverage"])
    rate = decimal(account["fee_percent"]) / 100
    if risk < tick or target <= 0:
        return None, "invalid_risk"
    lots = (margin_budget * leverage / (entry * step)).to_integral_value(rounding=ROUND_FLOOR)
    quantity = lots * step
    notional = quantity * entry
    if (not decimal(filters["min_qty"]) <= quantity <= decimal(filters["max_qty"])
            or notional < decimal(filters["min_notional"])):
        return None, "filters"
    margin = notional / leverage
    fee = notional * rate
    if cash < margin + fee:
        return None, "funds"
    outer_name = "蓝色下轨" if side == 1 else "蓝色上轨"
    inner_name = "橙色下轨" if side == 1 else "橙色上轨"
    inner_boundary = level.inner_lower if side == 1 else level.inner_upper
    bound_comparison = "<" if side == 1 else ">"
    return_comparison = ">" if side == 1 else "<"
    color_text = "收涨" if side == 1 else "收跌"
    extreme = "最低价" if side == 1 else "最高价"
    checks = [
        ("基础K收盘越过" + outer_name,
         f"{setup.base.close} {bound_comparison} {setup.base_boundary:.8f}",
         side * (float(setup.base.close) - setup.base_boundary) < 0),
        ("关键K在基础K之后",
         f"相隔 {(bar.time - setup.base.time) // (bar.end - bar.time)} 根K线",
         bar.time > setup.base.time),
        ("关键K" + color_text,
         f"开盘 {bar.open}，收盘 {bar.close}",
         side * (bar.close - bar.open) > 0),
        ("关键K收盘回到" + inner_name + "以内",
         f"{bar.close} {return_comparison} {inner_boundary:.8f}",
         side * (float(bar.close) - inner_boundary) > 0),
        ("按关键K收盘价入场", f"收盘价 = 进场价 = {entry}", entry == bar.close),
        (f"基础K至关键K的{extreme}作为止损",
         f"区间极值 {setup.stop}，止损 {stop}",
         stop == setup.stop and setup.base.time <= setup.extreme.time <= bar.time),
        ("固定止盈按价格距离1:1",
         f"进场 {entry}，止损 {stop}，止盈 {target}，两侧价格距离均为 {risk}",
         side * (target - entry) == risk > 0),
    ]
    return {
        "id": sequence, "direction": direction(side), "status": "open",
        "base_time": setup.base.time, "base_close": setup.base.close,
        "base_boundary": setup.base_boundary, "key_time": bar.time, "signal_time": bar.end,
        "signal_atr": level.atr, "entry_time": bar.end, "entry_price": entry,
        "stop": stop, "stop_source_time": setup.extreme.time, "stop_source_price": setup.stop,
        "target": target, "planned_risk": risk, "quantity": quantity,
        "entry_notional": notional, "margin_used": margin, "leverage": leverage,
        "entry_fee": fee, "exit_fee": 0, "fees": fee, "other_costs": 0,
        "exit_time": None, "exit_bar_start": None, "exit_bar_end": None,
        "exit_price": None, "exit_reason": "open", "gross_pnl": None, "net_pnl": None,
        "balance_after": None, "ambiguous": False,
        "checks": [{"label": label, "value": value, "pass": bool(passed)}
                   for label, value, passed in checks],
    }, None


def close_on_bar(position, bar, cash, rate, intrabar):
    side = 1 if position["direction"] == "long" else -1
    stop, target = position["stop"], position["target"]
    exact_time = None
    ambiguous = False
    if side * (bar.open - stop) <= 0:
        price, reason, exact_time = bar.open, "stop_gap", bar.time
    elif side * (bar.open - target) >= 0:
        price, reason, exact_time = target, "target_gap", bar.time
    else:
        adverse, favorable = (bar.low, bar.high) if side == 1 else (bar.high, bar.low)
        stop_hit = side * (adverse - stop) <= 0
        target_hit = side * (favorable - target) >= 0
        ambiguous = stop_hit and target_hit
        if stop_hit and (not target_hit or intrabar == "stop-first"):
            price, reason = stop, "stop"
        elif target_hit:
            price, reason = target, "target"
        else:
            return False, cash
    quantity = position["quantity"]
    gross = quantity * side * (price - position["entry_price"])
    exit_fee = quantity * price * rate
    fees = position["entry_fee"] + exit_fee
    cash += gross - exit_fee
    position.update(status="closed", exit_price=price, exit_reason=reason,
                    exit_time=exact_time, exit_bar_start=bar.time, exit_bar_end=bar.end,
                    gross_pnl=gross, exit_fee=exit_fee, fees=fees, net_pnl=gross - fees,
                    balance_after=cash, ambiguous=ambiguous)
    return True, cash


def summarize(trades, equity, account, events):
    closed = [trade for trade in trades if trade["status"] == "closed"]
    initial = decimal(account["initial_capital"])

    def section(rows):
        wins = sum(trade["net_pnl"] > 0 for trade in rows)
        losses = sum(trade["net_pnl"] < 0 for trade in rows)
        return {
            "closed_trades": len(rows), "winning_trades": wins, "losing_trades": losses,
            "flat_trades": len(rows) - wins - losses,
            "win_rate_percent": 100 * wins / len(rows) if rows else None,
            "gross_pnl": sum(trade["gross_pnl"] for trade in rows),
            "fees_paid": sum(trade["fees"] for trade in rows),
            "net_pnl": sum(trade["net_pnl"] for trade in rows),
        }

    peak = initial
    max_drawdown = Decimal("0")
    end_of_day = {}
    for row in equity:
        value = row["equity"]
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, (peak - value) / peak)
        end_of_day[(row["time"] - 1) // 86400] = value
    daily, monthly = {}, {}
    for day, value in end_of_day.items():
        date = datetime.fromtimestamp(day * 86400, timezone.utc)
        daily[date.strftime("%Y-%m-%d")] = value
        monthly[date.strftime("%Y-%m")] = value

    def period_rows(values, label):
        previous = initial
        output = []
        for date, value in values.items():
            output.append({label: date, "pnl": value - previous, "equity": value,
                           "return_percent": (value / previous - 1) * 100 if previous > 0 else None})
            previous = value
        return output

    daily_values = period_rows(daily, "date")
    returns = [float(row["return_percent"]) for row in daily_values if row["return_percent"] is not None]
    volatility = stdev(returns) if len(returns) > 1 else 0
    profits = sum(trade["net_pnl"] for trade in closed if trade["net_pnl"] > 0)
    losses = -sum(trade["net_pnl"] for trade in closed if trade["net_pnl"] < 0)
    final = equity[-1]
    summary = section(closed)
    summary.update(
        open_trades=len(trades) - len(closed), closed_net_pnl=summary["net_pnl"],
        fees_paid=sum(trade["fees"] for trade in trades),
        final_cash=final["cash"], final_equity=final["equity"],
        net_mark_to_market=final["equity"] - initial,
        return_percent=(final["equity"] / initial - 1) * 100,
        unrealized_pnl=final["equity"] - final["cash"],
        max_drawdown_percent_at_bar_close=max_drawdown * 100,
        profit_factor_net=profits / losses if losses else None,
        daily_sharpe_rf0=mean(returns) / volatility * math.sqrt(365) if volatility else None,
        ambiguous_trades=sum(trade["ambiguous"] for trade in closed),
        long=section([trade for trade in closed if trade["direction"] == "long"]),
        short=section([trade for trade in closed if trade["direction"] == "short"]),
        exit_reasons={reason: sum(trade["exit_reason"] == reason for trade in trades)
                      for reason in ("stop", "target", "stop_gap", "target_gap", "open")},
        signal_counts={event: sum(row["event"] == event for row in events)
                       for event in ("arm", "replace", "entry", "invalid_risk", "filters", "funds",
                                     "end_cutoff")},
        daily=daily_values, monthly=period_rows(monthly, "month"),
    )
    summary["rejected_entries"] = sum(summary["signal_counts"][reason]
                                      for reason in ("invalid_risk", "filters", "funds"))
    return summary


def simulate(candles, request, start, end, step, *, channel_builder=channels):
    if INTERVAL_SECONDS.get(request["interval"]) != step:
        raise ValueError("Double Keltner reversal requires hourly candles (1h)")
    account, parameters, filters = (request["account"], request["parameters"], request["filters"])
    ema_length, atr_length = parameters["ema_length"], parameters["atr_length"]
    inner, outer = parameters["inner_multiplier"], parameters["outer_multiplier"]
    warmup = (start - candles[0].time) // step
    if warmup < max(ema_length, atr_length) or warmup != request["warmup_bars"]:
        raise ValueError("Insufficient or inconsistent warmup bars")
    levels = channel_builder(candles, ema_length, atr_length, inner, outer)
    directional = directional_series(candles, parameters, warmup)
    cash = decimal(account["initial_capital"])
    rate = decimal(account["fee_percent"]) / 100
    intrabar = request.get("intrabar", "stop-first")
    setup = position = None
    trades, equity, signal_events = [], [], []
    for index in range(warmup, len(candles)):
        bar, level = candles[index], levels[index]
        if position is not None:
            exited, cash = close_on_bar(position, bar, cash, rate, intrabar)
            if exited:
                trades.append(position)
                position = None
        else:
            close = float(bar.close)
            breach_side = 1 if close < level.outer_lower else -1 if close > level.outer_upper else 0
            if breach_side and (setup is None or setup.side != breach_side):
                event = "arm" if setup is None else "replace"
                boundary = level.outer_lower if breach_side == 1 else level.outer_upper
                signal_events.append({"event": event, "time": bar.time, "direction": direction(breach_side),
                                      "base_time": bar.time, "close": bar.close, "boundary": boundary})
                setup = Setup(breach_side, bar, boundary, bar)
            elif setup is not None:
                setup.extend(bar)
                side = setup.side
                boundary = level.inner_lower if side == 1 else level.inner_upper
                if side * (bar.close - bar.open) > 0 and side * (close - boundary) > 0:
                    metrics, check = {}, None
                    if bar.end < end:
                        if directional is not None:
                            metrics, check = directional_check(directional[index], side, parameters)
                        if check is not None and not check["pass"]:
                            reason = "entry_filtered"
                        else:
                            position, reason = enter(bar, level, setup, cash, request, len(trades) + 1)
                            if position is not None and check is not None:
                                position.update(metrics)
                                position["checks"].append(check)
                    else:
                        reason = "end_cutoff"
                    signal_events.append({"event": reason or "entry", "time": bar.time,
                                          "direction": direction(side), "base_time": setup.base.time,
                                          "close": bar.close, "boundary": boundary, **metrics})
                    setup = None
                    if position is not None:
                        cash -= position["entry_fee"]
        unrealized = 0
        if position is not None:
            side = 1 if position["direction"] == "long" else -1
            unrealized = side * (bar.close - position["entry_price"]) * position["quantity"]
        equity.append({"time": bar.end, "cash": cash, "equity": cash + unrealized})
    if position is not None:
        trades.append(position)
    return trades, equity, signal_events, levels, warmup, directional


def backtest(candles, request, start, end, step, *, channel_builder=channels):
    account, parameters, filters = (request["account"], request["parameters"], request["filters"])
    ema_length, atr_length = parameters["ema_length"], parameters["atr_length"]
    inner, outer = parameters["inner_multiplier"], parameters["outer_multiplier"]
    intrabar = request.get("intrabar", "stop-first")
    trades, equity, signal_events, levels, warmup, directional = simulate(
        candles, request, start, end, step, channel_builder=channel_builder,
    )
    result_summary = summarize(trades, equity, account, signal_events)
    indicator_specs = [
        ("inner_upper", f"橙色上轨 ×{inner:g}", "orange"),
        ("middle", f"橙色中轨 EMA{ema_length}", "orange"),
        ("inner_lower", f"橙色下轨 ×{inner:g}", "orange"),
        ("outer_upper", f"蓝色上轨 ×{outer:g}", "blue"),
        ("outer_lower", f"蓝色下轨 ×{outer:g}", "blue"),
    ]
    indicators = []
    for key, name, color in indicator_specs:
        indicator_id = "inner_middle" if key == "middle" else key
        indicators.append({
            "id": "kc_" + indicator_id, "name": name, "pane": "price", "color": COLORS[color],
            "values": [{"time": bar.time, "value": getattr(level, key)}
                       for bar, level in zip(candles, levels) if level is not None],
        })
    execution = dict(request["execution"])
    if directional is not None:
        length = parameters["dmi_length"]
        limit = decimal(parameters.get("max_adverse_di_points", 15))
        adx_max = parameters.get("adx_strict_max")
        rule = (f"关键 K 收盘时，多单要求 +DI − (−DI) ≥ {(-limit):g}，"
                f"空单要求 −DI − (+DI) ≥ {(-limit):g}，采用 Wilder DMI{length}。")
        if adx_max is not None:
            adx_max = decimal(adx_max)
            rule += f"同一根关键 K 的 ADX 必须严格低于 {adx_max:g}。"
        execution["entry_filter"] = rule + "过滤失败后清除本次信号，重新等待破蓝轨。"
        filtered = sum(event["event"] == "entry_filtered" for event in signal_events)
        result_summary["signal_counts"]["entry_filtered"] = filtered
        result_summary["filtered_candidates"] = filtered
        for key, name, color, index in (("dmi_plus", "+DI", "#4fcba0", 3),
                                        ("dmi_minus", "−DI", "#f28d8d", 4),
                                        ("adx", "ADX", "#c2a2ff", 1)):
            indicators.append({
                "id": key, "name": f"{name} ({length})", "pane": "oscillator", "color": color,
                "values": [{"time": bar.time, "value": point[index]}
                           for bar, point in zip(candles, directional) if point[index] is not None],
                **({"levels": [adx_max]} if key == "adx" and adx_max is not None else {}),
            })
    both_touch = "止损" if intrabar == "stop-first" else "止盈"
    notional = account["fixed_margin"] * account["leverage"]
    symbol = request["symbol"]
    quantity_unit = request.get("quantity_unit", symbol.removesuffix("USDT"))
    meta = {
        "strategy_name": request["strategy_name"], "strategy_version": request["strategy_version"],
        "strategy_description": (
            "先等收盘越过蓝轨，再等下一根或之后首根回到橙轨内侧、方向相符的关键K。"
            "以关键K收盘价模拟成交，止损取第一次蓝轨触发K至关键K（两端均含）最低或最高价，"
            "止盈按扣费前的1:1价格距离设置。反向越过蓝轨优先改为等反向关键K，持仓期间忽略信号。"
            + execution.get("entry_filter", "")
        ),
        "symbol": symbol, "market": request["market"], "currency": "USDT",
        "price_currency": "USDT", "quantity_unit": quantity_unit, "interval": request["interval"],
        "timezone": request["timezone"], "start_time": start, "end_time": end,
        "initial_capital": account["initial_capital"], "price_step": filters["tick_size"],
        "quantity_step": filters["qty_step"], "warmup_bars": warmup,
        "sizing": {"mode": "fixed_margin", "value": account["fixed_margin"],
                   "leverage": account["leverage"],
                   "description": (f"每笔固定保证金{account['fixed_margin']:g} USDT，"
                                   f"{account['leverage']:g}倍杠杆，目标名义金额{notional:g} USDT。"
                                   f"按{quantity_unit}数量步长向下取整，不复利。")},
        "costs": {"fee_percent_per_side": account["fee_percent"],
                  "slippage_ticks": 0, "funding": "未计"},
        "parameters": parameters, "execution": execution, "intrabar": intrabar,
        "source_description": f"币安 {symbol} USDT本位永续官方K线，数据来源和校验凭据随本次结果保存。",
        "limitations": [
            "按关键K收盘成交为历史回测假设。止损、止盈仅检查其后的K线。",
            f"开盘处于两保护价之间且同K触及两侧时，按{both_touch}优先。盘中触价只记录所在K线区间。",
            "跳空越过止损按开盘价退出，跳空越过止盈按目标价退出。",
            "回测计双边手续费及开盘跳空，额外滑点为零，未计资金费、强平、标记价、市场深度与部分成交。",
            "合约数量和价格步长取本次记录的快照。期末保留仓位并按最后收盘价估值，最大回撤按每根K线收盘权益计算。",
        ],
        "accounting_mode": "closed_pnl", "balance_basis": "cash",
        "final_equity": result_summary["final_equity"],
        "indicator_seeding": f"EMA{ema_length}用首根收盘作为起点。Wilder ATR{atr_length}用首{atr_length}个真实波幅均值初始化。",
    }
    return {"schema_version": 1, "meta": meta,
            "candles": [bar.chart_record() for bar in candles], "indicators": indicators,
            "trades": trades, "equity": equity, "engine_summary": result_summary,
            "signal_events": signal_events}


def json_record(obj, indent=None):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, default=float,
                      indent=indent, separators=(",", ":") if indent is None else None) + "\n"


def write_outputs(result, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    summary = result["engine_summary"]
    signal_fields = ("event", "time", "direction", "base_time", "close", "boundary")
    if "dmi_length" in result["meta"]["parameters"]:
        signal_fields += ("dmi_plus", "dmi_minus", "di_gap", "adx")
    for filename, rows, default_fields in (
            ("equity.csv", result["equity"], ("time", "cash", "equity")),
            ("daily.csv", summary["daily"], ("date", "pnl", "equity", "return_percent")),
            ("monthly.csv", summary["monthly"], ("month", "pnl", "equity", "return_percent")),
            ("signal-events.csv", result["signal_events"], signal_fields)):
        with (path.parent / filename).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=default_fields)
            writer.writeheader()
            writer.writerows(rows)
    (path.parent / "summary.json").write_text(json_record(summary, indent=2), encoding="utf-8")
    path.write_text(json_record(result), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--intrabar", choices=("stop-first", "target-first"))
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8"))
    if args.intrabar:
        request["intrabar"] = args.intrabar
    step = INTERVAL_SECONDS.get(request["interval"])
    if step is None:
        raise ValueError("Unsupported candle interval: " + request["interval"])
    start, end, warmup = (utc_seconds(request[key], step) for key in ("start", "end", "warmup_start"))
    params, account = request["parameters"], request["account"]
    tick = decimal(request["filters"]["tick_size"])
    if not (warmup < start < end
            and request.get("intrabar", "stop-first") in ("stop-first", "target-first")
            and 0 < params["inner_multiplier"] < params["outer_multiplier"]
            and all(type(params[key]) is int and params[key] > 0 for key in ("ema_length", "atr_length"))
            and params.get("reward_risk", 1) == 1 and account["slippage_ticks"] == 0
            and decimal(account["leverage"]) >= 1 and 0 <= decimal(account["fee_percent"]) < 100
            and min(tick, decimal(account["fixed_margin"]), decimal(account["initial_capital"])) > 0
            and all(decimal(request["filters"][key]) > 0 for key in ("qty_step", "min_qty", "min_notional", "max_qty"))):
        raise ValueError("Invalid strategy, price/timing boundaries, or account parameters")
    csv_hash = hashlib.sha256(args.csv.read_bytes()).hexdigest()
    source_path = args.csv.with_suffix(args.csv.suffix + ".metadata.json")
    source = None
    if source_path.exists():
        source = json.loads(source_path.read_text(encoding="utf-8"))
        if source.get("output_sha256") != csv_hash:
            raise ValueError("CSV hash does not match the official data build metadata")
    candles = load_candles(args.csv, warmup, end, step, tick, order_start=start)
    result = backtest(candles, request, start, end, step)
    result["meta"].update(data_sha256=csv_hash,
                          data_file=str(args.csv.resolve()), data_source_metadata=source)
    write_outputs(result, args.output)
    summary = result["engine_summary"]
    print(json_record({key: summary[key] for key in (
        "closed_trades", "open_trades", "win_rate_percent", "closed_net_pnl", "final_equity",
        "return_percent", "max_drawdown_percent_at_bar_close", "ambiguous_trades")}), end="")


if __name__ == "__main__":
    main()
