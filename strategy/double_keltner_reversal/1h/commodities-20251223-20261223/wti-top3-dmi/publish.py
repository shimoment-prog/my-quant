"""Compare the same set of hourly signals with and without the DMI gate."""

from pathlib import Path
import csv
import json
import subprocess
from backtest import ROOT, read, digest, tradeset, beijing, write_csv

rows = read(ROOT / "scores.json")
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
    for r in rows:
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
        assert removed.keys() <= filtered.keys()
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
            info = filtered[k[:2]] if remove else t
            diffs.append(
                [
                    r["case"],
                    "被过滤" if remove else "新增",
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
            "过滤原单",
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
    focus = [byid["30-3-4", i] for i in (10, 15, 20, 25, 30)]
    check = table(
        [
            "反向 DI 上限",
            "赢 / 亏",
            "平仓净额",
            "期末净额",
            "最大回撤",
            "最长连赢 / 连亏",
            "扣除最大两笔盈利后",
        ],
        [
            [
                label(r),
                f"{r['wins']} / {r['losses']}",
                f"{r['settled']:+.2f}",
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
    keytrades = list(csv.reader((ROOT / "changes-di15.csv").open(encoding="utf-8-sig")))[1:]
    missed = sorted(
        [x for x in keytrades if x[0] == "30 / 3 / 4" and x[1] == "被过滤"], key=lambda x: -float(x[11])
    )
    assert len(missed) == 37 and len([x for x in missed if float(x[11]) > 0]) == 21
    miss_table = table(
        ["原版交易", "进场时间（北京时间）", "方向", "反向 DI 领先", "净盈利", "25 点上限下是否成交"],
        [
            [
                f"第 {x[2]} 笔",
                x[5],
                x[4],
                f"{-float(x[6]):.2f}",
                f"{float(x[11]):+.2f}",
                "成交" if float(x[6]) >= -25 else "未成交",
            ]
            for x in missed[:3]
        ],
    )
    assert sum(r["net"] > 0 for r in rows if r["limit"]) == 10
    assert not any(r["wide"] or r["over400"] or r["opened"] for r in rows)
    text = f"""# WTI 原油 · 双肯特纳逆势与 DMI {{#wti-dmi}}

**15 组中有 10 组盈利，全部低于各自的原版。** 加入 DMI 后的净额第一是 30 / 3 / 4、反向 DI 领先上限 25 点，净赚 497.52 USDT，比原版少赚 301.22 USDT。

- 默认 15 点上限把三组都从盈利变为亏损。原版 30 / 3 / 4 中盈利最大的三笔均被挡住。
- 最高胜率为 100%，出现在 30 / 3 / 4 的 10 点组，但只有 2 笔平仓。相比之下，同一通道的原版平仓 47 笔，净赚 798.74 USDT。

@answer scope="币安 CLUSDT 永续 · 1 小时 · 2026-04-13 至 2026-12-23"
@meta locale=zh-CN style=clean
@source bars title="币安 WTI 原油永续月度行情" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/CLUSDT/1h/

## 各组净利润最高的 DMI 上限 {{#best span=12}}

{best}

金额单位为 USDT。全部 18 次回测期末均为空仓，期末净盈亏与扣除手续费后的已平仓净盈亏一致。最大回撤按每根小时 K 线的收盘权益计算。

## 加入默认过滤条件后的变化 {{#comparison span=12}}

{comparison}

## 15 点上限过滤了哪些交易？ {{#effect span=12}}

{delta}

30 / 3 / 4 原版中的 37 笔未成交，其中 21 笔盈利、16 笔亏损，合计净赚 935.28 USDT。过滤后只剩 10 笔，合计净亏 136.54 USDT。下表列出原版中被过滤的三笔最大盈利单。

{miss_table}

三笔合计盈利 {sum(float(x[11]) for x in missed[:3]):.2f} USDT。以 5 月 6 日的多单为例，关键 K 已收涨并重新站上橙色下轨，但下跌方向的 DI 仍领先 22.75 点。15 点上限拒绝了该信号，25 点上限允许进场。

该策略逐根重算。过滤掉原交易后，策略可能在新的空仓时段找到其他信号。例如，30 / 3 / 4 的 15 点组共拒绝 40 个候选，其中 3 个只在过滤后的空仓时段出现。

## 反向 DI 上限对照 {{#limits span=12}}

每格从左至右分别为净盈亏和净胜率。净胜率按扣费后盈利笔数除以已平仓笔数计算。

{sweep}

## 30 / 3 / 4 的胜率和盈利是否同步？ {{#focus span=12}}

{check}

将原版与 25 点组相比，胜率从 53.19% 升至 56.41%，回撤从 4.59% 升至 4.68%。原版扣除最大的两笔盈利后仍赚 265.79 USDT，25 点组为 114.06 USDT。这里直接从净额扣除两笔盈利，用于查看收益集中度。

25 点组的多单净赚 610.09 USDT，空单净亏 112.57 USDT。原版的多单和空单分别净赚 680.55 和 118.19 USDT。

## 止损与保证金 {{#risk span=12}}

下表为默认 15 点组，亏损按绝对值列示。

{risk}

所有版本都没有单笔毛亏损超过 400 USDT 的记录。最远的计划止损距离为入场价的 {max(r["maxstop"] for r in rows):.2f}%。本次未模拟币安强平，实际风险还会受标记价、维持保证金及账户模式影响。

## 回测设置 {{#method span=12}}

- 币安 CLUSDT 的首根小时 K 线为北京时间 2026-04-01 17:00。预热 280 根后，从 2026-04-13 09:00 起至 2026-12-23 08:00 止，共 6,095 根正式 K 线，结束边界不计入。合约历史不足一年。[](source:bars)
- 根据上次 28 组的期末净盈亏选出前三组。每组分别测试 10、15、20、25、30 点。选参和评估使用同一段行情，尚未用新样本验证。
- 收盘越过外轨后，等首根符合方向且收回内轨的关键 K。按 Wilder DMI14 计算，多单取 +DI 减 −DI，空单取 −DI 减 +DI。方向差必须大于等于所设上限的负值。未通过时清除信号，重新等破轨。ADX14 只用于展示。
- 每组本金 10,000 USDT，每笔固定保证金 400 USDT，杠杆 10 倍，单边手续费 0.05%。关键 K 收盘进场，止损取第一次突破到关键 K 的极值，按扣费前 1∶1 止盈。下一根开始检查退出，同根双触且先后不明时优先止损。未计资金费、额外滑点及强平。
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
