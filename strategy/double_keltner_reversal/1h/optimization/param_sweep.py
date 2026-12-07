#!/usr/bin/env python3
"""Rerun Double Keltner parameters on chronological calibration and evaluation windows."""
from __future__ import annotations

import csv
import hashlib
import itertools
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent
PERIOD = OUTPUT.parent
STRATEGY = PERIOD.parent
sys.path.insert(0, str(STRATEGY))
import strategy_adapter as adapter

LENGTHS = (30, 40, 50, 60, 75, 100)
INNER_MULTIPLIERS = (2.25, 2.5, 2.75, 3.0, 3.25)
OUTER_MULTIPLIERS = (3.25, 3.5, 3.75, 4.0, 4.25)
TRAIN_SPLIT = "2026-04-02T00:00:00+00:00"
HOLDOUT_START = "2026-08-02T00:00:00+00:00"
METRICS = (
    "closed_trades", "winning_trades", "losing_trades", "open_trades",
    "win_rate_percent", "gross_pnl", "fees_paid", "closed_net_pnl",
    "net_mark_to_market", "return_percent", "max_drawdown_percent_at_bar_close",
    "profit_factor_net", "ambiguous_trades", "rejected_entries",
)


@dataclass(frozen=True, order=True)
class Parameters:
    length: int
    inner: float
    outer: float

    def changes(self, baseline):
        return sum(left != right for left, right in zip(asdict(self).values(), asdict(baseline).values()))


@dataclass(frozen=True)
class Window:
    start: int
    end: int
    stop_index: int


def metric_view(result):
    summary = result["engine_summary"]
    return {metric: summary[metric] for metric in METRICS}


def key_params(params):
    return f"{params.length}/{params.inner:g}/{params.outer:g}"


def select_parameters(cases, families):
    def eligible(record):
        return (record["train"]["closed_trades"] >= 35
                and all(fold["closed_trades"] >= 12 for fold in (record["train_early"], record["train_late"])))

    def robust_key(params):
        record = cases[params]
        weak = min(record["train_early"]["net_mark_to_market"], record["train_late"]["net_mark_to_market"])
        return (weak, record["train"]["net_mark_to_market"], record["train"]["closed_trades"])

    selected = {}
    for family, options in families.items():
        eligible_options = [params for params in options if eligible(cases[params])]
        stable_options = [params for params in eligible_options if robust_key(params)[0] > 0]
        if stable_options:
            selected[family] = max(stable_options, key=robust_key)
    return selected


def neighboring_params(params):
    for key, choices in (
        ("length", LENGTHS), ("inner", INNER_MULTIPLIERS), ("outer", OUTER_MULTIPLIERS),
    ):
        original = asdict(params)
        index = choices.index(original[key])
        for adjacent in (index - 1, index + 1):
            if 0 <= adjacent < len(choices):
                neighbor = Parameters(**{**original, key: choices[adjacent]})
                if neighbor.inner < neighbor.outer:
                    yield neighbor


def run():
    request_path = PERIOD / "request.json"
    candle_path = PERIOD / "data/candles-1h.csv"
    existing_path = PERIOD / "results/result.json"
    request = json.loads(request_path.read_text(encoding="utf-8"))
    step = adapter.INTERVAL_SECONDS[request["interval"]]
    warmup, start, split, holdout, end = [
        adapter.utc_seconds(date, step)
        for date in (request["warmup_start"], request["start"], TRAIN_SPLIT, HOLDOUT_START, request["end"])
    ]
    candles = adapter.load_candles(candle_path, warmup, end, step, adapter.decimal(request["filters"]["tick_size"]))

    def window(first, last):
        return Window(first, last, (last - warmup) // step)

    def simulate(params, scope):
        scoped = {**request, "warmup_bars": (scope.start - warmup) // step}
        scoped["parameters"] = {
            **request["parameters"],
            "ema_length": params.length, "atr_length": params.length,
            "inner_multiplier": params.inner, "outer_multiplier": params.outer,
        }
        return adapter.backtest(candles[:scope.stop_index], scoped, scope.start, scope.end, step)

    original = request["parameters"]
    assert original["ema_length"] == original["atr_length"]
    baseline = Parameters(original["ema_length"], original["inner_multiplier"], original["outer_multiplier"])
    grid = [
        Parameters(length, inner, outer)
        for length, inner, outer in itertools.product(LENGTHS, INNER_MULTIPLIERS, OUTER_MULTIPLIERS)
        if inner < outer
    ]
    scopes = {
        "train": window(start, holdout),
        "train_early": window(start, split),
        "train_late": window(split, holdout),
    }

    cases = {}
    for index, params in enumerate(grid, 1):
        cases[params] = {
            **asdict(params),
            **{name: metric_view(simulate(params, scope)) for name, scope in scopes.items()},
        }
        if index % 48 == 0:
            print(f"Calibration complete for {index}/{len(grid)} parameter sets", flush=True)

    controls = {
        "length": [p for p in grid if p.inner == baseline.inner and p.outer == baseline.outer],
        "inner": [p for p in grid if p.length == baseline.length and p.outer == baseline.outer],
        "outer": [p for p in grid if p.length == baseline.length and p.inner == baseline.inner],
    }
    families = {name: [p for p in members if p != baseline] for name, members in controls.items()}
    families["joint"] = [p for p in grid if p.changes(baseline) >= 2]
    selected = select_parameters(cases, families)
    print(f"Locked candidates using calibration data: { {name: key_params(p) for name, p in selected.items()} }", flush=True)

    # The one-axis controls are fixed by the grid, independently of their metrics.
    validation_cases = set(itertools.chain.from_iterable(controls.values())) | set(selected.values())
    for params in sorted(validation_cases):
        cases[params]["validation"] = metric_view(simulate(params, window(holdout, end)))
    for params in sorted(set(selected.values()) | {baseline}):
        result = simulate(params, window(start, end))
        cases[params]["whole"] = metric_view(result)
        if params == baseline:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
            assert json.loads(adapter.json_record(result["trades"])) == existing["trades"], "Baseline trade mismatch"
            assert json.loads(adapter.json_record(result["equity"])) == existing["equity"], "Baseline equity mismatch"

    for params in selected.values():
        neighbors = list(neighboring_params(params))
        cases[params]["neighbors"] = {
            "tested": len(neighbors),
            "train_positive": sum(cases[p]["train"]["net_mark_to_market"] > 0 for p in neighbors),
            "both_train_segments_positive": sum(
                all(cases[p][scope]["net_mark_to_market"] > 0 for scope in ("train_early", "train_late"))
                for p in neighbors
            ),
            "train_mtm_usdt": {key_params(p): cases[p]["train"]["net_mark_to_market"] for p in neighbors},
        }

    def date_at(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()

    meta = {
        "source_sha256": hashlib.sha256(candle_path.read_bytes()).hexdigest(),
        "engine_sha256": hashlib.sha256((STRATEGY / "strategy_adapter.py").read_bytes()).hexdigest(),
        "original_baseline_parity": "Full-year trade list and 8,760 equity points exactly match archived result.json.",
        "windows": {
            name: [date_at(scope.start), date_at(scope.end)]
            for name, scope in {
                **scopes, "validation": window(holdout, end), "whole": window(start, end)
            }.items()
        },
        "method": (
            "Periods are half-open UTC. Each run starts flat at 10,000 USDT with only earlier bars warming indicators. "
            "PnL comparison uses ending equity minus initial capital, with open trades marked at the period end. "
            "EMA and Wilder ATR lengths move together. Original 1:1 price risk-reward, sizing, OHLC assumptions "
            "and per-side fees apply. Funding, liquidation and extra slippage are omitted as in the baseline."
        ),
        "selection": (
            "Before final validation, select one candidate per family that changes the baseline, with at least "
            "35 closed trades in the full calibration window, 12 in each four-month calibration subperiod "
            "and positive net equity change in both subperiods. Rank by the worse subperiod's net equity "
            "change, then full calibration net equity change, then closure count. "
            "Validation is also shown for fixed one-axis controls as descriptive sensitivity, "
            "and whole-year numbers for selected candidates include the calibration and validation data."
        ),
        "test_count": len(grid),
        "validation_count": len(validation_cases),
        "calibration_positive": sum(c["train"]["net_mark_to_market"] > 0 for c in cases.values()),
        "both_train_segments_positive": sum(
            all(c[p]["net_mark_to_market"] > 0 for p in ("train_early", "train_late")) for c in cases.values()
        ),
        "baseline": key_params(baseline),
        "controls": {name: [key_params(p) for p in members] for name, members in controls.items()},
        "selected": {name: key_params(p) for name, p in selected.items()},
    }
    record = {"meta": meta, "cases": {key_params(p): value for p, value in cases.items()}}
    (OUTPUT / "parameter-sweep.json").write_text(adapter.json_record(record, indent=2), encoding="utf-8")

    with (OUTPUT / "parameter-sweep.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        segments = ["train", "train_early", "train_late", "validation", "whole"]
        writer.writerow(["length", "inner", "outer", "selected_family", *[
            f"{segment}_{metric}" for segment in segments for metric in METRICS
        ]])
        for params, case in cases.items():
            families = ",".join(name for name, choice in selected.items() if choice == params)
            writer.writerow([params.length, params.inner, params.outer, families, *[
                case.get(segment, {}).get(metric, "") for segment in segments for metric in METRICS
            ]])

    print(adapter.json_record({
        "meta": meta,
        "baseline": cases[baseline],
        "selected": {name: cases[p] for name, p in selected.items()},
    }, indent=2), end="")


if __name__ == "__main__":
    run()
