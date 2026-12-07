#!/usr/bin/env python3
"""Evaluate and independently audit the requested Double Keltner grid."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path

STRATEGY = Path(__file__).resolve().parent
SKILL = STRATEGY.parents[2] / "my-work-skill" / "strategy-backtest"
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--lengths", type=int, nargs="+", default=LENGTHS, metavar="BARS")
    args = parser.parse_args()
    if len(set(args.lengths)) != len(args.lengths) or min(args.lengths) < 2:
        parser.error("--lengths requires distinct integers of at least 2")
    request_path = args.request.resolve()
    run = request_path.parent
    cfg = json.loads(request_path.read_text())
    interval = cfg["interval"]
    source = run / "data" / f"candles-{interval}.csv"
    coverage = json.loads((run / "data/coverage.json").read_text())
    filter_snapshot = run / cfg["filters_snapshot"]
    filter_data = json.loads(filter_snapshot.read_text())
    step = adapter.INTERVAL_SECONDS[interval]
    begin, start, end = [adapter.utc_seconds(cfg[key], step) for key in ("warmup_start", "start", "end")]
    expected_coverage = {
        "symbol": cfg["symbol"], "interval": interval, "market": cfg["market"],
        "warmup_start_inclusive_ms": begin * 1000, "backtest_start_inclusive_ms": start * 1000,
        "backtest_end_exclusive_ms": end * 1000, "rows": (end - begin) // step,
        "warmup_rows": (start - begin) // step, "backtest_rows": (end - start) // step,
        "missing": 0, "duplicate": 0, "invalid_ohlcv": 0,
        "csv_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    if any(coverage.get(key) != value for key, value in expected_coverage.items()):
        raise ValueError("Candle coverage or digest differs from the request and manifest")
    if filter_data["symbol"] != cfg["symbol"] or any(
        adapter.decimal(filter_data[key]) != adapter.decimal(value) for key, value in cfg["filters"].items()
    ):
        raise ValueError("Order filters differ from the saved snapshot")
    bars = adapter.load_candles(
        source, begin, end, step, adapter.decimal(cfg["filters"]["tick_size"]), order_start=start,
    )
    source_description = (
        f"币安 {cfg['symbol']} USDT 永续官方 K 线，"
        f"{coverage['official_checksum_sources']} 份归档通过校验。"
    )
    if coverage["rest_sources"]:
        source_description += f"另用 {coverage['rest_sources']} 份官方 REST 行情补齐。"
    spec = importlib.util.spec_from_file_location("shared_backtest_renderer", SKILL / "scripts/render_review.py")
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)

    records = []
    for length, (inner, outer) in itertools.product(args.lengths, PAIRS):
        tag = f"{length}-{inner:g}-{outer:g}"
        case_dir = run / "cases" / tag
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
            source_description=source_description,
        )
        raw_result = adapter.json_record(result)
        (outputs / "result.json").write_text(raw_result, encoding="utf-8")
        stats = result["engine_summary"]
        del result, raw_result
        # The audit replays Decimal indicators and orders independently of the engine.
        audit_result.verify(case_request, source, outputs)
        audited = json.loads((outputs / "audit.json").read_text())
        if audited["status"] != "pass":
            raise ValueError(f"Independent audit failed for {tag}")
        checked = renderer.validate_result(json.loads((outputs / "result.json").read_text()))
        renderer.write_ledger(outputs / "trade-ledger.csv", checked)
        del checked

        records.append({"case": tag, "period": length, "orange_multiplier": inner,
                        "blue_multiplier": outer, **{key: stats[key] for key in METRICS},
                        "long_net": stats["long"]["net_pnl"], "short_net": stats["short"]["net_pnl"]})

    records.sort(key=lambda row: row["net_mark_to_market"], reverse=True)
    with (run / "ranking.csv").open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    write_json(run / "ranking.json", records)
    print(adapter.json_record(records, indent=2))


if __name__ == "__main__":
    main()
