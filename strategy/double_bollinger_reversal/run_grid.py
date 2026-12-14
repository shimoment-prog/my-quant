#!/usr/bin/env python3
"""Replay the archived one-hour Top 30 experiment with double Bollinger Bands."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
from collections import defaultdict
from decimal import Decimal
from functools import partial
from math import sqrt
from pathlib import Path
from statistics import median
import sys

STRATEGY = Path(__file__).resolve().parent
KELTNER = STRATEGY.parent / "double_keltner_reversal"
SKILL = STRATEGY.parents[2] / "my-work-skill" / "strategy-backtest"
sys.path.insert(0, str(KELTNER))
import strategy_adapter as engine

WINDOW = "top30-20251203-20261203"
CASE_FIELDS = (
    "nonstable_rank", "asset", "symbol", "coverage", "start_beijing", "end_beijing",
    "evaluation_bars", "case", "period", "orange_multiplier", "blue_multiplier",
)
METRICS = (
    "closed_trades", "winning_trades", "losing_trades", "open_trades",
    "win_rate_percent", "gross_pnl", "fees_paid", "closed_net_pnl",
    "net_mark_to_market", "final_equity", "return_percent",
    "max_drawdown_percent_at_bar_close", "profit_factor_net",
    "ambiguous_trades", "rejected_entries",
)


def rolling_bands(candles, length):
    """SMA and population standard deviation of confirmed closing prices."""
    total = square_total = Decimal(0)
    pairs = []
    for index, candle in enumerate(candles):
        price = candle.close
        total += price
        square_total += price * price
        if index >= length:
            previous = candles[index - length].close
            total -= previous
            square_total -= previous * previous
        if index + 1 < length:
            pairs.append(None)
            continue
        mean = total / length
        variance = max(Decimal(0), (square_total - total * mean) / length)
        pairs.append((float(mean), sqrt(variance)))
    return pairs


def band_levels(pairs, _candles, _center_length, _spread_length, inner, outer):
    return [None if pair is None else engine.Channel(
        pair[0], pair[1], pair[0] + inner * pair[1], pair[0] - inner * pair[1],
        pair[0] + outer * pair[1], pair[0] - outer * pair[1],
    ) for pair in pairs]


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def aggregate(case_rows, capital):
    totals = []
    for case, rows in case_rows.items():
        period, orange_multiplier, blue_multiplier = case.split("-")
        closed = sum(row["closed_trades"] for row in rows)
        wins = sum(row["winning_trades"] for row in rows)
        net = sum(row["net_mark_to_market"] for row in rows)
        totals.append({
            "case": case, "period": period, "orange_multiplier": orange_multiplier,
            "blue_multiplier": blue_multiplier, "assets": len(rows),
            "profitable_assets": sum(row["net_mark_to_market"] > 0 for row in rows),
            "closed_trades": closed, "winning_trades": wins,
            "win_rate_percent": Decimal(100) * wins / closed if closed else None,
            "net_pnl_usdt": net, "return_percent": 100 * net / (capital * len(rows)),
            "median_asset_net_usdt": median(row["net_mark_to_market"] for row in rows),
            "fees_usdt": sum(row["fees_paid"] for row in rows),
            "closed_net_usdt": sum(row["closed_net_pnl"] for row in rows),
            "open_trades": sum(row["open_trades"] for row in rows),
        })
    for field, rank in (("win_rate_percent", "win_rate_rank"), ("closed_net_usdt", "closed_net_rank"),
                        ("net_pnl_usdt", "final_net_rank")):
        totals.sort(key=lambda row: (row[field] is not None, row[field]), reverse=True)
        for position, row in enumerate(totals, 1):
            row[rank] = position
    return totals


def run(source, output):
    renderer_spec = importlib.util.spec_from_file_location("review_renderer", SKILL / "scripts/render_review.py")
    renderer = importlib.util.module_from_spec(renderer_spec)
    renderer_spec.loader.exec_module(renderer)
    with (source / "per-asset-all-cases.csv").open(encoding="utf-8-sig", newline="") as stream:
        original_rows = list(csv.DictReader(stream))
    by_symbol = defaultdict(list)
    for row in original_rows:
        by_symbol[row["symbol"]].append(row)
    output.mkdir(parents=True, exist_ok=True)
    case_rows = defaultdict(list)
    detailed = []
    covers = {}
    account = None
    for symbol, rows in by_symbol.items():
        symbol_dir = source / "symbols" / symbol
        cfg = json.loads((symbol_dir / "request.json").read_text())
        coverage = json.loads((symbol_dir / "data/coverage.json").read_text())
        path = symbol_dir / "data/candles-1h.csv"
        if hashlib.sha256(path.read_bytes()).hexdigest() != coverage["csv_sha256"]:
            raise ValueError(f"Archived candle checksum differs for {symbol}")
        step = engine.INTERVAL_SECONDS[cfg["interval"]]
        begin, start, end = (engine.utc_seconds(cfg[key], step) for key in ("warmup_start", "start", "end"))
        candles = engine.load_candles(
            path, begin, end, step, engine.decimal(cfg["filters"]["tick_size"]), order_start=start,
        )
        if account is None:
            account = cfg["account"]
        if cfg["account"] != account:
            raise ValueError(f"Account settings differ across symbols at {symbol}")
        if (end - start) // step != int(rows[0]["evaluation_bars"]):
            raise ValueError(f"Archived evaluation window differs for {symbol}")
        covers[symbol] = coverage
        rolling = {length: rolling_bands(candles, length) for length in {int(row["period"]) for row in rows}}
        for original in rows:
            length = int(original["period"])
            case = original["case"]
            parameters = {**cfg["parameters"], "ema_length": length, "atr_length": length,
                          "inner_multiplier": float(original["orange_multiplier"]),
                          "outer_multiplier": float(original["blue_multiplier"])}
            request = {**cfg, "parameters": parameters}
            trades, equity, events, *_ = engine.simulate(
                candles, request, start, end, step, channel_builder=partial(band_levels, rolling[length]),
            )
            summary = engine.summarize(trades, equity, cfg["account"], events)
            closed = [trade for trade in trades if trade["status"] == "closed"]
            if sum(trade["gross_pnl"] - trade["fees"] for trade in closed) != summary["closed_net_pnl"]:
                raise ValueError(f"Trade ledger and summary disagree for {symbol}, {case}")
            ledger_path = Path("symbols") / symbol / "cases" / case / "results" / "trade-ledger.csv"
            (output / ledger_path).parent.mkdir(parents=True, exist_ok=True)
            ledger_meta = {
                "timezone": cfg["timezone"], "currency": "USDT", "price_currency": "USDT",
                "quantity_unit": cfg["quantity_unit"], "sizing": {"leverage": cfg["account"]["leverage"]},
            }
            renderer.write_ledger(output / ledger_path, {"meta": ledger_meta, "trades": trades})
            row = {
                **{key: original[key] for key in CASE_FIELDS},
                **{key: summary[key] for key in METRICS},
                "long_net": summary["long"]["net_pnl"], "short_net": summary["short"]["net_pnl"],
                "gross_losses_above_initial_margin": sum(
                    trade["gross_pnl"] < -trade["margin_used"] for trade in closed),
                "ledger_path": (Path(output.name) / ledger_path).as_posix(),
            }
            detailed.append(row)
            if original["coverage"] == "full-year":
                case_rows[case].append(row)
        print(f"{symbol}: {len(rows)} cases", flush=True)
    totals = aggregate(case_rows, account["initial_capital"])
    write_csv(output / "per-asset-all-cases.csv", detailed)
    write_csv(output / "ranking.csv", totals)
    record = {"source": str(source), "coverage": covers,
              "channel": "SMA(close, period) ± multiplier × population stdev(close, period)",
              "account": account, "ranking": totals}
    (output / "result.json").write_text(engine.json_record(record, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=KELTNER / "1h" / WINDOW)
    parser.add_argument("--output", type=Path, default=STRATEGY / "1h" / WINDOW)
    options = parser.parse_args()
    run(options.source.resolve(), options.output.resolve())
