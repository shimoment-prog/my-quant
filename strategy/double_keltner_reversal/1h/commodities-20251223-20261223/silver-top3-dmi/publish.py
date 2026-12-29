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
        r["ex_two"] = r["net"] - sum(ranked[:2])
        assert abs(r["net"] - ranked[0] - r["exbest"]) < 1e-6
        for t in result["trades"]:
            distance = 100 * abs(t["stop"] - t["entry_price"]) / t["entry_price"]
            if distance >= 10 or (t["gross_pnl"] or 0) < -400:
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
    write_csv("risk.csv", risks)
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
    focus = [byid["40-3-4", i] for i in (10, 15, 20, 25, 30)]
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
    text = f"""# 白银双肯特纳逆势 · DMI 过滤效果 {{#xag-dmi}}

**15 组中有 4 组盈利，全部来自 40 / 3 / 4。** 反向 DI 领先上限设为 10 点时，期末净赚 763.76 USDT，净胜率 80%，但仅平仓 10 笔。

- 默认 15 点上限下，40 / 3 / 4 从亏损 198.88 USDT 转为盈利 664.24 USDT，最大回撤从 6.81% 降至 3.92%。
- 70 / 2 / 3 和 80 / 2 / 3 在五档阈值下均亏损。每个版本都有 3 笔交易的毛亏损超过 400 USDT。

@answer scope="币安 XAGUSDT 永续 · 1 小时 · 2026-01-19 至 2026-12-23"
@meta locale=zh-CN style=clean
@source bars title="币安白银永续月度 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/XAGUSDT/1h/

## 默认 DMI14 与原版对照 {{#comparison span=12}}

{comparison}

金额以 USDT 计。胜率只统计已平仓单，赢亏按扣费后的净额划分。期末净额包括已平仓净盈亏、未平仓浮盈亏和已付开仓费。最大回撤按每小时收盘权益计算。

## 不同 DI 上限下的净盈亏和胜率 {{#limits span=12}}

每格依次列出期末净盈亏和净胜率。上限越低，对逆势进场的限制越严格。

{sweep}

## 40 / 3 / 4 的盈利集中在哪几笔？ {{#concentration span=12}}

{check}

这五组期末各有一笔持仓，计入浮盈并扣除开仓费后，期末净额比平仓净额高 15.34 USDT。最后一列直接扣除两笔最大盈利，用来观察利润集中程度，没有重新模拟跳过这些交易的后续信号。

- 10 点上限下，8 赢 2 亏。3 月 23 日和 11 月 26 日的两笔多单分别净赚 356.59 和 160.16 USDT，扣除两笔后仍有 247.01 USDT 盈利。样本量很小。
- 15 点上限下，21 赢 18 亏。3 月 23 日和 2 月 2 日的两笔多单合计净赚 673.64 USDT。扣除两笔后期末亏损 9.40 USDT。
- 20 点上限下，平仓 65 笔，净胜率同为 53.85%。放宽到 25 点后期末亏损 319.72 USDT，结果对过滤阈值敏感。

## 为什么加入 DMI 后结果会变？ {{#effect span=12}}

{delta}

40 / 3 / 4 采用 15 点上限后，原策略中的 61 笔没有开仓，其中 30 笔盈利、31 笔亏损，合计净亏损 863.12 USDT。原版与新版保留同一笔期末持仓，因此期末权益也提高 863.12 USDT。

过滤后空仓时间变长，额外出现了 3 个未通过的入场候选。这样共拒绝 64 个候选，对应原版少做 61 笔。70 / 2 / 3 和 80 / 2 / 3 则错过了合计净盈利的交易。

## 每单 400 USDT 保证金的风险 {{#risk span=12}}

下表采用默认 15 点上限。金额以 USDT 计，亏损列为绝对值。

{risk}

40 / 3 / 4 原版第 6 笔多单在北京时间 2 月 1 日 03:00 进场，毛亏损 411.57 USDT，扣费后亏损 415.37 USDT。关键 K 的下跌 DI 领先 30.23 点，五档阈值均过滤掉了这笔交易。

在本次模拟中，40 / 3 / 4 的五个 DMI 版本都没有单笔毛亏超过 400 USDT 的记录。强平还取决于标记价、维持保证金和账户模式，不能仅用历史止损距离判断是否安全。

## 回测设置 {{#method span=12}}

- 先从原始 28 组中按期末净盈亏选前三组，再分别测试 10、15、20、25、30 点五个上限。同一段历史同时用于选参与评估，尚未用新样本验证。
- 本次沿用币安 1 小时合约成交 K 线。首根为北京时间 2026-01-07 18:00，预热 280 根后，从 2026-01-19 10:00 到 2026-12-23 08:00 共 8,110 根正式 K 线，结束边界不计入。合约历史不足一年。[](source:bars)
- 收盘破蓝轨后，等待首根满足方向且回到橙轨内侧的关键 K。采用 Wilder DMI14，多单取 +DI 减 −DI，空单取 −DI 减 +DI。默认要求方向差至少为 −15，未通过则重新等待破轨。ADX14 仅展示。
- 每组本金 10,000 USDT，每笔固定保证金 400 USDT，10 倍杠杆，单边手续费 0.05%。关键 K 收盘进场，以首次突破到关键 K 的极值止损，按扣费前 1∶1 止盈。下一根起检查退出，同根双触且顺序不明时先止损。未计资金费、额外滑点和强平。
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
