"""Wilder directional movement calculations for hourly studies."""


def wilder_indicators(bars, length, *, include_directional=False):
    """Wilder ATR and DMI with an SMA seed. First ADX averages the first length DXs."""
    atr, plus, minus, adx = (None,) * 4
    tr_seed, plus_seed, minus_seed, dx_seed = [], [], [], []
    output = []
    previous = bars[0]
    for bar in bars:
        tr = max(bar["high"] - bar["low"], abs(bar["high"] - previous["close"]),
                 abs(bar["low"] - previous["close"]))
        up, down = bar["high"] - previous["high"], previous["low"] - bar["low"]
        up, down = (up if up > down and up > 0 else 0, down if down > up and down > 0 else 0)
        previous = bar
        if atr is None:
            tr_seed.append(tr)
            plus_seed.append(up)
            minus_seed.append(down)
            if len(tr_seed) < length:
                output.append((None,) * (5 if include_directional else 3))
                continue
            atr, plus, minus = (sum(seed) / length for seed in (tr_seed, plus_seed, minus_seed))
        else:
            atr = ((length - 1) * atr + tr) / length
            plus = ((length - 1) * plus + up) / length
            minus = ((length - 1) * minus + down) / length
        plus_di = 100 * plus / atr if atr else 0
        minus_di = 100 * minus / atr if atr else 0
        total_di = plus_di + minus_di
        dx = 100 * abs(plus_di - minus_di) / total_di if total_di else 0
        if adx is None:
            dx_seed.append(dx)
            if len(dx_seed) == length:
                adx = sum(dx_seed) / length
        else:
            adx = ((length - 1) * adx + dx) / length
        point = (atr, adx, plus_di - minus_di)
        output.append((*point, plus_di, minus_di) if include_directional else point)
    return output
