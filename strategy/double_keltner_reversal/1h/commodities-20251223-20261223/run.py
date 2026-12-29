"""Reproduce the original hourly grid for four commodity perpetual contracts."""

from markets import HERE, STRATEGY, START, END, SYMBOLS, HOUR, stamp, save
import csv
import hashlib
import json
import sys
import subprocess
import concurrent.futures


def read(p):
    return json.loads(p.read_text())


def prepare():
    m = read(HERE / "sources/markets.json")
    template = read(STRATEGY / "1h/request.json")
    assert "dmi_length" not in template["parameters"]
    common = max(r["first"] for r in m.values()) + 744 * HOUR
    jobs = {}
    mapping = {}
    for mode in ("available", "prior", "common"):
        mapping[mode] = {}
        for symbol in SYMBOLS:
            ref = HERE / "sources" / symbol
            filters = m[symbol]["filters"]
            meta = read(ref / "manifest.json")
            blob = (ref / "candles.csv").read_bytes()
            assert hashlib.sha256(blob).hexdigest() == meta["sha256"]
            assert meta["end"] == END and not meta["off_current_tick"]
            start = (
                common
                if mode == "common"
                else max(START, meta["first"] + (280 if mode == "available" else 744) * HOUR)
            )
            warmup = 280 if mode == "available" else 744
            first = start - warmup * HOUR
            name = symbol + "-" + stamp(start).strftime("%Y%m%d%H")
            mapping[mode][symbol] = name
            if name in jobs:
                continue
            run = HERE / "symbols" / name
            jobs[name] = run
            data = run / "data"
            data.mkdir(exist_ok=True, parents=True)
            output = data / "candles-1h.csv"
            with (ref / "candles.csv").open() as f, output.open("w", newline="") as w:
                rd = csv.reader(f)
                wr = csv.writer(w)
                wr.writerow(next(rd))
                wr.writerows(row for row in rd if first <= int(row[0]) < END)
            cfg = {
                **template,
                "symbol": symbol,
                "market": "Binance USD-M TradFi perpetual",
                "filters": filters,
                "warmup_start": stamp(first).isoformat(),
                "start": stamp(start).isoformat(),
                "end": stamp(END).isoformat(),
                "warmup_bars": warmup,
                "user_sizing_interpretation": "沿用 Top 30 小时线报告的固定保证金和独立账户。",
            }
            save(run / "request.json", cfg)
            save(data / "market-filters.json", dict(symbol=symbol, **filters, source=m[symbol]["source"]))
            save(
                data / "coverage.json",
                dict(
                    symbol=symbol,
                    interval="1h",
                    market=cfg["market"],
                    warmup_start_inclusive_ms=first,
                    backtest_start_inclusive_ms=start,
                    backtest_end_exclusive_ms=END,
                    rows=(END - first) // HOUR,
                    warmup_rows=warmup,
                    backtest_rows=(END - start) // HOUR,
                    missing=0,
                    duplicate=0,
                    invalid_ohlcv=0,
                    csv_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                    official_checksum_sources=sum(
                        bool(e.get("official_sha256_verified")) for e in meta["sources"]
                    ),
                    rest_sources=sum("fapi.binance.com" in e["url"] for e in meta["sources"]),
                ),
            )
    save(HERE / "mapping.json", mapping)
    return list(jobs.values())


def run_grid(run):
    print("Start", run.name, flush=True)
    with (run / "grid.log").open("w") as log:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(STRATEGY / "run_grid.py"),
                "--request",
                str(run / "request.json"),
                "--lengths",
                *[str(n) for n in range(30, 100, 10)],
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    if proc.returncode:
        print(run.name, (run / "grid.log").read_text()[-920:], flush=True)
        return False
    scores = read(run / "ranking.json")
    assert len(scores) == 28
    print(
        "Done",
        run.name,
        "best",
        scores[0]["case"],
        scores[0]["net_mark_to_market"],
        "positive",
        sum(x["net_mark_to_market"] > 0 for x in scores),
        flush=True,
    )
    return True


if __name__ == "__main__":
    jobs = prepare()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        done = list(pool.map(run_grid, jobs))
    assert all(done)
