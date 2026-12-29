"""Replay the five fixed recommendations continuously with and without re-entries."""

import json
import sys
from pathlib import Path
from minute_data import Minutes, sha

HERE = Path(__file__).resolve().parent
SWEEP = HERE.parent / "sweep"
DATA = HERE / "data"
OUT = HERE / "results"
sys.path.insert(0, str(SWEEP))
from grid import sa, aggregate, dmi, save  # noqa: E402
from details import simulate  # noqa: E402

GROUPS = [
    "15m-g250p3-r1-di15-a30-s0.5-cap8",
    "30m-g144p4-r1-di10-a30-s0.5-cap8",
    "15m-g250p4-r1-di15-a30-s0.3-cap8",
    "15m-g200p4-r2-di15-a20-s0.5-cap8",
    "1h-g100p4-r1-di10-a30-s0.3-cap8",
]
DATES = [f"{y}-12-22T00:00:00+08:00" for y in range(2021, 2027)]
PREHEAT = "2021-12-08T00:00:00+08:00"
START, WARM, END = map(sa.epoch, [DATES[0], PREHEAT, DATES[-1]])


def replay(cfg, source, minutes):
    sec = sa.BAR_SECONDS[cfg["interval"]]
    b, m = [aggregate(series, sec // 900) for series in source]
    x = sa.calculate_indicators(b, cfg)
    f = sa.read_funding(DATA / "funding.csv", START, END, sec)
    direction = dmi(b)
    cache = {}
    while True:
        runs = [simulate(b, m, x, f, direction, dict(cfg, max_additions=n), cache) for n in (3, 0)]
        times = {t for _, _, s in runs for t in s["dual_touch_bars"]}
        if times <= cache.keys():
            break
        cache = minutes.windows(times | cache.keys(), sec, b, sa.Bar, WARM)
    offset = (START - WARM) // sec
    return runs, (b[offset:], x[offset:], direction[offset:])


def charts(dest, cfg, runs, payload):
    bars, tech, direction = payload
    candles, series = sa.chart_payload(bars, tech)
    for j, (key, label, color) in enumerate(
        [("di_plus", "+DI 14", "#22b788"), ("di_minus", "−DI 14", "#e25a67"), ("adx", "ADX 14", "#ac83f5")]
    ):
        series.append(
            dict(
                id=key,
                name=label,
                pane="oscillator",
                color=color,
                levels=[cfg["adx_min"]] if j == 2 else [],
                values=[dict(time=b.time, value=round(float(v[j]), 9)) for b, v in zip(bars, direction)],
            )
        )
    rr = cfg["reward_risk"]
    filt = f"顺向 DI 差 ≥ {cfg['di_min']} 点，ADX14 > {cfg['adx_min']}，{cfg['min_stop_pct']}% ≤ 参考止损距离 < 8%"
    comp = [s for _, _, s in runs]
    for idx, (trades, eq, s) in enumerate(runs):
        meta = sa.metadata(cfg, s, comp, idx == 0)
        meta["strategy_name"] += (
            f" · {cfg['interval']} · {cfg['gaussian_period']} 周期 {cfg['gaussian_poles']} 极 · {rr}R"
        )
        meta["strategy_description"] = (
            meta["strategy_description"].replace("设置 1R", f"设置 {rr}R") + " " + filt + "。"
        )
        meta["parameters"].update(
            {
                "高斯通道": f"HLC3，{cfg['gaussian_poles']} 极点，{cfg['gaussian_period']} 周期，1.414 倍，减滞后与快速模式关闭",
                "方向与距离": filt,
                "止盈止损": f"以信号收盘价计算 {rr}R，止损按 0.01 向外取整，保护价固定",
            }
        )
        meta["costs"]["资金费"] = (
            "币安历史费率。早期缺失的 2,036 个结算标记价按同期 15 分钟标记价开盘价估算。"
        )
        meta["source_description"] = (
            "币安 ETHUSDT 永续，15 分钟成交价和标记价，聚合 30 分钟与 1 小时。双触发核对 1 分钟成交价。"
        )
        save(
            dest / ("result-base.json" if idx else "result.json"),
            dict(schema_version=1, meta=meta, candles=candles, indicators=series, trades=trades, equity=eq),
        )
    save(dest / "comparison.json", comp)


def split(run, sec):
    trades, eq, s = run
    assert len(eq) == (END - START) // sec + 1 and eq[-1]["time"] == END

    def segment(a, b):
        start, end = map(sa.epoch, (DATES[a], DATES[b]))
        values = [r["equity"] for r in eq[(start - START) // sec : (end - START) // sec + 1]]
        high = values[0]
        dd = 0
        for v in values:
            high = max(high, v)
            dd = max(dd, 100 * (high - v) / high)
        stats = sa.stats(
            [t for t in trades if t["status"] == "closed" and start <= t["exit_bar_start"] < end]
        )
        return dict(
            begin=DATES[a][:10],
            end=DATES[b][:10],
            initial=values[0],
            final=values[-1],
            net=values[-1] - values[0],
            dd=dd,
            **stats,
        )

    periods = [segment(i, i + 1) for i in range(5)]
    assert abs(sum(y["net"] for y in periods) + 10000 - s["final_equity"]) < 1e-6
    assert sum(y["trades"] for y in periods) == s["trades"]
    daily = [round(v["equity"], 4) for v in eq[:: 86400 // sec]]
    return dict(
        years=periods,
        early=segment(0, 4),
        daily=daily,
        min_equity=min(v["equity"] for v in eq),
        max_distance=max(t["stop_pct"] for t in trades),
        net=s["final_equity"] - 10000,
        **s,
    )


def case(n, uid, source, minutes):
    original = SWEEP / "results/cases" / uid
    cfg = json.loads((original / "request.json").read_text())
    assert cfg["start"] == DATES[4] and cfg["end_exclusive"] == DATES[-1] and cfg["max_stop_pct"] == 8
    cfg.update(start=DATES[0], warmup_start=PREHEAT)
    folder = OUT / "cases" / n
    dest = folder / "results"
    dest.mkdir(parents=True, exist_ok=True)
    save(folder / "request.json", cfg)
    runs, payload = replay(cfg, source, minutes)
    main, base = [split(r, sa.BAR_SECONDS[cfg["interval"]]) for r in runs]
    old = json.loads((original / "results/comparison.json").read_text())[0]
    rec = dict(id=n, source=uid, config=cfg, main=main, base=base, previous=old)
    print(
        n,
        uid,
        main["trades"],
        main["win_rate_pct"],
        main["net"],
        main["max_drawdown_pct"],
        [round(y["net"], 2) for y in main["years"]],
        base["net"],
        flush=True,
    )
    save(folder / "summary.json", rec)
    charts(dest, cfg, runs, payload)
    print("Written", n, flush=True)
    return rec


def main():
    series = json.loads((DATA / "coverage.json").read_text())["series"]
    for name, m in series.items():
        assert not m["missing"] and not m["duplicates"] and m["sha256"] == sha(DATA / name)
    source = [sa.read_bars(DATA / k, WARM, END, 900) for k in ("candles-15m.csv", "mark-price-15m.csv")]
    minutes = Minutes()
    records = [case(f"{i:02}", uid, source, minutes) for i, uid in enumerate(GROUPS, 1)]
    save(OUT / "details.json", records)


if __name__ == "__main__":
    main()
