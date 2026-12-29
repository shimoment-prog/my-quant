"""Replay first entries with a fixed bracket and a confirmed CCI exit."""

import json
from pathlib import Path

import strategy_adapter as engine


BASE = Path(__file__).resolve().parent / "15m"
VARIANT = BASE / "first_only_cci250_rr"
RESULTS = VARIANT / "results"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")


def exit_check(t, lookup, cfg):
    if t["status"] != "closed":
        return
    side, kind = t["side"], t["exit_kind"]
    bar = lookup[t["exit_bar_start"]]
    when = engine.local_time(bar.time)
    if kind == "CCI":
        limit = cfg["exit_cci_limit"]
        condition = f"> {limit}" if side > 0 else f"< −{limit}"
        test = side * t["exit_cci"] > limit and t["exit_time"] == bar.time + 900
        text = (
            f"{engine.local_time(t['exit_time'])} 收盘 CCI {t['exit_cci']:.4f} {condition}，"
            f"收盘价 {bar.close:.2f}，成交价 {t['exit_price']:.2f}"
        )
        label = "CCI 收盘提前平仓"
    else:
        span = (t["exit_bar_end"] - bar.time) // 60
        target = kind == "止盈"
        high = (side > 0) == target
        extreme = bar.high if high else bar.low
        level = t["target"] if target else t["stop"]
        test = extreme >= level if high else extreme <= level
        label = f"{cfg['reward_risk']:g}R 止盈" if target else "固定中轨止损"
        text = (
            f"{when} 开始的 {span} 分钟 K 棒，{'最高' if high else '最低'}价 {extreme:.2f}，"
            f"触发价 {level:.2f}，成交价 {t['exit_price']:.2f}"
        )
    t["checks"].append(engine.describe(label, text, test))


def replay(configs, bars, marks, indicators, rates):
    minutes, sources = {}, []
    while True:
        runs = [engine.simulate(bars, marks, indicators, rates, cfg, minutes) for cfg in configs]
        needed = {tm for _, _, summary in runs for tm in summary["dual_touch_bars"]}
        if needed <= minutes.keys():
            break
        minutes, sources = engine.resolve_minutes(BASE, bars, needed | minutes.keys())
    if any(s["unresolved"] for _, _, s in runs):
        raise ValueError("The minute candles do not fully resolve bracket order")
    lookup = {b.time: b for b in bars}
    minute_lookup = {b.time: b for subset in minutes.values() for b in subset}
    for cfg, (trades, _, summary) in zip(configs, runs):
        for t in trades:
            # At a quarter-hour boundary the 1m bar and the 15m bar share a timestamp.
            if t["status"] == "closed" and t["exit_bar_end"] - t["exit_bar_start"] == 60:
                exit_check(t, minute_lookup, cfg)
            else:
                exit_check(t, lookup, cfg)
        r = cfg["reward_risk"]
        summary.update(
            name=f"CCI ±{cfg['exit_cci_limit']} · {r:g}R",
            reward_risk=r,
            by_exit={
                k: engine.stats([t for t in trades if t.get("exit_kind") == k])
                for k in ("CCI", "止盈", "止损")
            },
            by_side={k: engine.stats([t for t in trades if t["direction"] == k]) for k in ("long", "short")},
        )
    return runs, sources


def metadata(cfg, stats, comparison):
    meta = engine.metadata(cfg, stats, comparison, False)
    r, limit = cfg["reward_risk"], cfg["exit_cci_limit"]
    rule = (
        f"止损固定在关键 K 中轨，目标为 {r:g}R。若仍持仓，多单收盘 CCI 超过 {limit}、"
        f"空单收盘 CCI 低于 −{limit} 时提前离场。"
    )
    meta.update(
        exit_rule=cfg["exit_rule"],
        exit_cci_limit=limit,
        reward_risk=r,
        strategy_description=(
            "每段趋势只开首单。中轨上升、阳线收盘突破上轨、DIF 为正且上升、CCI 在 (0,200] 且上升时开多。"
            "空单反向。" + rule
        ),
        source_description="币安 ETHUSDT U 本位永续 15 分钟成交价、标记价及历史资金费，同根双触发查验 1 分钟档案。",
    )
    meta["parameters"]["止盈止损"] = rule
    meta["costs"]["滑点"] = "入场、止损和 CCI 提前平仓各计 2 个基点不利滑点。固定止盈按限价成交。"
    meta["costs"]["资金费"] = "按币安历史费率及结算标记价，收盘指令执行前先结算跨时点持仓。"
    return meta


def run():
    original, bars, marks, ind, rates = engine.inputs(BASE)
    updates = json.loads((VARIANT / "overrides.json").read_text())
    multiples = updates.pop("reward_risk")
    configs = [dict(original, **updates, reward_risk=r) for r in multiples]
    runs, sources = replay(configs, bars, marks, ind, rates)
    start = (engine.epoch(original["start"]) - bars[0].time) // 900
    candles, series = engine.chart_payload(bars[start:], ind[start:])
    limit = updates["exit_cci_limit"]
    next(s for s in series if s["id"] == "cci")["levels"] = [-limit, -200, 0, 200, limit]
    comparison = [s for _, _, s in runs]
    RESULTS.mkdir(exist_ok=True)
    save(RESULTS / "comparison.json", comparison)
    save(RESULTS / "minute-sources.json", sources)
    for cfg, (trades, equity, summary) in zip(configs, runs):
        meta = metadata(cfg, summary, comparison)
        folder = RESULTS / f"{cfg['reward_risk']:g}r"
        folder.mkdir(exist_ok=True)
        save(folder / "request.json", cfg)
        save(
            folder / "result.json",
            dict(
                schema_version=1,
                meta=meta,
                candles=candles,
                indicators=series,
                trades=trades,
                equity=equity,
            ),
        )
        print(summary["name"], summary["trades"], summary["net_pnl"], summary["final_equity"])


if __name__ == "__main__":
    run()
