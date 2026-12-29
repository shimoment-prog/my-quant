"""Only fetch minute bars when both exit prices are touched in a parent bar."""

import csv
import hashlib
import io
import json
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
OLD = HERE.parent / "15m/data"
LOCAL = HERE / "data/raw/optimization-minutes"
sys.path.insert(0, str(OLD))
from download_binance import history  # noqa: E402


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fetch(day):
    name = f"ETHUSDT-1m-{day}.zip"
    url = f"{history.BASE_URL}/daily/klines/ETHUSDT/1m/{name}"
    raw, src = history.archive_bytes(url, LOCAL)
    assert src["official_sha256_verified"]
    print("1m", day, flush=True)
    return history.archive_rows(raw, name, 60000), src


class Minutes:
    def __init__(self):
        self.used = {}
        self.sources = {}
        self.cache = {}
        for directory in (OLD / "raw/optimization-minutes", LOCAL):
            path = directory / "candles.csv"
            if not path.exists():
                continue
            meta = json.loads((directory / "coverage.json").read_text())
            assert meta["sha256"] == sha(path)
            if directory == LOCAL:
                self.sources.update({s["url"]: s for s in meta["sources"]})
            else:
                self.old_hash = meta["sha256"]
            with path.open() as f:
                for t, *v in list_reader(f):
                    stamp = int(t)
                    if stamp in self.cache and tuple(map(float, self.cache[stamp])) != tuple(map(float, v)):
                        raise ValueError(stamp)
                    self.cache[stamp] = v

    def fill(self, stamps):
        missing = stamps - self.cache.keys()
        days = sorted({datetime.fromtimestamp(t, timezone.utc).date().isoformat() for t in missing})
        with ThreadPoolExecutor(max_workers=3) as pool:
            for rows, src in pool.map(fetch, days):
                self.sources[src["url"]] = src
                for r in rows:
                    stamp = r[0] // 1000
                    if stamp in missing:
                        assert stamp not in self.cache
                        self.cache[stamp] = r[1:5]
        assert stamps <= self.cache.keys()
        self.used.update({t: self.cache[t] for t in stamps})
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\n")
        w.writerow(["time", "open", "high", "low", "close"])
        w.writerows([t, *self.used[t]] for t in sorted(self.used))
        path = LOCAL / "candles.csv"
        history.atomic_bytes(path, out.getvalue().encode())
        info = dict(
            rows=len(self.used),
            sha256=sha(path),
            previous_year_sha256=getattr(self, "old_hash", None),
            sources=list(self.sources.values()),
            note="Only required dual-touch windows. UTC epoch seconds.",
        )
        history.atomic_bytes(LOCAL / "coverage.json", json.dumps(info, indent=2).encode())

    def windows(self, times, sec, bars, bar, warm):
        self.fill({t for start in times for t in range(start, start + sec, 60)})
        result = {}
        for start in times:
            seq = [bar(t, *map(float, self.used[t])) for t in range(start, start + sec, 60)]
            parent = bars[(start - warm) // sec]
            assert (start, seq[0].open, max(p.high for p in seq), min(p.low for p in seq), seq[-1].close) == (
                parent.time,
                parent.open,
                parent.high,
                parent.low,
                parent.close,
            )
            result[start] = seq
        return result


def list_reader(f):
    reader = csv.reader(f)
    assert next(reader) == ["time", "open", "high", "low", "close"]
    return reader
