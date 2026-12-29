"""Brent-only follow-up to the 1h commodity sweep, using identical prices and sizing."""

from pathlib import Path
from contextlib import redirect_stdout
from datetime import datetime
import hashlib
import json
import csv
import io
import os
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from markets import BJ, STRATEGY, HERE, save  # noqa: E402
from run import read  # noqa: E402
import strategy_adapter as adapter  # noqa: E402
import audit_result as audit  # noqa: E402
from build_review import longest_streaks  # noqa: E402
import render_review as renderer  # noqa: E402

BASE = HERE / "symbols" / read(HERE / "mapping.json")["available"]["BZUSDT"]
CANDLES = BASE / "data/candles-1h.csv"
DI = read(STRATEGY / "1h/request-dmi.json")["parameters"]
DEFAULT = DI["max_adverse_di_points"]
LIMITS = [DEFAULT, 10, 20, 25, 30]
TOP = sorted(read(BASE / "ranking.json"), key=lambda r: -r["net_mark_to_market"])[:3]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def beijing(t):
    return datetime.fromtimestamp(t, BJ).strftime("%Y-%m-%d %H:%M")


def write_csv(file, rows):
    with (ROOT / file).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerows(rows)


def tradeset(result):
    # Changing earlier exposure can change the stop even at the same entry time.
    return {(t["entry_time"], t["direction"], t["stop"], t["target"]): t for t in result["trades"]}


def describe(result, tag, limit, path, baseline):
    stats = result["engine_summary"]
    t = tradeset(result)
    base = tradeset(baseline)
    closed = [x for x in t.values() if x["status"] == "closed"]
    big = max(closed, key=lambda x: x["net_pnl"])
    best_two = sum(sorted((x["net_pnl"] for x in closed), reverse=True)[:2])
    streaks = longest_streaks(result["trades"])
    shared = t.keys() & base.keys()
    same = [
        k for k in shared if all(t[k][v] == base[k][v] for v in ("stop", "target", "exit_price", "net_pnl"))
    ]
    drop = [base[k] for k in base.keys() - t.keys()]
    add = [t[k] for k in t.keys() - base.keys()]

    def total(rows):
        return sum(x["net_pnl"] or 0 for x in rows)

    assert len(t) == len(result["trades"])
    assert abs(stats["net_mark_to_market"] - (stats["final_equity"] - 10000)) < 1e-7
    assert len(same) == len(shared)
    assert (
        abs(
            total(add)
            - total(drop)
            - (stats["closed_net_pnl"] - baseline["engine_summary"]["closed_net_pnl"])
        )
        < 1e-7
    )
    if limit is not None:
        assert all(x["di_gap"] >= -limit and all(c["pass"] for c in x["checks"]) for x in t.values())
        assert all(v["di_gap"] < -limit for v in result["signal_events"] if v["event"] == "entry_filtered")
    risk = read(path / "audit.json")
    over400 = [x for x in closed if x["gross_pnl"] < -400]
    assert risk["realized_gross_loss_exceeds_margin_count"] == sum(
        -x["gross_pnl"] > x["margin_used"] for x in closed
    )
    assert not stats["rejected_entries"]
    assert abs(sum(x["fees"] for x in t.values()) - stats["fees_paid"]) < 1e-6
    assert (
        abs(stats["gross_pnl"] - stats["fees_paid"] + stats["unrealized_pnl"] - stats["net_mark_to_market"])
        < 1e-6
    )
    return dict(
        tag=tag,
        over400=len(over400),
        over400_ids=[x["id"] for x in over400],
        wide=risk["stops_at_or_beyond_initial_margin_distance"],
        maxstop=risk["max_stop_distance_percent"],
        worstgross=risk["max_gross_loss"],
        worstnet=risk["max_net_loss"],
        wide_ids=[x["trade_id"] for x in risk["planned_stop_margin_observations"]],
        floating=stats["unrealized_pnl"],
        open_fees=sum(x["fees"] for x in t.values() if x["status"] == "open"),
        case=tag.replace("-", " / "),
        limit=limit,
        closed=len(closed),
        wins=stats["winning_trades"],
        losses=stats["losing_trades"],
        opened=stats["open_trades"],
        rate=stats["win_rate_percent"],
        net=stats["net_mark_to_market"],
        settled=stats["closed_net_pnl"],
        gross=stats["gross_pnl"],
        fees=stats["fees_paid"],
        roi=stats["return_percent"],
        dd=stats["max_drawdown_percent_at_bar_close"],
        pf=stats["profit_factor_net"],
        wstreak=len(streaks[1]),
        lstreak=len(streaks[-1]),
        filtered=stats.get("filtered_candidates", 0),
        double=stats["ambiguous_trades"],
        long=stats["long"]["net_pnl"],
        short=stats["short"]["net_pnl"],
        removed=len(drop),
        removed_net=total(drop),
        added=len(add),
        added_net=total(add),
        best_id=big["id"],
        best_pnl=big["net_pnl"],
        best_time=beijing(big["entry_time"]),
        best_gap=big.get("di_gap"),
        best_adx=big.get("adx"),
        ex_two=stats["net_mark_to_market"] - best_two,
        exbest=stats["net_mark_to_market"] - big["net_pnl"],
        review=os.path.relpath(path / "review/review.html", ROOT),
        ledger=os.path.relpath(path / "review/trade-ledger.csv", ROOT),
        monthly=stats["monthly"],
    )


def main():
    coverage = read(BASE / "data/coverage.json")
    assert coverage["symbol"] == "BZUSDT" and coverage["interval"] == "1h"
    assert coverage["csv_sha256"] == digest(CANDLES)
    assert beijing(coverage["backtest_start_inclusive_ms"] // 1000) == "2026-04-13 09:00"
    assert beijing(coverage["backtest_end_exclusive_ms"] // 1000) == "2026-12-23 08:00"
    assert [
        coverage[k] for k in ("warmup_rows", "backtest_rows", "missing", "duplicate", "invalid_ohlcv")
    ] == [280, 6095, 0, 0, 0]
    assert DI["dmi_length"] == 14 and DEFAULT == 15
    assert [r["case"] for r in TOP] == ["40-3-4", "40-2.75-3.75", "30-2.5-3.5"]
    snap = BASE / "data/market-filters.json"
    basecfg = read(BASE / "request.json")
    assert all(read(snap)[k] == v for k, v in basecfg["filters"].items())
    step = 3600
    warm, start, end = [adapter.utc_seconds(basecfg[k], step) for k in ("warmup_start", "start", "end")]
    bars = adapter.load_candles(
        CANDLES, warm, end, step, adapter.decimal(basecfg["filters"]["tick_size"]), order_start=start
    )
    scores = []
    for row in TOP:
        tag = row["case"]
        original = BASE / "cases" / tag
        cfg = read(original / "request.json")
        baseline = read(original / "results/result.json")
        oldaudit = read(original / "results/audit.json")
        assert oldaudit["status"] == "pass" and oldaudit["data_sha256"] == coverage["csv_sha256"]
        assert oldaudit["result_sha256"] == digest(original / "results/result.json")
        assert oldaudit["request_sha256"] == digest(original / "request.json")
        control = adapter.backtest(bars, cfg, start, end, step)
        for field in ("trades", "equity", "engine_summary"):
            assert json.loads(adapter.json_record(control[field])) == baseline[field]
        scores.append(describe(baseline, tag, None, original / "results", baseline))
        del control
        # Check adjacent limits separately for the leading strategy in the primary comparison.
        for limit in LIMITS + ([14, 16] if tag == "30-2.5-3.5" else []):
            dest = ROOT / "cases" / f"{tag}-di{limit}"
            out = dest / "results"
            out.mkdir(parents=True, exist_ok=True)
            request = {
                **cfg,
                "strategy_name": cfg["strategy_name"] + f" · DMI14 反向领先 ≤ {limit}",
                "strategy_version": "2.0.0",
                "filters_snapshot": os.path.relpath(snap, dest),
                "parameters": {
                    **cfg["parameters"],
                    "dmi_length": DI["dmi_length"],
                    "max_adverse_di_points": limit,
                },
                "execution": {
                    **cfg["execution"],
                    "entry_filter": f"关键 K 收盘按 Wilder DMI14 判断，反向 DI 最多领先 {limit} 点，未通过则重置信号。ADX 仅供查看。",
                },
            }
            assert "adx_strict_max" not in request["parameters"]
            save(dest / "request.json", request)
            result = adapter.backtest(bars, request, start, end, step)
            result["meta"].update(
                data_sha256=coverage["csv_sha256"],
                equity_time_basis="bar_close",
                source_description=baseline["meta"]["source_description"],
            )
            adapter.write_outputs(result, out / "result.json")
            with redirect_stdout(io.StringIO()):
                audit.verify(dest / "request.json", CANDLES, out)
            audit_info = read(out / "audit.json")
            assert audit_info["status"] == "pass" and audit_info["equity_points_checked"] == 6095
            assert audit_info["result_sha256"] == digest(out / "result.json")
            verified = read(out / "result.json")
            renderer.validate_result(verified)
            record = describe(verified, tag, limit, out, baseline)
            print(
                tag,
                limit,
                *[
                    round(record[k], 4)
                    for k in (
                        "closed",
                        "rate",
                        "net",
                        "dd",
                        "filtered",
                        "removed",
                        "added",
                        "exbest",
                        "over400",
                        "wide",
                        "worstgross",
                    )
                ],
                flush=True,
            )
            scores.append(record)
    save(ROOT / "scores.json", [r for r in scores if r["limit"] not in (14, 16)])
    save(ROOT / "sensitivity.json", [r for r in scores if r["limit"] in (14, 16)])


if __name__ == "__main__":
    main()
