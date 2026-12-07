#!/usr/bin/env python3
"""Replay hourly double Keltner configurations with the DMI filter."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
from pathlib import Path

RUN = Path(__file__).resolve().parent
STRATEGY = RUN.parents[1]
BASE = RUN.parent / "uni-5y-20211204-20261204"
SKILL = STRATEGY.parents[2] / "my-work-skill" / "strategy-backtest"
sys.path[:0] = [str(STRATEGY), str(SKILL / "scripts")]

import render_review
import strategy_adapter as adapter
from build_review import longest_streaks
from run_grid import METRICS

STEP = 3600
DI_LENGTH = 14
LIMIT = 15
ADX_LIMIT = 45


def read(path):
    return json.loads(path.read_bytes())


def write_json(path, value, *, indent=2):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(adapter.json_record(value, indent=indent), encoding="utf-8")
    temporary.replace(path)


def combine_ledgers(cases, filename):
    with (RUN / filename).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        header = None
        for row in cases:
            case = row["case"]
            ledger = RUN / "cases" / case / "results" / "trade-ledger.csv"
            with ledger.open(encoding="utf-8-sig", newline="") as case_stream:
                reader = csv.reader(case_stream)
                fields = next(reader)
                if header is None:
                    header = fields
                    writer.writerow(["参数组合", *fields])
                if fields != header:
                    raise ValueError(f"Unexpected ledger columns for {case}")
                writer.writerows([case, *trade] for trade in reader)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adx", action="store_true", help="Also require ADX14 below 45")
    parser.add_argument("--case", help="Replay one original parameter combination")
    parser.add_argument("--di-limit", type=int, default=LIMIT, help="Maximum adverse DI lead in points")
    parser.add_argument("--base-run", type=Path, default=BASE, help="Existing baseline run")
    parser.add_argument("--output-run", type=Path, default=RUN, help="Destination run directory")
    args = parser.parse_args()
    use_adx = args.adx
    di_limit = args.di_limit
    if not 0 <= di_limit <= 100:
        parser.error("--di-limit must be between 0 and 100")
    if di_limit != LIMIT and not args.case:
        parser.error("Specify --case for a custom DI limit")
    base, output_run = args.base_run.resolve(), args.output_run.resolve()
    if not args.case and (base != BASE or output_run != RUN):
        parser.error("Specify --case when using another baseline or output directory")

    source = base / "data" / "candles-1h.csv"
    coverage = read(source.with_name("coverage.json"))
    manifest = read(source.with_name("manifest.json"))
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    base_request = read(base / "request.json")
    if (coverage["symbol"], coverage["interval"]) != (base_request["symbol"], "1h"):
        raise ValueError("Unexpected data coverage instrument")
    if (source_hash != coverage["csv_sha256"] or source_hash != manifest[source.name]["sha256"] or
            any(coverage[key] for key in ("missing", "duplicate", "invalid_ohlcv"))):
        raise ValueError("The reused hourly data differs from its verified source")
    selection = sorted(read(base / "ranking.json"), key=lambda row: -row["net_mark_to_market"])
    selected = list(enumerate(selection, 1))
    if args.case:
        selected = [(rank, row) for rank, row in selected if row["case"] == args.case]
        if not selected:
            parser.error("--case must match an original parameter combination")
    else:
        selected = selected[:5]
    warmup, start, end = (adapter.utc_seconds(base_request[key], STEP)
                          for key in ("warmup_start", "start", "end"))
    assert [warmup * 1000, start * 1000, end * 1000] == [coverage[key] for key in (
        "warmup_start_inclusive_ms", "backtest_start_inclusive_ms", "backtest_end_exclusive_ms"
    )]
    candles = adapter.load_candles(source, warmup, end, STEP,
                                   adapter.decimal(base_request["filters"]["tick_size"]), order_start=start)
    assert len(candles) == coverage["rows"]
    records = []
    for selection_rank, baseline in selected:
        baseline_id = baseline["case"]
        di_suffix = f"-dmi{di_limit}" if di_limit != LIMIT else ""
        case_id = baseline_id + di_suffix + ("-adx45" if use_adx else "")
        case_dir = output_run / "cases" / case_id
        output = case_dir / "results"
        output.mkdir(parents=True, exist_ok=True)
        original = read(base / "cases" / baseline_id / "request.json")
        for field in ("symbol", "interval", "filters", "account", "start", "end", "warmup_start"):
            if original[field] != base_request[field]:
                raise ValueError(f"Original case {case_id} uses a different {field}")
        params = {**original["parameters"], "dmi_length": DI_LENGTH, "max_adverse_di_points": di_limit}
        period, orange, blue = (baseline[key] for key in ("period", "orange_multiplier", "blue_multiplier"))
        indicators = f"DMI{di_limit}" if di_suffix else "DMI"
        if use_adx:
            indicators += " + ADX"
        name = f"双肯特纳逆势 + {indicators} · {period} / {orange:g} / {blue:g}"
        rule = (f"关键K收盘时，多单要求 +DI 减 −DI 至少为 −{di_limit}，"
                f"空单要求 −DI 减 +DI 至少为 −{di_limit}。")
        if use_adx:
            params["adx_strict_max"] = ADX_LIMIT
            rule += "同一根关键K的 ADX14 必须低于 45。"
        rule += "未通过时清除本次信号，再等一次破蓝轨。"
        request = {
            **original, "strategy_name": name, "parameters": params,
            "execution": {**original["execution"], "entry_filter": rule},
            "selection_rank": selection_rank,
            "baseline_result": os.path.relpath(base / "cases" / baseline_id / "results" / "result.json", case_dir),
            "filters_snapshot": os.path.relpath(base / "data" / "market-filters.json", case_dir),
            "market_data_file": os.path.relpath(source, case_dir),
            "market_data_sha256": source_hash,
        }
        write_json(case_dir / "request.json", request)
        result = adapter.backtest(candles, request, start, end, STEP)
        meta = result["meta"]
        meta.update(
            equity_time_basis="bar_close", data_sha256=source_hash, data_file=str(source),
            source_description=(f"币安 {request['symbol']} 永续 1 小时历史 K 线。"
                                f"{coverage['official_checksum_sources']} 份官方归档通过校验，"
                                f"另外有 {coverage['rest_sources']} 份官方 REST 数据。"),
        )
        if request.get("requested_start") and request["requested_start"] != request["start"]:
            meta["limitations"].append(request["coverage_note"])
        stats = result["engine_summary"]
        streaks = longest_streaks(result["trades"])
        filtered = stats["filtered_candidates"]
        row = {
            "case": case_id, "selection_rank": selection_rank, "period": period,
            "orange_multiplier": orange, "blue_multiplier": blue,
            **{key: stats[key] for key in METRICS},
            "long_net": stats["long"]["net_pnl"], "short_net": stats["short"]["net_pnl"],
            "max_win_streak": len(streaks[1]), "max_loss_streak": len(streaks[-1]),
            "filtered_candidates": filtered, "baseline": baseline,
        }
        records.append({**row, "monthly": stats["monthly"]})
        render_review.write_ledger(output / "trade-ledger.csv", result)
        write_json(output / "summary.json", stats)
        write_json(output / "result.json", result, indent=None)
        print(f"{case_id}: {stats['closed_trades']} closures, net {stats['net_mark_to_market']:.2f}", flush=True)
    if args.case:
        return
    records.sort(key=lambda row: -row["net_mark_to_market"])
    csv_rows = [{**{key: value for key, value in row.items() if key not in ("monthly", "baseline")},
                 "baseline_net_mark_to_market": row["baseline"]["net_mark_to_market"],
                 "baseline_win_rate_percent": row["baseline"]["win_rate_percent"],
                 "baseline_closed_trades": row["baseline"]["closed_trades"],
                 "baseline_max_drawdown_percent": row["baseline"]["max_drawdown_percent_at_bar_close"]}
                for row in records]
    ranking = "ranking-dmi-adx" if use_adx else "ranking"
    ledger = "trade-ledger-dmi-adx-all-5.csv" if use_adx else "trade-ledger-all-5.csv"
    with (RUN / f"{ranking}.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(csv_rows[0]))
        writer.writeheader()
        writer.writerows(csv_rows)
    combine_ledgers(records, ledger)
    write_json(RUN / f"{ranking}.json", records)


if __name__ == "__main__":
    main()
