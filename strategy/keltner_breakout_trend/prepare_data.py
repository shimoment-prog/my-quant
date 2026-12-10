#!/usr/bin/env python3
"""Attach Binance's original quote volume to an already verified hourly data set."""

import argparse
import csv
from decimal import Decimal
from hashlib import sha256
import io
import json
from pathlib import Path
from zipfile import ZipFile


def prepare(source, output):
    source_csv = source / "candles-1h.csv"
    source_bytes = source_csv.read_bytes()
    source_hash = sha256(source_bytes).hexdigest()
    meta = json.loads(source_csv.with_suffix(".csv.metadata.json").read_bytes())
    if meta["output_sha256"] != source_hash or (meta["symbol"], meta["interval"]) != ("ETHUSDT", "1h"):
        raise ValueError("Existing Binance ETHUSDT 1h candle set does not match its metadata")
    start = meta["warmup_start_inclusive_ms"]
    end = meta["backtest_end_exclusive_ms"]
    raw_rows = {}
    for origin in meta["sources"]:
        archive = source.parent / origin["local_file"]
        raw = archive.read_bytes()
        official_check = archive.with_suffix(".zip.CHECKSUM").read_text().split()[0]
        if not origin["official_sha256_verified"] or sha256(raw).hexdigest() != origin["sha256"] or origin["sha256"] != official_check:
            raise ValueError(f"Checksum mismatch for {archive.name}")
        with ZipFile(io.BytesIO(raw)) as package:
            with package.open(archive.with_suffix(".csv").name) as data:
                for row in csv.reader(io.TextIOWrapper(data, encoding="utf-8-sig", newline="")):
                    if not row or row[0].strip().lower() in {"open_time", "open_time_ms"}:
                        continue
                    opened = int(row[0])
                    if not start <= opened < end:
                        continue
                    quote = Decimal(row[7])
                    if not quote.is_finite() or quote < 0:
                        raise ValueError(f"Invalid quote volume at {opened}")
                    candle = (*row[:8],)
                    if raw_rows.setdefault(opened, candle) != candle:
                        raise ValueError(f"Conflicting archive candles at {opened}")

    with io.StringIO(newline="") as combined:
        reader = csv.DictReader(io.StringIO(source_bytes.decode("utf-8-sig"), newline=""))
        fields = ("open", "high", "low", "close", "volume")
        fieldnames = ["open_time_ms", *fields, "close_time_ms", "quote_volume"]
        writer = csv.DictWriter(combined, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for expected, row in enumerate(reader):
            opened = int(row["open_time_ms"])
            if opened != start + expected * 3600000:
                raise ValueError(f"Missing or misaligned hour at {opened}")
            raw = raw_rows.pop(opened)
            if any(Decimal(row[key]) != Decimal(raw[index]) for index, key in enumerate(fields, 1)):
                raise ValueError(f"OHLCV mismatch at {opened}")
            if row["close_time_ms"] != raw[6]:
                raise ValueError(f"Close time mismatch at {opened}")
            writer.writerow({**row, "quote_volume": raw[7]})
        if raw_rows or expected + 1 != meta["rows"] or start + (expected + 1) * 3600000 != end:
            raise ValueError("Augmented output and Binance archives cover different intervals")
        payload = combined.getvalue().encode()

    output.mkdir(parents=True, exist_ok=True)
    output_hash = sha256(payload).hexdigest()
    saved = output / "candles-1h.csv"
    saved.write_bytes(payload)
    metadata = {**meta, "ohlcv_source_sha256": source_hash, "csv_sha256": output_hash,
                "output_sha256": output_hash, "quote_volume_unit": "USDT",
                "quote_volume_source": "Binance USD-M official Kline field 8 (quote asset volume)",
                "ohlcv_rows_crosschecked": expected + 1}
    saved.with_suffix(".csv.metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    (output / "market-filters.json").write_bytes((source / "market-filters.json").read_bytes())
    print(f"{expected + 1:,} rows · {len(meta['sources'])} verified Binance archives · SHA-256 {output_hash}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Previously verified ETH hourly data folder")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.source, args.output)
