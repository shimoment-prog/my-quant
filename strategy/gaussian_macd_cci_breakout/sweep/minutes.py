"""Fetch and cross-check ETHUSDT perpetual minute trade bars against the 15m run."""

import csv
import hashlib
import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError

DATA = Path(__file__).resolve().parents[1] / "15m/data"
sys.path.insert(0, str(DATA))
from download_binance import history, SYMBOL, TRADE_START, END  # noqa: E402

CACHE = DATA / "raw/optimization-minutes"
STEP = 60_000


def archives():
    month = datetime.fromtimestamp(TRADE_START / 1000, timezone.utc).date().replace(day=1)
    while history.date_ms(month) < END:
        after = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        if history.date_ms(after) <= END:
            yield "monthly", month.strftime("%Y-%m")
        else:
            while history.date_ms(month) < END:
                yield "daily", month.isoformat()
                month += timedelta(days=1)
        month = after


def get_archive(job):
    frequency, label = job
    name = f"{SYMBOL}-1m-{label}.zip"
    url = f"{history.BASE_URL}/{frequency}/klines/{SYMBOL}/1m/{name}"
    for suffix in ("", ".CHECKSUM"):
        cached = DATA / "raw/1m" / (name + suffix)
        if cached.is_file() and not (CACHE / (name + suffix)).exists():
            history.atomic_bytes(CACHE / (name + suffix), cached.read_bytes())
    try:
        data, source = history.archive_bytes(url, CACHE)
    except HTTPError as exc:
        if exc.code != 404 or frequency != "daily":
            raise
        print("Unavailable:", name, flush=True)
        return [], None
    if not source["official_sha256_verified"]:
        raise ValueError(f"Missing official hash for {name}")
    rows = history.archive_rows(data, name, STEP)
    print(name, len(rows), flush=True)
    return rows, source


def main():
    bars, sources = {}, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for rows, src in pool.map(get_archive, archives()):
            if src:
                sources.append(src)
            for row in rows:
                if TRADE_START <= row[0] < END:
                    if row[0] in bars:
                        raise ValueError(f"Duplicate minute {row[0]}")
                    bars[row[0]] = row
        missing = set(range(TRADE_START, END, STEP)) - bars.keys()
        dates = {datetime.fromtimestamp(t / 1000, timezone.utc).date().isoformat() for t in missing}
        daily = [("daily", day) for day in sorted(dates) if ("daily", day) not in set(archives())]
        for rows, src in pool.map(get_archive, daily):
            used = [r for r in rows if r[0] in missing]
            if used:
                sources.append(dict(src, gap_fill=len(used)))
                for row in used:
                    if row[0] in bars:
                        raise ValueError(f"Duplicate gap fill {row[0]}")
                    bars[row[0]] = row
    missing = set(range(TRADE_START, END, STEP)) - bars.keys()
    if missing:
        raise ValueError(f"{len(missing)} missing from {min(missing)} to {max(missing)}")
    reference = DATA / "candles-15m.csv"
    digest = hashlib.sha256(reference.read_bytes()).hexdigest()
    if digest != json.loads((DATA / "coverage.json").read_text())["series"][reference.name]["sha256"]:
        raise ValueError("15m reference hash changed")
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["time", "open", "high", "low", "close"])
    n = 0
    with reference.open() as f:
        for row in csv.DictReader(f):
            start = int(row["open_time"])
            if not TRADE_START <= start < END:
                continue
            if start != TRADE_START + 15 * n * STEP:
                raise ValueError(f"Unexpected 15m sequence at {start}")
            minute = [bars[t] for t in range(start, start + 15 * STEP, STEP)]
            calculated = (
                Decimal(minute[0][1]),
                max(Decimal(v[2]) for v in minute),
                min(Decimal(v[3]) for v in minute),
                Decimal(minute[-1][4]),
            )
            expected = tuple(Decimal(row[k]) for k in ("open", "high", "low", "close"))
            if calculated != expected:
                raise ValueError(f"Invalid 15m OHLC at {start}: {calculated} != {expected}")
            writer.writerows((r[0] // 1000, *r[1:5]) for r in minute)
            n += 1
    if n * 15 != len(bars) or len(bars) * STEP != END - TRADE_START:
        raise ValueError("Incorrect number of aggregated or minute bars")
    raw = output.getvalue().encode("ascii")
    manifest = dict(
        symbol=SYMBOL,
        market="Binance USD-M",
        interval="1m",
        time_unit="epoch_seconds_UTC",
        start=TRADE_START // 1000,
        end_exclusive=END // 1000,
        rows=len(bars),
        missing=0,
        duplicates=0,
        verified_15m_ohlc=n,
        mismatched_15m_ohlc=0,
        reference_sha256=digest,
        official_sha256_verified=sum(src["official_sha256_verified"] for src in sources),
        sha256=hashlib.sha256(raw).hexdigest(),
        sources=sources,
    )
    history.atomic_bytes(CACHE / "candles.csv", raw)
    history.atomic_bytes(CACHE / "coverage.json", (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
    print({k: v for k, v in manifest.items() if k != "sources"})


if __name__ == "__main__":
    main()
