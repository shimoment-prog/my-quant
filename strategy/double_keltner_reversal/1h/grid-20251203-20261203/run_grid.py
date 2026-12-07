#!/usr/bin/env python3
"""Evaluate and independently audit the requested Double Keltner grid."""
from __future__ import annotations

import csv
import importlib.util
import itertools
import json
import os
import sys
from pathlib import Path

RUN = Path(__file__).resolve().parent
STRATEGY = RUN.parents[1]
SKILL = STRATEGY.parents[2] / "my-work-skill" / "strategy-backtest"
sys.path.insert(0, str(STRATEGY))
import audit_result
import strategy_adapter as adapter

LENGTHS = (40, 50, 60)
PAIRS = ((2, 3), (2.75, 3.75), (2.5, 3.5), (3, 4))
METRICS = (
    "closed_trades", "winning_trades", "losing_trades", "open_trades",
    "win_rate_percent", "gross_pnl", "fees_paid", "closed_net_pnl",
    "net_mark_to_market", "final_equity", "return_percent",
    "max_drawdown_percent_at_bar_close", "profit_factor_net",
    "ambiguous_trades", "rejected_entries",
)


def write_json(path, value):
    path.write_text(adapter.json_record(value, indent=2), encoding="utf-8")


def main():
    source = RUN / "data/candles-1h.csv"
    coverage = json.loads((RUN / "data/coverage.json").read_text())
    cfg = json.loads((RUN / "request.json").read_text())
    filter_snapshot = RUN / cfg["filters_snapshot"]
    step = adapter.INTERVAL_SECONDS[cfg["interval"]]
    begin, start, end = [adapter.utc_seconds(cfg[key], step) for key in ("warmup_start", "start", "end")]
    bars = adapter.load_candles(source, begin, end, step, adapter.decimal(cfg["filters"]["tick_size"]))
    if coverage["rows"] != len(bars) or coverage["backtest_rows"] != (end - start) // step:
        raise ValueError("Loaded candle coverage differs from the official-data manifest")
    spec = importlib.util.spec_from_file_location("shared_backtest_renderer", SKILL / "scripts/render_review.py")
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)

    records = []
    for length, (inner, outer) in itertools.product(LENGTHS, PAIRS):
        tag = f"{length}-{inner:g}-{outer:g}"
        case_dir = RUN / "cases" / tag
        outputs = case_dir / "results"
        outputs.mkdir(parents=True, exist_ok=True)
        case = {**cfg, "strategy_name": f"双肯特纳逆势 · {length} / {inner:g} / {outer:g}",
                "filters_snapshot": os.path.relpath(filter_snapshot, case_dir),
                "parameters": {**cfg["parameters"], "ema_length": length, "atr_length": length,
                               "inner_multiplier": inner, "outer_multiplier": outer}}
        case["execution"] = {**case["execution"], "channel":
                             f"收盘价 EMA{length} ± 倍数 × Wilder ATR{length}。橙轨 {inner:g}，蓝轨 {outer:g}。"}
        case_request = case_dir / "request.json"
        write_json(case_request, case)
        result = adapter.backtest(bars, case, start, end, step)
        result["meta"].update(
            equity_time_basis="bar_close", data_sha256=coverage["csv_sha256"],
            source_description="币安 ETHUSDT USDT 永续官方 K 线，14 份归档通过校验，末日用官方 REST 补齐。",
        )
        (outputs / "result.json").write_text(adapter.json_record(result), encoding="utf-8")
        # The audit replays Decimal indicators and orders independently of the engine.
        audit_result.verify(case_request, source, outputs)
        audited = json.loads((outputs / "audit.json").read_text())
        assert audited["status"] == "pass"
        checked = renderer.validate_result(json.loads(adapter.json_record(result)))
        renderer.write_ledger(outputs / "trade-ledger.csv", checked)

        stats = result["engine_summary"]
        records.append({"case": tag, "period": length, "orange_multiplier": inner,
                        "blue_multiplier": outer, **{key: stats[key] for key in METRICS},
                        "long_net": stats["long"]["net_pnl"], "short_net": stats["short"]["net_pnl"]})

    records.sort(key=lambda row: row["net_mark_to_market"], reverse=True)
    with (RUN / "ranking.csv").open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    write_json(RUN / "ranking.json", records)
    print(adapter.json_record(records, indent=2))


if __name__ == "__main__":
    main()
