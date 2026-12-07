#!/usr/bin/env python3
"""Fetch Binance USD-M perpetual K lines and contract filters for a backtest request."""

import argparse
import csv
import hashlib
import importlib.util
import json
import shutil
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path


HISTORY_SCRIPT = Path(__file__).resolve().parents[3] / "my-work-skill/strategy-backtest/scripts/binance_history.py"

spec = importlib.util.spec_from_file_location("binance_history", HISTORY_SCRIPT)
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(path, content):
    history.atomic_bytes(path, (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode())


def utc_date(value):
    """The archive downloader starts and ends at UTC day boundaries."""
    if len(value) == 10:
        return date.fromisoformat(value)
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Timestamp must specify its timezone")
    utc = stamp.astimezone(timezone.utc)
    if utc.hour or utc.minute or utc.second or utc.microsecond:
        raise ValueError(f"The Binance archive downloader requires a UTC day boundary: {value}")
    return utc.date()


def reuse_archives(prior, cache, symbol, interval, warmup, end):
    reused = {}
    prefix = f"{symbol}-{interval}-"
    for source in sorted((prior / "cache").glob(f"{prefix}*")):
        suffix = source.name.removeprefix(prefix)
        if not suffix.startswith("rest-") and not warmup.strftime("%Y-%m") <= suffix[:7] <= end.strftime("%Y-%m"):
            continue
        destination = cache / source.name
        if not destination.exists():
            shutil.copyfile(source, destination)
        source_hash = digest(source)
        if digest(destination) == source_hash:
            reused[source.name] = {"prior_path": str(source), "sha256": source_hash}
    return reused


def read_rows(path, step):
    with path.open(newline="") as stream:
        rows = csv.reader(stream)
        if tuple(next(rows)) != history.FIELDS:
            raise ValueError(f"Unexpected candle schema in {path}")
        return [history.parse_kline(row, step, f"{path.name}:{index}") for index, row in enumerate(rows, 2)]


def crosscheck_prior(prior, output, rows, step, symbol, interval):
    prior_csv = prior / output.name
    metadata_path = Path(str(prior_csv) + ".metadata.json")
    if not prior_csv.is_file() or not metadata_path.is_file():
        return {}
    prior_metadata = json.loads(metadata_path.read_text())
    if prior_metadata.get("symbol") != symbol or prior_metadata.get("interval") != interval:
        return {}
    prior_hash = digest(prior_csv)
    prior_manifest = json.loads((prior / "manifest.json").read_text())
    if prior_hash != prior_manifest[output.name]["sha256"] or prior_hash != prior_metadata["output_sha256"]:
        raise ValueError("The cross-check CSV hash differs from the prior manifest")
    prior_rows = {row[0]: row for row in read_rows(prior_csv, step)}
    matched = 0
    for row in rows:
        old = prior_rows.get(row[0])
        if old is None:
            continue
        if row != old:
            raise ValueError(f"Rebuilt data differs from the previous verified CSV at {row[0]}")
        matched += 1
    return {"prior_crosscheck_rows": matched, "prior_crosscheck_differences": 0, "prior_csv_sha256": prior_hash}


def candles(request, data, prior):
    symbol, interval = request["symbol"], request["interval"]
    warmup, start, end = (utc_date(request[key]) for key in ("warmup_start", "start", "end"))
    if not warmup <= start < end:
        raise ValueError("Expected warmup_start <= start < end")
    step = history.INTERVAL_MS[interval]
    start_ms, warmup_ms, end_ms = map(history.date_ms, (start, warmup, end))
    cache = data / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    output = data / f"candles-{interval}.csv"
    reused = reuse_archives(prior, cache, symbol, interval, warmup, end) if prior else {}
    with tempfile.TemporaryDirectory(dir=data) as directory:
        staged = Path(directory) / output.name
        metadata = history.download(symbol, interval, warmup, end, staged, cache)
        rows = read_rows(staged, step)
        if len(rows) != (end_ms - warmup_ms) // step or any(
            row[0] != warmup_ms + index * step for index, row in enumerate(rows)
        ):
            raise ValueError("The output has missing, out-of-order, duplicate, or out-of-range timestamps")
        csv_bytes = staged.read_bytes()
    csv_hash = hashlib.sha256(csv_bytes).hexdigest()
    if csv_hash != metadata["output_sha256"]:
        raise ValueError("The output hash differs from the downloader metadata")
    comparison = crosscheck_prior(prior, output, rows, step, symbol, interval) if prior else {}

    source_records = []
    for source in metadata["sources"]:
        if source.get("kind") == "rest":
            filename = Path(source["raw_cache_file"]).name
        else:
            filename = source["url"].rsplit("/", 1)[1]
            if not source["official_sha256_verified"]:
                raise ValueError(f"Official checksum is missing for {filename}")
        local_path = cache / filename
        if digest(local_path) != source["sha256"]:
            raise ValueError(f"Source data hash mismatch for {filename}")
        source_records.append({**source, "local_file": str(local_path.relative_to(data.parent)), "reused_from": reused.get(filename)})

    metadata["sources"] = source_records
    coverage = {
        "symbol": symbol, "market": "Binance USD-M perpetual", "interval": interval, "timezone": "UTC",
        "warmup_start_inclusive_ms": warmup_ms, "backtest_start_inclusive_ms": start_ms,
        "backtest_end_exclusive_ms": end_ms, "rows": len(rows),
        "warmup_rows": (start_ms - warmup_ms) // step, "backtest_rows": (end_ms - start_ms) // step,
        "first_open_time_ms": rows[0][0], "last_close_time_ms": rows[-1][-1],
        "missing": 0, "duplicate": 0, "invalid_ohlcv": 0, "csv_sha256": csv_hash,
        "source_count": len(source_records),
        "official_checksum_sources": sum(source["official_sha256_verified"] for source in source_records),
        "rest_sources": sum(source.get("kind") == "rest" for source in source_records),
        **comparison,
        "validated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    history.atomic_bytes(output, csv_bytes)
    save_json(Path(str(output) + ".metadata.json"), metadata)
    save_json(data / "coverage.json", coverage)
    print(json.dumps(coverage, ensure_ascii=False), flush=True)


def filters(symbol, data):
    url = "https://fapi.binance.com/fapi/v1/exchangeInfo"
    raw = history.fetch(url, 16 * 1024 * 1024, timeout=12)
    catalog = json.loads(raw)
    contract = next((item for item in catalog["symbols"] if item["symbol"] == symbol), None)
    if not contract or contract["contractType"] != "PERPETUAL" or contract["marginAsset"] != "USDT":
        raise ValueError(f"No Binance USD-M USDT perpetual contract metadata for {symbol}")
    by_type = {item["filterType"]: item for item in contract["filters"]}
    lot = by_type["LOT_SIZE"]
    market = by_type["MARKET_LOT_SIZE"]
    positive_maxima = [Decimal(item["maxQty"]) for item in (lot, market) if Decimal(item["maxQty"]) > 0]
    result = {
        "symbol": symbol,
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "tick_size": by_type["PRICE_FILTER"]["tickSize"],
        "qty_step": str(max(Decimal(lot["stepSize"]), Decimal(market["stepSize"]))),
        "min_qty": str(max(Decimal(lot["minQty"]), Decimal(market["minQty"]))),
        "min_notional": by_type["MIN_NOTIONAL"]["notional"],
        "max_qty": str(min(positive_maxima)) if positive_maxima else None,
        "historical_filter_limitation": "Applies current market quantity and price filters to historical orders.",
        "raw_symbol": contract,
        "provenance": {"url": url, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)},
    }
    history.atomic_bytes(data / "exchangeInfo.raw.json", raw)
    save_json(data / "market-filters.json", result)
    print(json.dumps({key: result[key] for key in ("tick_size", "qty_step", "min_qty", "min_notional", "max_qty")}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path, help="Backtest configuration. Data are written beside it under data/.")
    parser.add_argument("--prior-data", type=Path, help="Optional previously verified data directory for archive reuse and overlap checks.")
    parser.add_argument("part", choices=("all", "candles", "filters"), default="all", nargs="?")
    options = parser.parse_args()
    request_path = options.request.resolve()
    request = json.loads(request_path.read_text())
    data = request_path.parent / "data"
    prior = options.prior_data.resolve() if options.prior_data else None
    if request["market"] != "Binance USD-M perpetual":
        parser.error("This downloader expects a Binance USD-M perpetual request")
    if request["interval"] != "1h":
        parser.error("Double Keltner reversal requires hourly candles (1h)")
    if prior == data:
        parser.error("--prior-data must differ from the output data directory")
    if options.part in ("all", "candles"):
        candles(request, data, prior)
    if options.part in ("all", "filters"):
        filters(request["symbol"], data)

    candle_name = f"candles-{request['interval']}.csv"
    tracked = (candle_name, candle_name + ".metadata.json", "coverage.json", "market-filters.json", "exchangeInfo.raw.json")
    save_json(data / "manifest.json", {
        name: {"sha256": digest(data / name), "bytes": (data / name).stat().st_size}
        for name in tracked if (data / name).is_file()
    })
