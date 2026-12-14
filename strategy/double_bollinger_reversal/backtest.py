#!/usr/bin/env python3
"""Run a single two-band Bollinger reversal backtest on verified one-hour candles."""
from __future__ import annotations

import argparse
import hashlib
import json
from functools import partial
from pathlib import Path

from run_grid import band_levels, engine, rolling_bands


def run(request_path, candles_path, output):
    settings = json.loads(request_path.read_text(encoding="utf-8"))
    coverage = json.loads((candles_path.parent / "coverage.json").read_text(encoding="utf-8"))
    data_hash = hashlib.sha256(candles_path.read_bytes()).hexdigest()
    step = engine.INTERVAL_SECONDS[settings["interval"]]
    warmup, start, end = (engine.utc_seconds(settings[key], step) for key in ("warmup_start", "start", "end"))
    expected = {
        "symbol": settings["symbol"], "interval": settings["interval"],
        "warmup_start_inclusive_ms": warmup * 1000,
        "backtest_start_inclusive_ms": start * 1000, "backtest_end_exclusive_ms": end * 1000,
        "rows": (end - warmup) // step, "warmup_rows": (start - warmup) // step,
        "backtest_rows": (end - start) // step, "csv_sha256": data_hash,
        "missing": 0, "duplicate": 0, "invalid_ohlcv": 0,
    }
    if any(coverage.get(key) != value for key, value in expected.items()):
        raise ValueError("Archived candle coverage or checksum does not match the request")
    candles = engine.load_candles(
        candles_path, warmup, end, step, engine.decimal(settings["filters"]["tick_size"]), order_start=start,
    )
    params = settings["parameters"]
    length = params["period"]
    request = {**settings, "parameters": {**params, "ema_length": length, "atr_length": length}}
    bands = rolling_bands(candles, length)
    result = engine.backtest(
        candles, request, start, end, step, channel_builder=partial(band_levels, bands),
    )
    meta = result["meta"]
    meta.update(
        parameters=params,
        strategy_description=settings["execution"]["channel"] + meta["strategy_description"],
        indicator_seeding=f"中轨和波动幅度从首组完整的 {length} 根已收盘 K 线计算。中轨为 SMA，轨宽使用总体标准差。",
        equity_time_basis="bar_close",
        data_file=str(candles_path.resolve()),
        data_sha256=data_hash,
        data_source_metadata=coverage,
    )
    if "selection" in settings:
        meta["selection"] = settings["selection"]
    for indicator in result["indicators"]:
        indicator["id"] = "bb_" + indicator["id"].removeprefix("kc_")
        indicator["name"] = indicator["name"].replace(f"EMA{length}", f"SMA{length}")
    for trade in result["trades"]:
        trade["signal_stddev"] = trade.pop("signal_atr")
    engine.write_outputs(result, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    run(args.request, args.csv, args.output)
