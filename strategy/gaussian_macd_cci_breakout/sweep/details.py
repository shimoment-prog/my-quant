"""Independently replay highlighted cases with the original Python adapter and full trade logs."""

import json
from functools import lru_cache
from grid import sa, OUT, CFG, START, WARM, CUT, END, data, minute_prices, save

FOCUS = {
    "15m-g250p3-r1-di15-a30-s0.5": "盈利组胜率最高",
    "30m-g144p4-r1-di10-a30-s0.5": "分段均盈利",
    "30m-g250p4-r1-di10-a30-s0.8": "主测试净额最高",
    "15m-g200p3-r1.5-di5-a25-s0.5": "15 分钟净额最高",
    "1h-g250p4-r1.5-di10-a20-s0.5": "1 小时净额最高",
    "30m-g100p4-r1-di10-a25-s0.8": "止损均在 10% 内",
    "30m-g250p4-r2-di0-a0-s0.5": "关闭方向过滤的收益对照",
    "15m-g250p3-r1-di15-a30-s0.5-cap8": "8% 上限 · 胜率与收益",
    "30m-g144p4-r1-di10-a30-s0.5-cap8": "8% 上限 · 30 分钟",
    "15m-g200p4-r2-di15-a20-s0.5-cap8": "8% 上限 · 净额最高",
    "15m-g250p4-r1-di15-a30-s0.3-cap8": "8% 上限 · 高胜率对照",
    "1h-g100p4-r1-di10-a30-s0.3-cap8": "8% 上限 · 1 小时对照",
    "1h-g200p3-r1-di5-a30-s0.3": "主测试胜率最高",
    "1h-g200p2-r1-di10-a20-s0.5": "1 小时盈利组胜率最高",
    "30m-g200p4-r1-di15-a20-s0.5": "30 分钟盈利组胜率最高",
}


class Minutes:
    def __init__(self, sec):
        self.sec = sec
        self.values = minute_prices()

    def __contains__(self, time):
        return START <= time < END

    @lru_cache(300)
    def __getitem__(self, time):
        i = (time - START) // 60
        return [
            sa.Bar(time + j * 60, *map(float, r)) for j, r in enumerate(self.values[i : i + self.sec // 60])
        ]


def simulate(b, m, x, f, dmi, cfg, minutes):
    original = sa.make_entry
    screened = 0

    def entry(seq, bars, tech, i, trend, config, balance):
        nonlocal screened
        t = original(seq, bars, tech, i, trend, config, balance)
        if not t:
            return None
        d = trend.side
        p, q, adx = map(float, dmi[i])
        gap = d * (p - q)
        distance = (
            100 * abs(round(100 * t["reference"]) - round(100 * t["stop"])) / round(100 * t["reference"])
        )
        if (
            (cfg["di_min"] and gap < cfg["di_min"])
            or (cfg["adx_min"] and adx <= cfg["adx_min"])
            or distance < cfg["min_stop_pct"]
            or (cfg["max_stop_pct"] and distance >= cfg["max_stop_pct"])
        ):
            screened += 1
            return None
        t.update(di_gap=gap, adx=adx, stop_pct=distance, di_plus=p, di_minus=q)
        if cfg["di_min"]:
            t["checks"].append(sa.describe("顺向 DI 差", f"{gap:.5f} ≥ {cfg['di_min']}"))
        if cfg["adx_min"]:
            t["checks"].append(sa.describe("ADX14", f"{adx:.5f} > {cfg['adx_min']}"))
        t["checks"].append(
            sa.describe(
                "参考止损距离",
                f"{cfg['min_stop_pct']}% ≤ {distance:.5f}%"
                + (f" < {cfg['max_stop_pct']}%" if cfg["max_stop_pct"] else ""),
            )
        )
        return t

    sa.make_entry = entry
    try:
        trades, eq, stats = sa.simulate(b, m, x, f, cfg, minutes)
    finally:
        sa.make_entry = original
    stats["skipped"] -= screened
    stats["filtered"] = screened
    stats["by_stage"] = [sa.stats([t for t in trades if t["stage"] == k]) for k in range(4)]
    stats["by_side"] = {k: sa.stats([t for t in trades if t["direction"] == k]) for k in ["long", "short"]}
    stats["additions"] = sa.stats([t for t in trades if t["stage"]])
    return trades, eq, stats


def case(uid, row):
    interval = row["interval"]
    cap = 8 if uid.endswith("-cap8") else 0
    sec = sa.BAR_SECONDS[interval]
    cfg = dict(
        CFG,
        interval=interval,
        gaussian_period=row["period"],
        gaussian_poles=row["poles"],
        reward_risk=row["rr"],
        dmi_length=14,
        di_min=row["di"],
        adx_min=row["adx"],
        min_stop_pct=row["stop"],
        max_stop_pct=cap,
    )
    bars, marks, funding, directional = data(interval)
    tech = sa.calculate_indicators(bars, cfg)
    minutes = Minutes(sec)
    runs = [
        simulate(bars, marks, tech, funding, directional, dict(cfg, max_additions=a), minutes) for a in (3, 0)
    ]
    comp = [r[-1] for r in runs]
    split = (CUT - WARM) // sec
    earlier = simulate(
        bars[:split],
        marks[:split],
        tech[:split],
        funding,
        directional,
        dict(cfg, end_exclusive="2026-09-22T00:00:00+08:00"),
        minutes,
    )[-1]
    later = simulate(
        bars, marks, tech, funding, directional, dict(cfg, start="2026-09-22T00:00:00+08:00"), minutes
    )[-1]

    def check(prefix, s):
        for k, v in [("n", "trades"), ("wins", "wins"), ("net", "final_equity"), ("dd", "max_drawdown_pct")]:
            assert abs(row[prefix + k] - s[v] + (10000 if k == "net" else 0)) < 1e-5, (
                uid,
                prefix,
                k,
                row[prefix + k],
                s[v],
            )

    check("cap8_" if cap else "", comp[0])
    if not cap:
        for prefix, s in [("base_", comp[1]), ("train_", earlier), ("test_", later)]:
            check(prefix, s)
    folder = OUT / "cases" / uid
    dest = folder / "results"
    dest.mkdir(exist_ok=True, parents=True)
    save(folder / "request.json", cfg)
    offset = (START - WARM) // sec
    candles, series = sa.chart_payload(bars[offset:], tech[offset:])
    for j, (key, label, color) in enumerate(
        [("di_plus", "+DI 14", "#22b788"), ("di_minus", "−DI 14", "#e25a67"), ("adx", "ADX 14", "#ac83f5")]
    ):
        series.append(
            dict(
                id=key,
                name=label,
                pane="oscillator",
                color=color,
                levels=[row["adx"]] if j == 2 and row["adx"] else [],
                values=[
                    dict(time=b.time, value=round(float(v[j]), 9))
                    for b, v in zip(bars[offset:], directional[offset:])
                ],
            )
        )
    filt = (
        (f"顺向 DI ≥ {row['di']} 点" if row["di"] else "不限制 DI")
        + ("，ADX14 > " + str(row["adx"]) if row["adx"] else "，不限制 ADX")
        + f"，参考止损距离 ≥ {row['stop']}%"
        + (f" 且 < {cap}%" if cap else "")
    )
    name = f"{interval} · {row['period']} 周期 {row['poles']} 极 · {row['rr']}R"
    for idx, (trades, eq, s) in enumerate(runs):
        meta = sa.metadata(cfg, s, comp, idx == 0)
        meta["strategy_name"] += " · " + name
        meta["strategy_description"] = (
            meta["strategy_description"].replace("设置 1R", f"设置 {row['rr']}R") + " " + filt + "。"
        )
        meta["parameters"].update(
            {
                "高斯通道": f"HLC3，{row['poles']} 极点，{row['period']} 周期，1.414 倍，减滞后与快速模式关闭",
                "方向与距离": filt,
                "止盈止损": f"以信号收盘价计算 {row['rr']}R，止损按 0.01 向外取整，保护价固定",
            }
        )
        meta["source_description"] = (
            "币安 ETHUSDT 永续 15 分钟成交价和标记价。30 分钟和 1 小时按时间聚合。双触发用 1 分钟成交价核对，使用历史资金费。"
        )
        save(
            dest / ("result-base.json" if idx else "result.json"),
            dict(schema_version=1, meta=meta, candles=candles, indicators=series, trades=trades, equity=eq),
        )
    save(dest / "comparison.json", comp)
    return dict(
        id=uid,
        tag=FOCUS[uid],
        main=comp[0],
        base=comp[1],
        train=earlier,
        test=later,
        cap=cap,
        source=row["id"],
    )


if __name__ == "__main__":
    lookup = {r["id"]: r for r in json.loads((OUT / "raw.json").read_text())}
    cards = []
    for uid in FOCUS:
        item = case(uid, lookup[uid.removesuffix("-cap8")])
        cards.append(item)
        print(
            uid,
            round(item["main"]["final_equity"] - 10000, 2),
            round(item["test"]["final_equity"] - 10000, 2),
            flush=True,
        )
    save(OUT / "details.json", cards)
