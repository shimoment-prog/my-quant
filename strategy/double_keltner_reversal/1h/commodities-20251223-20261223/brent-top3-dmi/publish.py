"""Compare the same set of hourly signals with and without the DMI gate."""

from pathlib import Path
import csv
import json
import subprocess
from backtest import ROOT, read, digest, tradeset, beijing, write_csv

rows = read(ROOT / "scores.json")
extra = read(ROOT / "sensitivity.json")
main = [r for r in rows if r["limit"] == 15]
base = {r["tag"]: r for r in rows if r["limit"] is None}
byid = {(r["tag"], r["limit"]): r for r in rows}
assert len(rows) == 18 and len(main) == 3


def label(r):
    return "原策略" if r["limit"] is None else f"≤ {r['limit']}"


def export():
    cols = {
        "case": "周期 / 橙 / 蓝",
        "closed": "平仓",
        "wins": "净赢",
        "losses": "净亏",
        "opened": "期末在仓",
        "rate": "净胜率%",
        "net": "期末净盈亏",
        "dd": "最大回撤%",
        "roi": "收益率%",
        "settled": "平仓净盈亏",
        "gross": "平仓毛盈亏",
        "fees": "手续费",
        "long": "平仓多单净盈亏",
        "short": "平仓空单净盈亏",
        "wstreak": "最长连赢",
        "lstreak": "最长连亏",
        "filtered": "过滤候选数",
        "double": "同K双触数",
        "worstgross": "最大毛亏损 USDT",
        "over400": "单笔毛亏损超过400笔数",
        "wide": "止损距离达到10%笔数",
        "maxstop": "最远止损距离%",
        "ex_two": "剔除最大两笔盈利后的期末净额",
        "best_pnl": "最大单笔盈利",
        "exbest": "扣除最大盈利单后净额",
        "review": "复盘页面",
        "ledger": "明细文件",
    }
    report = [
        [
            "反向 DI 领先上限",
            *cols.values(),
            "期末净盈亏变化",
            "净胜率变化（百分点）",
            "最大回撤变化（百分点）",
        ]
    ]
    ledger = []
    full = []
    risks = [
        [
            "通道参数",
            "反向 DI 上限",
            "交易编号",
            "方向",
            "进场时间（北京时间）",
            "进场价",
            "止损价",
            "止损距离%",
            "毛盈亏",
            "净盈亏",
            "毛亏损超过400",
            "DI 差",
            "ADX14",
        ]
    ]
    blocked = [
        [
            "通道参数",
            "候选进场时间（北京时间）",
            "方向",
            "DI 差",
            "ADX14",
            "原版有无同时间同方向交易",
            "原版交易编号",
            "原版净盈亏",
        ]
    ]
    diffs = [
        [
            "周期 / 橙 / 蓝",
            "变化",
            "原交易编号",
            "新交易编号",
            "方向",
            "进场时间（北京时间）",
            "DI 差（按交易方向）",
            "ADX14",
            "进场价",
            "止损",
            "止盈",
            "净盈亏",
            "相对原策略的净贡献",
        ]
    ]
    for r in rows + extra:
        ref = base[r["tag"]]
        result = read((ROOT / r["review"]).parents[1] / "result.json")
        ranked = sorted((t["net_pnl"] for t in result["trades"] if t["status"] == "closed"), reverse=True)
        assert abs(r["ex_two"] - (r["net"] - sum(ranked[:2]))) < 1e-6
        assert abs(r["net"] - ranked[0] - r["exbest"]) < 1e-6
        for t in result["trades"]:
            distance = 100 * abs(t["stop"] - t["entry_price"]) / t["entry_price"]
            if t["gross_pnl"] < 0 and abs(-t["gross_pnl"] - r["worstgross"]) < 1e-8:
                risks.append(
                    [
                        r["case"],
                        label(r),
                        t["id"],
                        "多" if t["direction"] == "long" else "空",
                        beijing(t["entry_time"]),
                        t["entry_price"],
                        t["stop"],
                        round(distance, 6),
                        t["gross_pnl"],
                        t["net_pnl"],
                        "是" if (t["gross_pnl"] or 0) < -400 else "否",
                        t.get("di_gap", ""),
                        t.get("adx", ""),
                    ]
                )
        report.append(
            [label(r), *[r[k] for k in cols], *[round(r[k] - ref[k], 9) for k in ("net", "rate", "dd")]]
        )
        page = ROOT / r["review"]
        assert page.exists() and digest(page) == read(page.parent / "review.manifest.json")["artifact_sha256"]
        assert not read(page.parent / "backtest-report.finalize.json")["update"]["noticeRequired"]
        assert read(page.parent / "backtest-report.finalize-summary.json")["ok"]
        if r["limit"] is None:
            continue
        trades = result["trades"]
        with (ROOT / r["ledger"]).open(encoding="utf-8-sig") as stream:
            rd = csv.reader(stream)
            fields = next(rd)
            values = list(rd)
        assert len(values) == len(trades) == r["closed"] + r["opened"]
        for v, t in zip(values, trades):
            assert str(t["id"]) == v[0] and v[3] == f"{t['di_gap']:+.4f}" and v[4] == f"{t['adx']:.4f}"
            assert (
                abs(float(v[11]) - float(v[12]) - (t["net_pnl"] or 0)) < 1e-6
                if t["status"] == "closed"
                else v[10] == "Open"
            )
        if not full:
            full.append(["周期 / 橙 / 蓝", "反向 DI 上限", *fields])
        if r["limit"] not in (14, 16):
            full.extend([[r["case"], r["limit"], *v] for v in values])
        if r["limit"] != 15:
            continue
        if not ledger:
            ledger.append(["周期 / 橙 / 蓝", "反向 DI 上限", *fields])
        ledger.extend([[r["case"], 15, *v] for v in values])
        old = tradeset(read((ROOT / ref["review"]).parents[1] / "result.json"))
        new = tradeset(result)
        filtered = {
            (ev["time"] + 3600, ev["direction"]): ev
            for ev in result["signal_events"]
            if ev["event"] == "entry_filtered"
        }
        # Some candidates occur only because filtering earlier trades releases the position.
        removed = {k[:2]: old[k] for k in old.keys() - new.keys()}
        # An earlier DMI trade can occupy the portfolio when the original triggered.
        indicators = {
            line["id"]: {v["time"]: v["value"] for v in line["values"]}
            for line in result["indicators"]
            if line["id"] in ("dmi_plus", "dmi_minus", "adx")
        }
        timing = {}
        for key in removed.keys() - filtered.keys():
            missed = removed[key]
            at = missed["key_time"]
            active = next(t for t in trades if t["entry_time"] <= at < (t["exit_time"] or t["exit_bar_end"]))
            gap = (1 if key[1] == "long" else -1) * (indicators["dmi_plus"][at] - indicators["dmi_minus"][at])
            timing[key] = dict(di_gap=gap, adx=indicators["adx"][at], note=f"已有第 {active['id']} 笔持仓")
        assert len(filtered) == r["filtered"]
        for key, ev in sorted(filtered.items()):
            orig = removed.get(key, {})
            blocked.append(
                [
                    r["case"],
                    beijing(key[0]),
                    "多" if key[1] == "long" else "空",
                    ev["di_gap"],
                    ev["adx"],
                    "有" if orig else "无",
                    orig.get("id", ""),
                    orig.get("net_pnl", ""),
                ]
            )
        for k in sorted(old.keys() ^ new.keys()):
            remove = k in old
            t = old[k] if remove else new[k]
            info = (filtered.get(k[:2]) or timing[k[:2]]) if remove else t
            diffs.append(
                [
                    r["case"],
                    info.get("note", "被过滤") if remove else "新增",
                    t["id"] if remove else "",
                    "" if remove else t["id"],
                    "多" if t["direction"] == "long" else "空",
                    beijing(k[0]),
                    round(info["di_gap"], 6),
                    round(info["adx"], 6),
                    t["entry_price"],
                    t["stop"],
                    t["target"],
                    t["net_pnl"],
                    t["net_pnl"] * (-1 if remove else 1),
                ]
            )
        assert abs(sum(d[-1] for d in diffs[1:] if d[0] == r["case"]) - (r["net"] - ref["net"])) < 1e-6
    write_csv("summary.csv", report)
    write_csv("trades-all.csv", full)
    write_csv("rejected-di15.csv", blocked)
    write_csv("worst-loss.csv", risks)
    write_csv("trades-di15.csv", ledger)
    write_csv("changes-di15.csv", diffs)
    print("total orders, changed orders", len(ledger) - 1, len(diffs) - 1)


def table(head, body):
    return "\n".join(
        "| " + " | ".join(map(str, row)) + " |" for row in [head, ["---"] + ["---:"] * (len(head) - 1), *body]
    )


def explainer():
    comparison = table(
        [
            "通道参数与版本",
            "平仓",
            "净赢 / 净亏",
            "净胜率",
            "期末净盈亏",
            "最大回撤",
            "最长连赢 / 连亏",
            "期末持仓",
        ],
        [
            [
                r["case"] + (" · DI ≤ 15" if r["limit"] else " · 原版"),
                r["closed"],
                f"{r['wins']} / {r['losses']}",
                f"{r['rate']:.2f}%",
                f"{r['net']:+.2f}",
                f"{r['dd']:.2f}%",
                f"{r['wstreak']} / {r['lstreak']}",
                r["opened"],
            ]
            for r in rows
            if r["limit"] in [None, 15]
        ],
    )
    delta = table(
        [
            "通道参数",
            "少做原单",
            "原单净额",
            "新增交易",
            "新增净额",
            "期末净额变化",
            "扣除最大盈利单后的净额",
        ],
        [
            [
                r["case"],
                r["removed"],
                f"{r['removed_net']:+.2f}",
                r["added"],
                f"{r['added_net']:+.2f}",
                f"{r['net'] - base[r['tag']]['net']:+.2f}",
                f"{r['exbest']:+.2f}",
            ]
            for r in main
        ],
    )
    sweep = table(
        ["反向 DI 领先上限"] + [r["case"] for r in main],
        [
            [label(byid[main[0]["tag"], n])]
            + [f"{p['net']:+.2f} ｜ {p['rate']:.2f}%" for r in main for p in [byid[r["tag"], n]]]
            for n in [None, 10, 15, 20, 25, 30]
        ],
    )
    focus = [extra[0], byid["30-2.5-3.5", 15], extra[1]]
    check = table(
        [
            "反向 DI 上限",
            "赢 / 亏",
            "净胜率",
            "期末净额",
            "最大回撤",
            "最长连赢 / 连亏",
            "扣除最大两笔盈利后",
        ],
        [
            [
                label(r),
                f"{r['wins']} / {r['losses']}",
                f"{r['rate']:.2f}%",
                f"{r['net']:+.2f}",
                f"{r['dd']:.2f}%",
                f"{r['wstreak']} / {r['lstreak']}",
                f"{r['ex_two']:+.2f}",
            ]
            for r in focus
        ],
    )
    risk = table(
        ["通道组合", "止损距离 ≥ 10%", "单笔毛亏超过 400", "最大单笔毛亏损", "最大单笔净亏损"],
        [
            [r["case"], r["wide"], r["over400"], f"{r['worstgross']:.2f}", f"{r['worstnet']:.2f}"]
            for r in main
        ],
    )
    leaders = [
        max([r for r in rows if r["tag"] == tag and r["limit"]], key=lambda t: t["net"]) for tag in base
    ]
    best = table(
        ["通道参数", "反向 DI 上限", "平仓", "净胜率", "DMI 净额", "原版净额", "较原版变化", "最大回撤"],
        [
            [
                r["case"],
                label(r),
                r["closed"],
                f"{r['rate']:.2f}%",
                f"{r['net']:+.2f}",
                f"{base[r['tag']]['net']:+.2f}",
                f"{r['net'] - base[r['tag']]['net']:+.2f}",
                f"{r['dd']:.2f}%",
            ]
            for r in leaders
        ],
    )
    assert sum(x["net"] > 0 for x in rows if x["limit"]) == 12
    assert sum(x["net"] > base[x["tag"]]["net"] for x in rows if x["limit"]) == 3
    assert not any(r["wide"] or r["over400"] or r["opened"] for r in rows + extra)
    top = max(rows, key=lambda r: r["net"])
    assert top["tag"] == "30-2.5-3.5" and top["limit"] == 15
    sides = []
    for r in main:
        stats = read((ROOT / r["review"]).parents[1] / "result.json")["engine_summary"]
        a, b = stats["long"], stats["short"]
        sides.append(
            [
                r["case"],
                f"{a['winning_trades']} / {a['closed_trades']}",
                f"{a['net_pnl']:+.2f}",
                f"{b['winning_trades']} / {b['closed_trades']}",
                f"{b['net_pnl']:+.2f}",
                f"{r['ex_two']:+.2f}",
            ]
        )
    directions = table(
        ["通道参数", "多单赢 / 总笔数", "多单净额", "空单赢 / 总笔数", "空单净额", "扣除最大两笔盈利后"],
        sides,
    )
    text = f"""# 布伦特原油 · 双肯特纳逆势与 DMI {{#brent-dmi}}

**主测试中净利润最高的是 30 / 2.5 / 3.5、反向 DI 领先上限 15 点。** 平仓 17 笔，11 赢 6 亏，净赚 510.05 USDT，胜率 64.71%，最大回撤 2.05%。

- 主测试采用与 WTI 相同的 5 档阈值。15 组里有 12 组盈利，3 组超过各自原版。胜率最高的是同一通道的 10 点组，10 笔中赢了 7 笔。
- 在同一段行情上补测 14 和 16 点。16 点比 15 点多赚 10.47 USDT，最大回撤升至 3.14%。样本有限，排名还需要新数据验证。

@answer scope="币安 BZUSDT 永续 · 1 小时 · 2026-04-13 至 2026-12-23"
@meta locale=zh-CN style=clean
@source bars title="币安布伦特原油永续月度行情" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/BZUSDT/1h/

## 各通道在五档上限中表现最好的一组 {{#best span=12}}

{best}

金额单位为 USDT。排名按期末净盈亏计算。所有版本期末都已平仓，净额已扣除开仓和平仓手续费。净胜率等于净盈利笔数除以已平仓笔数，最大回撤按每根小时 K 线的收盘权益计算。

## 原策略与默认 15 点上限 {{#comparison span=12}}

{comparison}

三组的胜率都上升、最大回撤都下降。40 / 3 / 4 的净利润减少 17.82 USDT。30 / 2.5 / 3.5 的净利润增加 305.23 USDT，最大回撤从 6.98% 降至 2.05%。

## 所有通道和反向 DI 上限 {{#limits span=12}}

每格依次是期末净盈亏和净胜率。上限越低，允许进场时反向 DI 领先的幅度越小。

{sweep}

40 / 3 / 4 在五档上限下均盈利，但五组的净利润都低于原版。40 / 2.75 / 3.75 在 15 点时净赚 414.35 USDT，改为 10 或 20 点则都亏损。

## 利润来自哪些交易？ {{#direction span=12}}

以下三组都采用 15 点上限。最后一列将最大的两笔盈利直接从净利润中扣除，用来衡量利润集中度。

{directions}

30 / 2.5 / 3.5 的多单 8 笔中赢了 7 笔，贡献了约 97.64% 的净利润。盈利最多的两笔多单分别在北京时间 4 月 18 日 05:00 和 7 月 29 日 06:00 进场，合计净赚 305.71 USDT。扣除两笔后净额仍有 204.34 USDT。

## 上限只改一个点会怎样？ {{#nearby span=12}}

主测试第一名的最大盈利单在关键 K 收盘时下跌 DI 领先 14.83 点，接近 15 点上限。因此对同一个 30 / 2.5 / 3.5 通道单独补测了两档，未并入 15 组主排名。

{check}

- 收紧到 14 点，4 月 18 日净赚 191.44 USDT 的多单未能入场。4 月 20 日的下一笔止损也略有变化，净利润降至 318.16 USDT。
- 放宽到 16 点，多做了 3 笔，2 赢 1 亏，合计净赚 10.47 USDT。最大回撤增加约 1.09 个百分点。

## 哪些信号改变了账单？ {{#effect span=12}}

{delta}

30 / 2.5 / 3.5 采用 15 点上限后，原版少做 53 笔，其中 28 赢、25 亏，合计净亏 271.20 USDT。10 月 19 日 17:00 新增一笔盈利 34.03 USDT 的交易。两项合计令期末净额增加 305.23 USDT。

过滤后空仓时段会变化，原始交易数的变化与被拒绝的信号数可能不同。例如 40 / 2.75 / 3.75 在 10 月 13 日 01:00 没有开出原版第 54 笔空单，当时仍持有 10 月 9 日开出的空单。

## 逐笔风险 {{#risk span=12}}

下表为 15 点版本，亏损以绝对值显示。

{risk}

本次三组原版、15 组主测试与两组补测，均没有单笔毛亏损超过 400 USDT 的记录。最远的计划止损距离为入场价的 7.86%。回测未模拟交易所强平。

## 回测设置 {{#method span=12}}

- 币安 BZUSDT 的首根小时 K 线为北京时间 2026-04-01 17:00。预热 280 根后，从 2026-04-13 09:00 开始，至 2026-12-23 08:00 结束，结束边界不计入。共 6,095 根正式 K 线，合约历史不足一年。[](source:bars)
- 从原版 28 组中按期末净盈亏选前三组，再分别测试 10、15、20、25、30 点。选参、评估及相邻阈值补测共用同一段历史。
- 收盘破外轨后，等第一根方向符合且收回内轨的关键 K。以 Wilder DMI14 计算，多单取 +DI 减 −DI，空单取 −DI 减 +DI，若上限为 15 点，方向差须大于或等于 −15。未通过则重新等待破轨。ADX14 仅展示。
- 每组独立本金 10,000 USDT，每笔固定保证金 400 USDT，10 倍杠杆，单边手续费 0.05%。关键 K 收盘价进场，止损取首次突破到关键 K 的极值，止盈以扣费前 1∶1 设定。下一根起检查退出，同根双触顺序不明时止损优先。未计资金费、额外滑点及强平。
"""
    (ROOT / "candidate.archify.md").write_text(text)
    out = subprocess.run(
        [
            "node",
            str(Path.home() / ".agents/skills/archify/bin/archify.mjs"),
            "finalize",
            "explainer",
            "candidate.archify.md",
            "report.html",
            "--json",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    receipt = json.loads(out.stdout)
    print(receipt["ok"], receipt.get("diagnostics"))
    assert receipt["ok"] and not read(ROOT / "report.finalize.json")["update"]["noticeRequired"]


if __name__ == "__main__":
    export()
    explainer()
