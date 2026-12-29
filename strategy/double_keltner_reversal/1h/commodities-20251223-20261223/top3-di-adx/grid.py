"""420 independent commodity replays. Reuse audited DI-only reviews after matching the full trade paths."""

import csv
import hashlib
import os
import io
import json
import sys
import concurrent.futures as futures
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from functools import lru_cache

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from markets import HERE, BJ, SYMBOLS, save  # noqa: E402
from run import read  # noqa: E402
import strategy_adapter as adapter  # noqa: E402
import audit_result as audit  # noqa: E402
import render_review as renderer  # noqa: E402
from build_review import longest_streaks  # noqa: E402

PAIR = {"XAUUSDT": "gold", "XAGUSDT": "silver", "CLUSDT": "wti", "BZUSDT": "brent"}
DIRS = read(HERE / "mapping.json")["available"]
LIMITS = (10, 15, 20, 25, 30)
ADX = (30, 35, 40, 45, 50, 55, None)


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def local(sec):
    return datetime.fromtimestamp(sec, BJ).strftime("%Y-%m-%d %H:%M")


def write_csv(path, rows):
    with (ROOT / path).open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def cases(s):
    rank = read(HERE / "symbols" / DIRS[s] / "ranking.json")
    return [x["case"] for x in sorted(rank, key=lambda x: -x["net_mark_to_market"])[:3]]


def jobs():
    return [(s, tag, d, a) for d in LIMITS for a in ADX for s in PAIR for tag in cases(s)]


def name(s, tag, d, a):
    return f"{s}-{tag}-di{d}-adx{a or 'off'}" if d else f"{s}-{tag}-base"


def site(s, tag, d, a):
    if d is None:
        return HERE / "symbols" / DIRS[s] / "cases" / tag
    if a is None:
        return HERE / (PAIR[s] + "-top3-dmi") / "cases" / (tag + "-di" + str(d))
    return ROOT / "cases" / name(s, tag, d, a)


@lru_cache(maxsize=4)
def market(s):
    base = HERE / "symbols" / DIRS[s]
    cov = read(base / "data/coverage.json")
    src = base / "data/candles-1h.csv"
    snap = base / "data/market-filters.json"
    basecfg = read(base / "request.json")
    assert cov["symbol"] == s and cov["interval"] == "1h" and cov["csv_sha256"] == digest(src)
    assert cov["warmup_rows"] == 280 and not any(cov[k] for k in ("missing", "duplicate", "invalid_ohlcv"))
    assert all(read(snap)[k] == v for k, v in basecfg["filters"].items())
    assert basecfg["account"] == dict(
        initial_capital=10000, fixed_margin=400, leverage=10, fee_percent=0.05, slippage_ticks=0
    )
    step = 3600
    warm, start, end = [adapter.utc_seconds(basecfg[k], step) for k in ("warmup_start", "start", "end")]
    bars = adapter.load_candles(
        src, warm, end, step, adapter.decimal(basecfg["filters"]["tick_size"]), order_start=start
    )
    assert len(bars) == cov["rows"] == cov["backtest_rows"] + 280
    return src, snap, cov, start, end, bars


def summary(s, tag, d, a, run, result, info):
    st = result["engine_summary"]
    trades = result["trades"]
    eq = result["equity"]
    assert st["rejected_entries"] == 0 and all(check["pass"] for t in trades for check in t["checks"])
    if d:
        assert all(t["di_gap"] >= -d and (a is None or t["adx"] < a) for t in trades)
        assert all(
            e["di_gap"] < -d or (a is not None and e["adx"] >= a)
            for e in result["signal_events"]
            if e["event"] == "entry_filtered"
        )
    closed = [t for t in trades if t["status"] == "closed"]
    vals = sorted([t["net_pnl"] for t in closed], reverse=True)
    net = st["net_mark_to_market"]
    assert abs(net - (eq[-1]["equity"] - 10000)) < 1e-6
    assert abs(net - st["gross_pnl"] + st["fees_paid"] - st["unrealized_pnl"]) < 1e-6
    assert abs(sum(vals) - st["closed_net_pnl"]) < 1e-6
    assert abs(sum(t["fees"] for t in trades) - st["fees_paid"]) < 1e-6
    assert len(vals) == st["closed_trades"]
    assert info["equity_points_checked"] == len(eq)
    streaks = longest_streaks(trades)
    e = [10000] + [p["equity"] for p in eq]
    pt = [0, len(eq) // 3, 2 * len(eq) // 3, len(eq)]
    thirds = [round(e[k] - e[i], 9) for i, k in zip(pt, pt[1:])]
    assert abs(sum(thirds) - net) < 1e-5
    sidecost = sum(t["entry_notional"] + ((t["exit_price"] or 0) * t["quantity"]) for t in trades) / 10000
    sig = [
        [
            t[k]
            for k in (
                "entry_time",
                "direction",
                "entry_price",
                "stop",
                "target",
                "exit_price",
                "exit_bar_start",
                "net_pnl",
            )
        ]
        for t in trades
    ]
    key = hashlib.sha256(json.dumps(sig).encode()).hexdigest()[:20]
    review = run / "results/review"
    return dict(
        id=name(s, tag, d, a),
        symbol=s,
        asset=SYMBOLS[s],
        case=tag,
        channel=tag.replace("-", " / "),
        di=d,
        adx=a,
        start=local(result["meta"]["start_time"]),
        end=local(result["meta"]["end_time"]),
        bars=len(eq),
        closed=len(vals),
        wins=st["winning_trades"],
        losses=st["losing_trades"],
        opened=st["open_trades"],
        rate=st["win_rate_percent"],
        net=net,
        roi=st["return_percent"],
        settled=st["closed_net_pnl"],
        fees=st["fees_paid"],
        dd=st["max_drawdown_percent_at_bar_close"],
        pf=st["profit_factor_net"],
        long=st["long"]["net_pnl"],
        short=st["short"]["net_pnl"],
        long_n=st["long"]["closed_trades"],
        short_n=st["short"]["closed_trades"],
        wstreak=len(streaks[1]),
        lstreak=len(streaks[-1]),
        double=st["ambiguous_trades"],
        wide=info["stops_at_or_beyond_initial_margin_distance"],
        over=sum(t["gross_pnl"] < -400 for t in closed),
        maxstop=info["max_stop_distance_percent"],
        worst=info["max_net_loss"],
        biggest=max([0] + vals),
        ex2=round(net - sum(max(0, x) for x in vals[:2]), 9),
        stress=round(net - sidecost, 9),
        stress3=round(net - 3 * sidecost, 9),
        s1=thirds[0],
        s2=thirds[1],
        s3=thirds[2],
        thirds=sum(z > 0 for z in thirds),
        month=[round(v["pnl"], 6) for v in st["monthly"]],
        split1=local(eq[pt[1] - 1]["time"]),
        split2=local(eq[pt[2] - 1]["time"]),
        fingerprint=key,
        review=os.path.relpath(review / "review.html", ROOT),
        ledger=os.path.relpath(review / "trade-ledger.csv", ROOT),
    )


def replay(task):
    s, tag, d, a = task
    src, snap, cov, start, end, bars = market(s)
    run = site(*task)
    out = run / "results"
    out.mkdir(parents=True, exist_ok=True)
    orig = site(s, tag, None, None)
    cfg = read(orig / "request.json")
    assert cfg["symbol"] == s and cfg["parameters"]["reward_risk"] == 1 and cfg["intrabar"] == "stop-first"
    req = run / "request.json"
    if a is not None:
        cfg = {
            **cfg,
            "strategy_name": cfg["strategy_name"] + f" · DI ≤ {d} · ADX < {a}",
            "strategy_version": "2.0.0",
            "filters_snapshot": os.path.relpath(snap, run),
            "parameters": {
                **cfg["parameters"],
                "dmi_length": 14,
                "max_adverse_di_points": d,
                "adx_strict_max": a,
            },
            "execution": {
                **cfg["execution"],
                "entry_filter": f"关键 K 收盘确认 DMI14，反向 DI 领先不超过 {d} 点，ADX14 严格低于 {a}。未通过时清除信号。",
            },
        }
        save(req, cfg)
    else:
        cfg = read(req)
        assert (
            cfg["parameters"].get("max_adverse_di_points") == d
            and cfg["parameters"].get("adx_strict_max") is None
        )
    raw = out / "result.json"
    if a is not None:
        result = adapter.backtest(bars, cfg, start, end, 3600)
        result["meta"].update(
            data_sha256=cov["csv_sha256"],
            equity_time_basis="bar_close",
            source_description=f"币安 {s} 永续 1 小时成交 K 线。月度行情使用 {cov['official_checksum_sources']} 份官方归档，12 月使用公开 REST 接口。",
        )
        raw.write_text(adapter.json_record(result))
        del result
        with redirect_stdout(io.StringIO()):
            audit.verify(req, src, out)
    info = read(out / "audit.json")
    assert info["status"] == "pass" and info["data_sha256"] == cov["csv_sha256"]
    assert info["request_sha256"] == digest(req) and info["result_sha256"] == digest(raw)
    verified = read(raw)
    renderer.validate_result(verified)
    if a is None:
        trades, eq, *_ = adapter.simulate(bars, cfg, start, end, 3600)
        assert json.loads(adapter.json_record(trades)) == verified["trades"]
        assert json.loads(adapter.json_record(eq)) == verified["equity"]
    return summary(s, tag, d, a, run, verified, info)


def runner(job):
    path = ROOT / "records" / (name(*job) + ".json")
    if path.is_file():
        return read(path)
    rec = replay(job)
    save(path, rec)
    return rec


def main():
    (ROOT / "records").mkdir(exist_ok=True)
    params = [(s, t, None, None) for s in PAIR for t in cases(s)] + jobs()
    assert len(params) == 432 and len(set(params)) == 432
    items = []
    with futures.ProcessPoolExecutor(max_workers=3) as pool:
        for i, r in enumerate(pool.map(runner, params), 1):
            items.append(r)
            if i % 12 == 0:
                print(i, "/432", r["id"], flush=True)
    save(ROOT / "grid.json", items)


if __name__ == "__main__":
    main()
