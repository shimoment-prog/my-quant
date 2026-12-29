"""Extend the original Gaussian ETHUSDT reference data without editing that run."""

from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from urllib.parse import urlencode
import json
import sys

HERE = Path(__file__).resolve().parent
BASE = HERE.parents[1] / "15m/data"
sys.path.insert(0, str(BASE))
import download_binance as src  # noqa: E402

PREVIOUS_START = src.START
src.HERE = HERE
src.START = int(datetime.fromisoformat("2021-12-08T00:00:00+08:00").timestamp() * 1000)
src.TRADE_START = int(datetime.fromisoformat("2021-12-22T00:00:00+08:00").timestamp() * 1000)
H = src.history
STEP = src.STEP
START, TRADE_START, END = src.START, src.TRADE_START, src.END


def cached_inputs():
    for subfolder in ("markPriceKlines", "klines", ""):
        for path in (BASE / "raw" / subfolder).glob("*"):
            target = HERE / "raw" / subfolder / path.name
            if path.is_file() and not target.exists():
                H.atomic_bytes(target, path.read_bytes())


def funding_batches():
    start = START
    while start < PREVIOUS_START:
        end = min(PREVIOUS_START, start + 300 * 86_400_000)
        query = urlencode({"symbol": src.SYMBOL, "startTime": start, "endTime": end - 1, "limit": 1000})
        items, meta = src.read_endpoint(
            f"{src.REST_BASE}/fundingRate?{query}", HERE / "raw" / f"funding-{start}.json"
        )
        if not isinstance(items, list) or len(items) >= 1000:
            raise ValueError("Invalid funding batch")
        print("Funding", start, end, len(items), sum(not row.get("markPrice") for row in items), flush=True)
        yield items, meta
        start = end


def fetch():
    cached_inputs()
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(src.fetch_archive, task) for task in src.archive_requests()]
        fees = list(funding_batches())
        result = [future.result() for future in futures]
    return result, fees


def fill_minute_gap(stamp):
    date = datetime.fromtimestamp(stamp / 1000, timezone.utc).date()
    name = f"ETHUSDT-1m-{date}.zip"
    cache = HERE / "raw/markPriceKlines"
    raw, info = H.archive_bytes(f"{H.BASE_URL}/daily/markPriceKlines/ETHUSDT/1m/{name}", cache)
    bars = [row for row in H.archive_rows(raw, name, 60000) if stamp <= row[0] < stamp + STEP]
    assert [r[0] for r in bars] == list(range(stamp, stamp + STEP, 60000))
    info.update(
        raw_cache_file=str((cache / name).relative_to(HERE)),
        candles_used_as_gap_fill=1,
        aggregation="15 consecutive native 1-minute mark bars",
        open_ms=stamp,
    )
    return (
        stamp,
        bars[0][1],
        str(max(Decimal(r[2]) for r in bars)),
        str(min(Decimal(r[3]) for r in bars)),
        bars[-1][4],
        "0",
        stamp + STEP - 1,
    ), info


def main():
    rows, fees = fetch()
    now = datetime.now(timezone.utc)
    checks = {}
    for key, filename in (("klines", "candles-15m.csv"), ("markPriceKlines", "mark-price-15m.csv")):
        batch = [r for cat, b, _ in rows if cat == key for r in b if START <= r[0] < END]
        sources = [info for cat, _, info in rows if cat == key]
        missing = set(range(START, END, STEP)) - {r[0] for r in batch}
        days = sorted({datetime.fromtimestamp(t / 1000, timezone.utc).date().isoformat() for t in missing})
        for day in days:
            _, result, info = src.fetch_archive((key, "daily", day))
            supplement = [r for r in result if r[0] in missing]
            batch.extend(supplement)
            missing.difference_update(r[0] for r in supplement)
            sources.append(dict(info, candles_used_as_gap_fill=len(supplement)))
        if key == "markPriceKlines":
            # The 15m feed also truncates the two bars on either side of the 03:45 gap.
            partial = {1699587000000, 1699588800000}
            batch = [r for r in batch if r[0] not in partial]
            for stamp in sorted(missing | partial):
                row, info = fill_minute_gap(stamp)
                batch.append(row)
                if stamp in partial:
                    info.update(candles_used_as_gap_fill=0, partial_candles_replaced=1)
                sources.append(info)
        assert len(batch) == len({r[0] for r in batch})
        ordered = H.validate_range(batch, START, END, STEP, int(now.timestamp() * 1000))
        assert all(s["official_sha256_verified"] for s in sources)
        checks[filename] = dict(
            rows=len(ordered),
            warmup_rows=(TRADE_START - START) // STEP,
            trade_range_rows=(END - TRADE_START) // STEP,
            first_open_ms=ordered[0][0],
            last_open_ms=ordered[-1][0],
            missing=0,
            duplicates=0,
            invalid_ohlcv=0,
            official_checksums_verified=len({s["url"] for s in sources}),
            sources=sources,
            sha256=src.write_csv(filename, src.FIELDS, (r[:6] for r in ordered)),
        )
        if key == "markPriceKlines":
            marks = {r[0]: r[1] for r in ordered}
    inputs = [r for batch, _ in fees for r in batch]
    sources = [meta for _, meta in fees]
    old = json.loads((BASE / "coverage.json").read_text())
    for meta in old["series"]["funding.csv"]["source"]:
        items, info = src.read_endpoint(meta["url"], HERE / meta["raw_cache_file"])
        assert info["sha256"] == meta["sha256"]
        inputs.extend(items)
        sources.append(info)
    fstep = src.FUNDING_STEP
    funding = []
    proxy = []
    slots = list(range(START, END, fstep))
    assert len(inputs) == len(slots)
    for slot, item in zip(slots, inputs):
        ts = int(item["fundingTime"])
        assert abs(ts - slot) <= 1000 and item["symbol"] == "ETHUSDT"
        price = item.get("markPrice")
        if not price:
            price = marks[slot]
            proxy.append(slot)
        assert Decimal(price).is_finite() and Decimal(price) > 0 and Decimal(item["fundingRate"]).is_finite()
        funding.append((ts, item["fundingRate"], price))
    checks["funding.csv"] = dict(
        rows=len(funding),
        trade_range_rows=sum(t >= TRADE_START for t in slots),
        missing=0,
        duplicates=0,
        schedule_ms=fstep,
        first_scheduled_time_ms=slots[0],
        last_scheduled_time_ms=slots[-1],
        max_abs_scheduled_offset_ms=max(abs(r[0] - s) for r, s in zip(funding, slots)),
        mark_price_proxy_rows=len(proxy),
        trade_mark_price_proxy_rows=sum(t >= TRADE_START for t in proxy),
        proxy_slots_ms=proxy,
        note="Original Binance fundingTime in ms and actual funding rate. Missing settlement marks use the 15m mark open at the exact scheduled settlement.",
        source=sources,
        sha256=src.write_csv("funding.csv", ("funding_time", "funding_rate", "mark_price"), funding),
    )
    for filename in checks:
        previous = (BASE / filename).read_bytes().split(b"\n", 1)[1]
        assert (HERE / filename).read_bytes().endswith(previous), filename
    coverage = dict(
        source=old["source"],
        downloaded_at=now.isoformat(),
        local_timezone="Asia/Shanghai",
        warmup_start_ms=START,
        trade_start_ms=TRADE_START,
        end_exclusive_ms=END,
        interval_ms=STEP,
        series=checks,
    )
    H.atomic_bytes(HERE / "market-filters.json", (json.dumps(src.filters(), indent=2) + "\n").encode())
    H.atomic_bytes(HERE / "coverage.json", (json.dumps(coverage, indent=2) + "\n").encode())
    print("Complete", [(k, v["rows"], v["trade_range_rows"]) for k, v in checks.items()])


if __name__ == "__main__":
    main()
