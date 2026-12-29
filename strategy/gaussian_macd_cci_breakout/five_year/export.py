"""Export consolidated trade ledgers plus yearly and whole-account figures."""

import csv
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent / "results"


def dump(name, rows):
    with (OUT / name).open("w", newline="", encoding="utf-8-sig") as out:
        csv.writer(out).writerows(rows)


def export(cases):
    head = "组号 K线 周期 极点 目标R 顺向DI最低 ADX严格下限 止损距离下限% 止损距离严格上限%".split()
    fields = "trades wins losses open_trades win_rate_pct net final_equity max_drawdown_pct win_streak loss_streak profit_factor net_pnl gross_pnl fees funding_paid_net min_equity".split()
    names = "平仓 赢 亏 未平 净胜率% 权益净变动 期末权益 最大回撤% 最大连赢 最大连亏 利润因子 已平净盈亏 已平毛盈亏 已平手续费 已平净付资金费 最低权益".split()
    annual = [
        head + "策略 开始 截止不含 初始权益 末期权益 权益净变动 期间最大回撤% 平仓 赢 亏 净胜率%".split()
    ]
    summary = [
        head
        + names
        + "前四年净额 最后一年净额 上轮独立一年净额 仅首单净额 加码增量 多单已平净额 空单已平净额 双触发 仍未判明 复盘".split()
    ]
    for row in cases:
        uid, c, m = row["id"], row["config"], row["main"]
        tag = [uid] + [
            c[k]
            for k in "interval gaussian_period gaussian_poles reward_risk di_min adx_min min_stop_pct max_stop_pct".split()
        ]
        summary.append(
            tag
            + [m[k] for k in fields]
            + [
                m["early"]["net"],
                m["years"][-1]["net"],
                row["previous"]["final_equity"] - 10000,
                row["base"]["net"],
                m["net"] - row["base"]["net"],
                m["by_side"]["long"]["net_pnl"],
                m["by_side"]["short"]["net_pnl"],
                len(m["dual_touch_bars"]),
                len(m["unresolved"]),
                f"cases/{uid}/results/review/review.html",
            ]
        )
        for strategy in ["main", "base"]:
            r = row[strategy]
            for y in r["years"]:
                annual.append(
                    tag
                    + [r["name"]]
                    + [y[k] for k in "begin end initial final net dd trades wins losses win_rate_pct".split()]
                )
    dump("summary.csv", summary)
    dump("annual.csv", annual)
    for key, filename in [("main", "trade-ledger.csv"), ("base", "trade-ledger-base.csv")]:
        alltrades = []
        for row in cases:
            uid = row["id"]
            root = OUT / "cases" / uid / "results/review"
            assert (root / "review.html").stat().st_size > 100000
            with (root / filename).open(encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                header = next(reader)
                if not alltrades:
                    alltrades.append(["组号", "参数组合", *header])
                assert header == alltrades[0][2:]
                lines = list(reader)
                assert len(lines) == row[key]["trades"] + row[key]["open_trades"]
                index = header.index("净盈亏 USDT")
                total = sum(float(r[index]) for r in lines if r[index])
                assert abs(total - row[key]["net_pnl"]) < 0.0001
                alltrades.extend([[uid, row["source"], *r] for r in lines])
        dump(filename, alltrades)
        print(filename, len(alltrades) - 1)


if __name__ == "__main__":
    export(json.loads((OUT / "details.json").read_text()))
