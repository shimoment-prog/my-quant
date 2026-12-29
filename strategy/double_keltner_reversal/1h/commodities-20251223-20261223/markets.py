"""Collect public Binance USD-M commodity data, record source hashes and enforce time grid."""

from pathlib import Path
from datetime import datetime, timedelta, timezone
import sys
import csv
import io
import hashlib
import json
from decimal import Decimal as D
from urllib.error import HTTPError
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor

HERE = Path(__file__).resolve().parent
STRATEGY = HERE.parents[1]
SKILL = STRATEGY.parents[2] / "my-work-skill" / "strategy-backtest"
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.insert(0, str(STRATEGY))
import binance_history as h  # noqa: E402

SYMBOLS = {"XAUUSDT": "黄金", "XAGUSDT": "白银", "CLUSDT": "WTI 原油", "BZUSDT": "布伦特原油"}
UTC = timezone.utc
BJ = timezone(timedelta(hours=8))
REST = "https://fapi.binance.com/fapi/v1/"
HOUR = 3600000
START = int(datetime(2025, 12, 23, tzinfo=UTC).timestamp() * 1000)
END = int(datetime(2026, 12, 23, tzinfo=UTC).timestamp() * 1000)


def stamp(ms, zone=UTC):
    return datetime.fromtimestamp(ms / 1000, zone)


def save(p, v):
    h.atomic_bytes(p, (json.dumps(v, ensure_ascii=False, indent=2) + "\n").encode())


def raw(url, path):
    if path.is_file():
        b = path.read_bytes()
        info = json.loads(path.with_suffix(".info").read_text())
        if info["url"] != url or info["sha256"] != hashlib.sha256(b).hexdigest():
            raise ValueError("Cache mismatch " + str(path))
    else:
        b = h.fetch(url, 16 * 1024 * 1024)
        info = dict(
            url=url, sha256=hashlib.sha256(b).hexdigest(), downloaded_at=datetime.now(UTC).isoformat()
        )
        save(path.with_suffix(".info"), info)
        h.atomic_bytes(path, b)
    return json.loads(b), info


def contracts():
    data, src = raw(REST + "exchangeInfo", HERE / "sources/exchange.json")
    markets = {item["symbol"]: item for item in data["symbols"] if item["symbol"] in SYMBOLS}
    assert markets.keys() == SYMBOLS.keys()
    info = {}
    for s in SYMBOLS:
        m = markets[s]
        assert (
            m["status"] == "TRADING"
            and m["underlyingType"] == "COMMODITY"
            and m["contractType"] == "TRADIFI_PERPETUAL"
            and m["marginAsset"] == "USDT"
        )
        f = {item["filterType"]: item for item in m["filters"]}
        lots = [f["LOT_SIZE"], f["MARKET_LOT_SIZE"]]
        filters = dict(
            tick_size=float(f["PRICE_FILTER"]["tickSize"]),
            qty_step=float(max(D(x["stepSize"]) for x in lots)),
            min_qty=float(max(D(x["minQty"]) for x in lots)),
            max_qty=float(min(D(x["maxQty"]) for x in lots if D(x["maxQty"]) > 0)),
            min_notional=float(f["MIN_NOTIONAL"]["notional"]),
        )
        url = REST + "klines?" + urlencode(dict(symbol=s, interval="1h", startTime=0, limit=3))
        first, meta = raw(url, HERE / "sources" / f"{s}-first.json")
        assert len(first) == 3
        print(
            s,
            "listing",
            stamp(m["onboardDate"]),
            "first",
            stamp(first[0][0]),
            "volume",
            [r[5] for r in first],
            filters,
            flush=True,
        )
        info[s] = dict(
            symbol=s,
            filters=filters,
            first=first[0][0],
            onboard=m["onboardDate"],
            source=src,
            initial=meta,
            raw_symbol=m,
        )
    save(HERE / "sources/markets.json", info)
    return info


def get_month(task):
    s, month = task
    name = f"{s}-1h-{month}.zip"
    cache = HERE / "sources" / s
    url = f"{h.BASE_URL}/monthly/klines/{s}/1h/{name}"
    try:
        blob, desc = h.archive_bytes(url, cache)
        return s, h.archive_rows(blob, name, HOUR), desc
    except HTTPError as e:
        if e.code != 404:
            raise
        return s, [], None


def download():
    spec = contracts()
    planned = []
    for symbol, source in spec.items():
        month = stamp(source["first"]).replace(day=1, hour=0)
        while month.strftime("%Y-%m") < stamp(END).strftime("%Y-%m"):
            planned.append((symbol, month.strftime("%Y-%m")))
            month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    rows = {s: [] for s in SYMBOLS}
    sources = {s: [] for s in SYMBOLS}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for s, batch, source in pool.map(get_month, planned):
            if source:
                rows[s].extend(batch)
                sources[s].append(source)
                print(s, source["url"].rsplit("/", 1)[1], len(batch), flush=True)
    for s in SYMBOLS:
        begin = spec[s]["first"]
        available = {r[0] for r in rows[s]}
        missing = sorted(set(range(begin, END, HOUR)) - available)
        while missing:
            part = missing[:990]
            part = part[: next((j for j, t in enumerate(part) if t != part[0] + j * HOUR), len(part))]
            query = urlencode(
                dict(symbol=s, interval="1h", startTime=part[0], endTime=part[-1] + HOUR - 1, limit=len(part))
            )
            url = REST + "klines?" + query
            resp, src = raw(url, HERE / "sources" / s / f"{s}-1h-{part[0]}-{len(part)}.json")
            batch = [h.parse_kline(row, HOUR, url) for row in resp]
            assert [r[0] for r in batch] == part, (s, stamp(part[0]), len(part), len(resp))
            rows[s].extend(batch)
            sources[s].append(src)
            missing = missing[len(part) :]
        data = h.validate_range(rows[s], begin, END, HOUR, int(datetime.now(UTC).timestamp() * 1000))
        assert len(rows[s]) == len(data)
        initial = json.loads((HERE / "sources" / f"{s}-first.json").read_text())
        assert all([D(x) for x in a[:7]] == [D(x) for x in b[:7]] for a, b in zip(initial, data))
        tick = D(str(spec[s]["filters"]["tick_size"]))
        off = [r[0] for r in data if any(D(x) % tick for x in r[1:5])]
        target = HERE / "sources" / s
        buff = io.StringIO(newline="")
        wr = csv.writer(buff)
        wr.writerow(h.FIELDS)
        wr.writerows(data)
        blob = buff.getvalue().encode()
        h.atomic_bytes(target / "candles.csv", blob)
        print(
            s,
            len(data),
            stamp(data[0][0], BJ),
            stamp(data[-1][0], BJ),
            "tick exceptions",
            len(off),
            stamp(off[-1]) if off else None,
            "zero volume",
            sum(D(x[5]) == 0 for x in data),
            flush=True,
        )
        save(
            target / "manifest.json",
            dict(
                symbol=s,
                rows=len(data),
                first=begin,
                end=END,
                sha256=hashlib.sha256(blob).hexdigest(),
                sources=sources[s],
                off_current_tick=len(off),
                saved_at=datetime.now(UTC).isoformat(),
            ),
        )


if __name__ == "__main__":
    download()
