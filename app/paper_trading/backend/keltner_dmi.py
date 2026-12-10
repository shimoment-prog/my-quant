"""Incremental double Keltner channels and Wilder directional movement."""
from __future__ import annotations

import math
from decimal import Decimal


INDICATORS = (
    ("kc_middle", "KC", "main", "#f2a444"),
    ("kc_inner_upper", "KC", "main", "#f2a444"),
    ("kc_inner_lower", "KC", "main", "#f2a444"),
    ("kc_outer_upper", "KC", "main", "#539cf6"),
    ("kc_outer_lower", "KC", "main", "#539cf6"),
    ("dmi_plus", "DMI", "rsi", "#4fcba0"),
    ("dmi_minus", "DMI", "rsi", "#f28d8d"),
    ("adx", "ADX", "rsi", "#c2a2ff"),
)
STRATEGY_ID = "double_keltner_dmi_reversal"


def evaluate_setup(setup, bar, params):
    """Return the next setup, signal direction, and audit of a confirmed bar."""
    current = bar["indicators"]
    if (any(current.get(key) is None for key in ("kc_outer_lower", "kc_outer_upper", "dmi_plus", "dmi_minus"))
            or (params["adx_enabled"] and current.get("adx") is None)):
        return setup, 0, None

    close = bar["close"]
    lower, upper = current["kc_outer_lower"], current["kc_outer_upper"]
    breach = 1 if close < lower else -1 if close > upper else 0
    if breach and (setup is None or setup["side"] != breach):
        setup = {
            "side": breach, "trigger_bar_open_ms": bar["open_time_ms"],
            "trigger_close": close, "outer_boundary": lower if breach == 1 else upper,
            "extreme": bar["low"] if breach == 1 else bar["high"],
            "extreme_bar_open_ms": bar["open_time_ms"],
        }
        return setup, 0, None
    if setup is None:
        return None, 0, None

    side = setup["side"]
    extreme = bar["low"] if side == 1 else bar["high"]
    if side * (extreme - setup["extreme"]) < 0:
        setup = dict(setup, extreme=extreme, extreme_bar_open_ms=bar["open_time_ms"])
    inner = current["kc_inner_lower" if side == 1 else "kc_inner_upper"]
    if side * (close - bar["open"]) <= 0 or side * (close - inner) <= 0:
        return setup, 0, None

    di_gap = side * (Decimal(str(current["dmi_plus"])) - Decimal(str(current["dmi_minus"])))
    di_pass = di_gap >= -Decimal(str(params["max_adverse_di_points"]))
    adx_pass = not params["adx_enabled"] or current["adx"] < params["adx_max"]
    checks = [
        {"label": "收盘越过反转侧蓝轨", "pass": True},
        {"label": "关键 K 方向一致并收回橙轨", "pass": True},
        {"label": "DI 差达到入场门槛", "value": float(di_gap),
         "minimum": -params["max_adverse_di_points"], "pass": di_pass},
    ]
    if params["adx_enabled"]:
        checks.append({"label": "ADX 低于入场上限", "value": current["adx"],
                       "exclusive_maximum": params["adx_max"], "pass": adx_pass})
    audit = {"strategy_id": STRATEGY_ID, "trigger": dict(setup),
             "key": {key: bar[key] for key in ("open_time_ms", "close_time_ms", "open", "high", "low", "close")},
             "indicators": dict(current), "signal_time_ms": bar["close_time_ms"] + 1,
             "di_gap": float(di_gap), "adx": current["adx"], "checks": checks}
    return None, side if di_pass and adx_pass else 0, audit


def chart_specs(params):
    """Describe the lines displayed for this strategy."""
    length = params["length"]
    inner, outer = params["inner_multiplier"], params["outer_multiplier"]
    dmi_length = params["dmi_length"]
    names = (
        f"橙色中轨 EMA{length}",
        f"橙色上轨 ×{inner:g}",
        f"橙色下轨 ×{inner:g}",
        f"蓝色上轨 ×{outer:g}",
        f"蓝色下轨 ×{outer:g}",
        f"+DI ({dmi_length})",
        f"−DI ({dmi_length})",
        f"ADX ({dmi_length})",
    )
    return [
        {
            "id": key, "name": name, "type": kind, "pane": pane, "color": color,
            "length": length if kind == "KC" else dmi_length, "source": "close",
        }
        for (key, kind, pane, color), name in zip(INDICATORS, names)
        if key != "adx" or params["adx_enabled"]
    ]


def _wilder(state, key, sample, count, length):
    """Update an exact Wilder accumulator that is stored as a JSON string."""
    previous = Decimal(state.get(key, "0"))
    if count <= length:
        total = previous + sample
        if count < length:
            state[key] = str(total)
            return None
        value = total / length
    else:
        value = ((length - 1) * previous + sample) / length
    state[key] = str(value)
    return value


def calculate(confirmed_state, candle, params):
    """Calculate one candle and return an independent, serializable state."""
    state = dict(confirmed_state)
    count = state.get("count", 0) + 1
    state["count"] = count
    close = Decimal(str(candle["close"]))
    high = Decimal(str(candle["high"]))
    low = Decimal(str(candle["low"]))
    previous_close = Decimal(state.get("previous_close", str(close)))
    previous_high = Decimal(state.get("previous_high", str(high)))
    previous_low = Decimal(state.get("previous_low", str(low)))
    state.update(previous_close=str(close), previous_high=str(high), previous_low=str(low))

    true_range = max(high, previous_close) - min(low, previous_close)
    length = params["length"]
    alpha = 2 / (length + 1)
    price = float(close)
    ema = price if count == 1 else alpha * price + (1 - alpha) * state["ema"]
    state["ema"] = ema

    values = {key: None for key, *_ in INDICATORS}
    if count <= length:
        seed = state.get("atr_seed", []) + [float(true_range)]
        if count == length:
            atr = math.fsum(seed) / length
            state.pop("atr_seed", None)
        else:
            atr = None
            state["atr_seed"] = seed
    else:
        atr = ((length - 1) * state["atr"] + float(true_range)) / length
    if atr is not None:
        state["atr"] = atr
        inner = params["inner_multiplier"] * atr
        outer = params["outer_multiplier"] * atr
        values.update(
            kc_middle=ema,
            kc_inner_upper=ema + inner,
            kc_inner_lower=ema - inner,
            kc_outer_upper=ema + outer,
            kc_outer_lower=ema - outer,
        )

    # Equal upward and downward moves contribute zero to both DM accumulators.
    up = high - previous_high
    down = previous_low - low
    plus_move = up if up > down and up > 0 else Decimal(0)
    minus_move = down if down > up and down > 0 else Decimal(0)
    dmi_length = params["dmi_length"]
    dmi_atr = _wilder(state, "dmi_atr", true_range, count, dmi_length)
    smoothed_plus = _wilder(state, "plus_move", plus_move, count, dmi_length)
    smoothed_minus = _wilder(state, "minus_move", minus_move, count, dmi_length)
    if dmi_atr is not None:
        plus_di = 100 * smoothed_plus / dmi_atr if dmi_atr else Decimal(0)
        minus_di = 100 * smoothed_minus / dmi_atr if dmi_atr else Decimal(0)
        total_di = plus_di + minus_di
        dx = 100 * abs(plus_di - minus_di) / total_di if total_di else Decimal(0)
        adx = _wilder(state, "adx", dx, count - dmi_length + 1, dmi_length)
        values.update(
            dmi_plus=float(plus_di),
            dmi_minus=float(minus_di),
            adx=None if adx is None else float(adx),
        )
    return values, state
