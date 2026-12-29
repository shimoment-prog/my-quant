"""Build five years of ETHUSDT 1-minute OHLC for no-CCI backtests.

The file is deliberately isolated under ``no_cci``.  It does not modify any
of the frozen 15-minute or existing optimization-minute caches.  Monthly
official Binance Vision archives are preferred, with daily archives used for
the final partial month or any missing monthly rows.  The resulting NumPy
array has no timestamps so it can be reshaped directly by the replay code.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import json
from pathlib import Path
import sys
import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "results"
RAW = HERE / "data" / "raw"
RAW.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / "15m" / "data"))
from download_binance import history  # noqa: E402

SYMBOL = "ETHUSDT"
STEP_MS = 60_000
START_MS = int(datetime.fromisoformat("2021-12-22T00:00:00+08:00").timestamp() * 1000)
END_MS = int(datetime.fromisoformat("2026-12-22T00:00:00+08:00").timestamp() * 1000)


def months(start_ms, end_ms):
    day = datetime.fromtimestamp(start_ms / 1000, timezone.utc).date().replace(day=1)
    while history.date_ms(day) < end_ms:
        yield day.strftime("%Y-%m")
        day = (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def archive_jobs():
    # Monthly archives are available for completed months.  The last month is
    # also attempted monthly first, then covered by daily fallback if needed.
    for label in months(START_MS, END_MS):
        yield "monthly", label


def fetch(job):
    frequency, label = job
    name = f"{SYMBOL}-1m-{label}.zip"
    url = f"{history.BASE_URL}/{frequency}/klines/{SYMBOL}/1m/{name}"
    try:
        raw, source = history.archive_bytes(url, RAW)
        rows = history.archive_rows(raw, name, STEP_MS)
        return rows, source, None
    except Exception as exc:
        # 404 is expected for an unfinished monthly archive.  The caller will
        # request daily archives only for the uncovered dates.
        if getattr(exc, "code", None) == 404:
            return [], None, label
        raise


def read_parent():
    path = ROOT / "five_year" / "data" / "candles-15m.csv"
    expected_hash = json.loads((ROOT / "five_year" / "data" / "coverage.json").read_text())["series"][path.name]["sha256"]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != expected_hash:
        raise ValueError("five_year 15m reference hash changed")
    result = []
    with path.open(newline="") as source:
        for row in csv.DictReader(source):
            t = int(row["open_time"])
            if START_MS <= t < END_MS:
                result.append(tuple(float(row[k]) for k in ("open", "high", "low", "close")))
    if len(result) != (END_MS - START_MS) // (15 * STEP_MS):
        raise ValueError("15m reference does not cover the requested five years")
    return result, digest


def main():
    bars, sources = {}, []
    missing_months = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = [pool.submit(fetch, job) for job in archive_jobs()]
        for future in as_completed(jobs):
            rows, source, missing = future.result()
            if missing:
                missing_months.append(missing)
            if source:
                sources.append(source)
            for row in rows:
                t = int(row[0])
                if START_MS <= t < END_MS:
                    if t in bars:
                        raise ValueError(f"duplicate minute {t}")
                    bars[t] = tuple(float(v) for v in row[1:5])

    expected = set(range(START_MS, END_MS, STEP_MS))
    missing = expected - bars.keys()
    # Fill all uncovered dates with daily archives.  This covers the final
    # partial month and any missing monthly archive without overlapping rows.
    days = sorted({datetime.fromtimestamp(t / 1000, timezone.utc).date().isoformat() for t in missing})
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {}
        for day in days:
            name = f"{SYMBOL}-1m-{day}.zip"
            url = f"{history.BASE_URL}/daily/klines/{SYMBOL}/1m/{name}"
            futures[pool.submit(history.archive_bytes, url, RAW)] = (name, day, url)
        for future in as_completed(futures):
            name, day, url = futures[future]
            try:
                raw, source = future.result()
            except Exception as exc:
                if getattr(exc, "code", None) == 404:
                    continue
                raise
            for row in history.archive_rows(raw, name, STEP_MS):
                t = int(row[0])
                if t in missing:
                    if t in bars:
                        raise ValueError(f"duplicate daily fill {t}")
                    bars[t] = tuple(float(v) for v in row[1:5])
            source["gap_fill_day"] = day
            sources.append(source)

    missing = sorted(expected - bars.keys())
    parent, parent_hash = read_parent()
    if missing:
        # Keep a deterministic NaN placeholder only when Binance has not
        # published the corresponding archive.  The manifest makes this
        # explicit so callers can reject the file for strict backtests.
        values = np.full(((END_MS - START_MS) // STEP_MS, 4), np.nan, dtype=np.float64)
        for i, t in enumerate(range(START_MS, END_MS, STEP_MS)):
            if t in bars:
                values[i] = bars[t]
    else:
        values = np.asarray([bars[t] for t in range(START_MS, END_MS, STEP_MS)], dtype=np.float64)

    if values.shape != ((END_MS - START_MS) // STEP_MS, 4):
        raise ValueError(values.shape)
    finite = np.isfinite(values).all(axis=1)
    parent_mismatches = []
    if finite.all():
        for i, p in enumerate(parent):
            block = values[i * 15 : i * 15 + 15]
            calc = (block[0, 0], block[:, 1].max(), block[:, 2].min(), block[-1, 3])
            if not np.allclose(calc, p, rtol=0, atol=1e-8):
                parent_mismatches.append({
                    "index": i,
                    "time_ms": START_MS + i * 15 * STEP_MS,
                    "minute_aggregate": list(calc),
                    "parent_15m": list(p),
                })

    npy = OUT / "minutes.npy"
    np.save(npy, values, allow_pickle=False)
    manifest = {
        "symbol": SYMBOL,
        "interval": "1m",
        "start_ms": START_MS,
        "end_exclusive_ms": END_MS,
        "rows": int(len(values)),
        "shape": list(values.shape),
        "dtype": str(values.dtype),
        "missing": int(len(missing)),
        "nan_rows": int((~finite).sum()),
        "verified_15m_parents": int(len(parent) - len(parent_mismatches)) if finite.all() else 0,
        "mismatched_15m_parents": len(parent_mismatches),
        "mismatch_samples": parent_mismatches[:20],
        "parent_reference_sha256": parent_hash,
        "npy_sha256": hashlib.sha256(npy.read_bytes()).hexdigest(),
        "source_count": len(sources),
        "official_sha256_verified": sum(bool(s.get("official_sha256_verified")) for s in sources),
        "sources": sources,
    }
    (OUT / "minutes.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: v for k, v in manifest.items() if k != "sources"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
