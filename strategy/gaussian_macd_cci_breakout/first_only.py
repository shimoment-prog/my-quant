"""Re-run the original 15m first entries with a fixed stop and two close-based exits."""

import json
from pathlib import Path

import strategy_adapter as engine


BASE = Path(__file__).resolve().parent / "15m"
VARIANT = BASE / "first_only_cci250_dif"


def explain_exit(t, bars, limit):
    if t["status"] != "closed":
        return
    candle = bars[t["exit_bar_start"]]
    side = t["side"]
    kind = t["exit_kind"]
    time = engine.local_time(candle.time)
    if kind == "止损":
        name, adverse = ("最低价", candle.low) if side > 0 else ("最高价", candle.high)
        t["checks"].append(
            engine.describe(
                "盘中止损",
                f"{time} 开始的 K 棒，{name} {adverse:.2f}，止损 {t['stop']:.2f}。不等收盘。",
                side * (adverse - t["stop"]) <= 0,
            )
        )
        return
    cci = t["exit_cci"]
    extreme = cci is not None and side * cci > limit
    a, b, c = t["exit_abs_dif"]
    test = f"> {limit}" if side > 0 else f"< −{limit}"
    value = "缺失" if cci is None else f"{cci:.4f}"
    t["checks"].append(
        engine.describe(
            "收盘 CCI",
            f"{time} 开始的 K 棒，CCI {value}，{'满足' if extreme else '未满足'} {test}",
            extreme == (kind == "CCI"),
        )
    )
    if kind == "DIF":
        t["checks"].append(
            engine.describe(
                "连续三根 DIF 绝对值",
                f"{a:.6f} → {b:.6f} → {c:.6f}，中间一根最高",
                a < b > c,
            )
        )
    t["checks"].append(
        engine.describe(
            "收盘平仓",
            f"{engine.local_time(t['exit_time'])} · {t['exit_reason']}，收盘价 {candle.close:.2f}，成交 {t['exit_price']:.2f}",
            t["exit_reference"] == candle.close and t["exit_time"] == t["exit_bar_end"],
        )
    )


def run():
    original, bars, marks, ind, rates = engine.inputs(BASE)
    overrides = json.loads((VARIANT / "overrides.json").read_text())
    cfg = dict(original, **overrides)
    limit = cfg["exit_cci_limit"]
    if cfg != dict(
        original, max_additions=0, reward_risk=None, exit_rule="cci_dif_turn", exit_cci_limit=limit
    ):
        raise ValueError("Only the exit rules and number of additions may change")
    trades, equity, summary = engine.simulate(bars, marks, ind, rates, cfg)
    indexed = {bar.time: bar for bar in bars}
    for t in trades:
        explain_exit(t, indexed, limit)
    summary["name"] = f"首单 · CCI ±{limit} / DIF 转弱"
    summary["by_exit"] = {
        k: engine.stats([t for t in trades if t.get("exit_kind") == k]) for k in ("CCI", "DIF", "止损")
    }
    summary["by_side"] = {
        k: engine.stats([t for t in trades if t["direction"] == k]) for k in ("long", "short")
    }
    # Reuse the original ledger only after checking its market and every original 1R fill.
    base = json.loads((BASE / "results/result-base.json").read_text())
    first = (engine.epoch(cfg["start"]) - bars[0].time) // engine.BAR_SECONDS[cfg["interval"]]
    candles, series = engine.chart_payload(bars[first:], ind[first:])
    if candles != base["candles"] or series != base["indicators"]:
        raise ValueError("The baseline does not cover the same market or indicators")
    baseline = dict(base["meta"]["simulation"], name="首单 · 固定 1R")
    minutes, _ = engine.resolve_minutes(BASE, bars, set(baseline["dual_touch_bars"]))
    ref, values, ref_stats = engine.simulate(
        bars, marks, ind, rates, dict(original, max_additions=0), minutes
    )
    if (
        ref != base["trades"]
        or values != base["equity"]
        or any(v != baseline[k] for k, v in ref_stats.items() if k != "name")
    ):
        raise ValueError("Original 1R run differs from the archived results")
    comparison = [summary, baseline]
    meta = engine.metadata(cfg, summary, comparison, False)
    meta.update(
        exit_rule=cfg["exit_rule"],
        exit_cci_limit=limit,
        strategy_description=(
            "每段同色趋势仅开一笔。绿通道中阳线收在上轨外，DIF 为正且递增，CCI 在 (0,200] 且递增时做多。"
            "空单反向。盘中先执行固定中轨止损，未触发再按收盘指标离场。"
        ),
        source_description="币安 ETHUSDT U 本位永续 15 分钟成交价、标记价及历史资金费，预热 14 天。",
        limitations=[
            "每根收盘确认，最早从进场后的下一根 K 线检查。即使没有浮盈也执行离场。",
            "盘中止损仅知道触发所在的 K 线区间。收盘成交按参考价加不利滑点估算。",
            "逐笔时间用北京时间，资金图按 UTC 汇总。最大回撤按每根 15 分钟收盘的标记价权益计算。",
            "未模拟订单簿、网络延迟和交易所强平。历史表现不能保证未来收益。",
        ],
    )
    meta["parameters"]["止盈止损"] = (
        f"止损固定在关键 K 中轨。多单 CCI 超过 {limit} 或空单低于 −{limit} 提前离场。"
        "否则检查三根 DIF 绝对值是否先严格上升、再严格下降。"
    )
    meta["costs"]["滑点"] = "入场、盘中止损和收盘平仓均按 2 个基点不利滑点计算，成交价向不利方向取整。"
    meta["costs"]["资金费"] = "跨结算点的持仓先结算再按收盘信号平仓。同一时刻的新仓免收该次资金费。"
    next(s for s in series if s["id"] == "cci")["levels"] = [-limit, -200, 0, 200, limit]
    result = dict(
        schema_version=1, meta=meta, candles=candles, indicators=series, trades=trades, equity=equity
    )
    folder = VARIANT / "results"
    folder.mkdir(exist_ok=True)
    for name, data in (("request", cfg), ("result", result), ("comparison", comparison)):
        (folder / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        )
    for row in comparison:
        print(row["name"], row["trades"], row["net_pnl"], row["final_equity"])


if __name__ == "__main__":
    run()
