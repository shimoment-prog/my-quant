"""Cross-check results and compute matched-window portfolio metrics."""

import csv
import math
import hashlib
from statistics import median
from itertools import chain
from markets import HERE, BJ, SYMBOLS, END, HOUR, stamp, save
from run import read
from build_review import longest_streaks

grid = {f"{p}-{a}-{b}" for p in range(30, 100, 10) for a, b in [(2, 3), (2.5, 3.5), (2.75, 3.75), (3, 4)]}
modes = read(HERE / "mapping.json")
labels = {"available": "各自可用区间", "prior": "原预热长度", "common": "共同区间"}


def amount(v):
    return f"{v:+,.2f}"


def date(t):
    return stamp(t, BJ).strftime("%Y-%m-%d %H:%M")


def near(a, b):
    assert math.isclose(a, b, abs_tol=1e-6, rel_tol=1e-10), (a, b)


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def to_csv(fname, heads, rows, excel=True):
    with (HERE / fname).open("w", encoding="utf-8-sig" if excel else "utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(heads)
        w.writerows(rows)


def ordered(rows):
    return sorted(rows, key=lambda x: (x["net"], x["rate"]), reverse=True)


def ratebest(rows):
    return max(rows, key=lambda x: (x["rate"], x["net"]))


def collect(folder):
    path = HERE / "symbols" / folder
    coverage = read(path / "data/coverage.json")
    assert coverage["backtest_end_exclusive_ms"] == END
    assert not any(coverage[k] for k in ("missing", "duplicate", "invalid_ohlcv"))
    start = coverage["backtest_start_inclusive_ms"]
    warmup = coverage["warmup_rows"]
    bars = (END - start) // HOUR
    assert bars == coverage["backtest_rows"]
    sy = coverage["symbol"]
    rank = read(path / "ranking.json")
    assert len(rank) == 28 and {r["case"] for r in rank} == grid
    res = []
    curves = {}
    for row in rank:
        case = row["case"]
        base = path / "cases" / case / "results"
        audit = read(base / "audit.json")
        assert audit["status"] == "pass" and audit["data_sha256"] == coverage["csv_sha256"]
        assert (
            sha(base / "result.json") == audit["result_sha256"]
            and sha(base.parent / "request.json") == audit["request_sha256"]
        )
        payload = read(base / "result.json")
        assert payload["meta"]["start_time"] * 1000 == start and payload["meta"]["end_time"] * 1000 == END
        assert "dmi_length" not in payload["meta"]["parameters"]
        trades = payload["trades"]
        assert all(c["pass"] for t in trades for c in t["checks"])
        closed = [r for r in trades if r["status"] == "closed"]
        opened = [r for r in trades if r["status"] == "open"]
        wins = sum(r["net_pnl"] > 0 for r in closed)
        losses = sum(r["net_pnl"] < 0 for r in closed)
        assert len(closed) == row["closed_trades"] == audit["closed_trades_checked"]
        assert len(opened) == row["open_trades"] == audit["open_trades_checked"]
        assert wins == row["winning_trades"] and losses == row["losing_trades"]
        near(row["win_rate_percent"], wins * 100 / len(closed))
        fees = sum(t["fees"] for t in trades)
        near(fees, row["fees_paid"])
        near(sum(t["net_pnl"] for t in closed), row["closed_net_pnl"])
        near(
            sum(t["gross_pnl"] for t in closed) + payload["engine_summary"]["unrealized_pnl"] - fees,
            row["net_mark_to_market"],
        )
        near(row["final_equity"] - 10000, row["net_mark_to_market"])
        streaks = longest_streaks(trades)
        eq = payload["equity"]
        assert len(eq) == bars and all((i + 1) * HOUR + start == x["time"] * 1000 for i, x in enumerate(eq))
        curves[case] = [e["equity"] for e in eq]
        near(eq[-1]["equity"], row["final_equity"])
        assert not row["rejected_entries"]
        pre = base.relative_to(HERE).as_posix()
        res.append(
            dict(
                symbol=sy,
                asset=SYMBOLS[sy],
                name=case.replace("-", " / "),
                case=case,
                period=row["period"],
                inner=row["orange_multiplier"],
                outer=row["blue_multiplier"],
                start=date(start),
                end=date(END),
                warm=warmup,
                bars=bars,
                closed=len(closed),
                wins=wins,
                losses=losses,
                opened=len(opened),
                rate=row["win_rate_percent"],
                net=row["net_mark_to_market"],
                settled=row["closed_net_pnl"],
                gross=row["gross_pnl"],
                fees=round(fees, 9),
                equity=row["final_equity"],
                roi=row["return_percent"],
                dd=row["max_drawdown_percent_at_bar_close"],
                pf=row["profit_factor_net"],
                long=row["long_net"],
                short=row["short_net"],
                wstreak=len(streaks[1]),
                lstreak=len(streaks[-1]),
                double=row["ambiguous_trades"],
                risk=audit["stops_at_or_beyond_initial_margin_distance"],
                over=audit["realized_gross_loss_exceeds_margin_count"],
                maxstop=audit["max_stop_distance_percent"],
                maxloss=audit["max_net_loss"],
                review=pre + "/review/review.html",
                csv=pre + "/trade-ledger.csv",
                months=[round(m["equity"], 4) for m in payload["engine_summary"]["monthly"]],
            )
        )
    return ordered(res), curves


def portfolio(data, curves, mode, assets):
    result = []
    initial = len(assets) * 10000
    for k in sorted(grid):
        rows = [next(r for r in data[mode][s] if r["case"] == k) for s in assets]
        assert len({r["start"] for r in rows}) == 1
        total = {
            key: sum(r[key] for r in rows)
            for key in (
                "net",
                "gross",
                "fees",
                "settled",
                "closed",
                "wins",
                "losses",
                "opened",
                "risk",
                "over",
                "double",
            )
        }
        peak = initial
        dd = 0
        for levels in zip(*(curves[modes[mode][s]][k] for s in assets)):
            eq = sum(levels)
            peak = max(peak, eq)
            dd = max(dd, 100 * (1 - eq / peak))
        near(total["net"], eq - initial)
        sample = rows[0]
        result.append(
            {
                **{
                    kk: sample[kk]
                    for kk in ("name", "case", "period", "inner", "outer", "start", "end", "bars", "warm")
                },
                **total,
                "roi": 100 * total["net"] / initial,
                "dd": dd,
                "equity": eq,
                "rate": total["wins"] * 100 / total["closed"],
                "pos": sum(r["net"] > 0 for r in rows),
                "parts": {r["symbol"]: r["net"] for r in rows},
            }
        )
    return ordered(result)


columns = {
    "asset": "品种",
    "symbol": "代码",
    "name": "周期 / 橙轨 / 蓝轨",
    "start": "起始时间（北京时间）",
    "end": "结束边界（北京时间）",
    "bars": "交易时段K线数",
    "warm": "预热K线数",
    "closed": "平仓笔数",
    "wins": "净赢",
    "losses": "净亏",
    "opened": "期末在仓",
    "rate": "净胜率%",
    "net": "期末净盈亏",
    "roi": "收益率%",
    "dd": "最大回撤%",
    "settled": "平仓净盈亏",
    "gross": "平仓毛盈亏",
    "fees": "全部手续费",
    "equity": "期末权益",
    "wstreak": "最长连赢",
    "lstreak": "最长连亏",
    "pf": "净利润因子",
    "long": "多单平仓净盈亏",
    "short": "空单平仓净盈亏",
    "double": "同K双触",
    "maxstop": "最大止损距离%",
    "risk": "止损距离达10%笔数",
    "over": "毛亏损超初始保证金笔数",
    "maxloss": "最大单笔净亏损",
    "review": "复盘页面",
    "csv": "账单",
}


def simple(v):
    return round(v, 9) if isinstance(v, float) else v


def write_trades(data):
    fields = None
    total = 0
    with (HERE / "all-trades.csv").open("w", encoding="utf-8-sig", newline="") as fout:
        out = csv.writer(fout)
        for rows in data.values():
            for r in rows:
                with (HERE / r["csv"]).open(encoding="utf-8-sig", newline="") as f:
                    rd = csv.reader(f)
                    heads = next(rd)
                    if fields is None:
                        fields = heads
                        out.writerow(["品种", "合约", "周期 / 橙轨 / 蓝轨"] + heads)
                    assert fields == heads
                    items = list(rd)
                    assert len(items) == r["closed"] + r["opened"]
                    out.writerows([[r["asset"], r["symbol"], r["name"]] + x for x in items])
                    total += len(items)
    return total


def main():
    raw = {}
    curves = {}
    for name in dict.fromkeys(chain.from_iterable(x.values() for x in modes.values())):
        raw[name], curves[name] = collect(name)
        print(name, "verified", len(raw[name]), flush=True)
    data = {m: {s: raw[name] for s, name in assets.items()} for m, assets in modes.items()}
    common = portfolio(data, curves, "common", list(SYMBOLS))
    oil = portfolio(data, curves, "available", ["CLUSDT", "BZUSDT"])
    for m, markets in data.items():
        to_csv(
            "all-cases.csv" if m == "available" else m + "-cases.csv",
            columns.values(),
            ([simple(r[k]) for k in columns] for rows in markets.values() for r in rows),
        )
        for symbol, rows in markets.items():
            x = rows[0]
            print(
                m,
                symbol,
                "net",
                x["case"],
                round(x["net"], 2),
                "streaks",
                x["wstreak"],
                x["lstreak"],
                "median",
                round(median(r["net"] for r in rows), 2),
                "rate",
                ratebest(rows)["case"],
                "positive",
                sum(r["net"] > 0 for r in rows),
            )
    for name, basket in [("ranking", common), ("oil", oil)]:
        cols = {k: v for k, v in columns.items() if k in basket[0]}
        syms = list(basket[0]["parts"])
        to_csv(
            name + ".csv",
            ["排名"] + list(cols.values()) + ["盈利品种数"] + [s + " 期末净盈亏" for s in syms],
            (
                [i] + [simple(r[k]) for k in cols] + [r["pos"]] + [simple(r["parts"][s]) for s in syms]
                for i, r in enumerate(basket, 1)
            ),
        )
        print(name, basket[0], ratebest(basket)["case"])
    n = write_trades(data["available"])
    print("ledger entries", n)
    save(
        HERE / "summary.json",
        dict(markets=SYMBOLS, modes=labels, series=data, common=common, oil=oil, entries=n),
    )


if __name__ == "__main__":
    main()
