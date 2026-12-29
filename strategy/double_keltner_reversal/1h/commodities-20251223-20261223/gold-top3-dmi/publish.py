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
        report.append(
            [label(r), *[r[k] for k in cols], *[round(r[k] - ref[k], 9) for k in ("net", "rate", "dd")]]
        )
        page = ROOT / r["review"]
        assert page.exists() and digest(page) == read(page.parent / "review.manifest.json")["artifact_sha256"]
        assert not read(page.parent / "backtest-report.finalize.json")["update"]["noticeRequired"]
        assert read(page.parent / "backtest-report.finalize-summary.json")["ok"]
        if r["limit"] is None:
            continue
        result = read(page.parents[1] / "result.json")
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
        assert {k[:2] for k in old.keys() - new.keys()} == filtered.keys()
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
    text = f"""# 黄金双肯特纳逆势 · 加入 DMI 后的表现 {{#xau-dmi}}

**70 / 3 / 4 加 DMI14，反向 DI 领先最多 15 点，期末净赚 437.95 USDT**。与原版相比多赚 246.19 USDT，净胜率从 48.57% 升至 50.57%，最大回撤从 5.73% 降至 4.94%。

- 默认上限为 15 点时，三组净盈亏均改善，最大回撤均下降。90 / 2 / 3 的胜率下降了 0.91 个百分点。
- 在额外测试的阈值中，90 / 2 / 3 搭配 10 点上限的净胜率最高，达到 52.27%，期末净赚 352.67 USDT。

@answer scope="币安 XAUUSDT 永续 · 1 小时 · 2025-12-23 至 2026-12-23"
@meta locale=zh-CN style=clean
@source bars title="币安黄金永续月度行情" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/XAUUSDT/1h/

## 原策略和 DMI 版本逐组对照 {{#comparison span=12}}

{comparison}

金额单位为 USDT。胜率只计算扣费后盈利的已平仓交易。期末净盈亏计入未平仓的浮动盈亏和已付开仓费。回撤按每小时收盘权益计算。

70 / 3 / 4 加 DMI 后平仓净赚 440.16 USDT。期末一单在仓，计入浮动盈亏和开仓费后，账户权益为 10,437.95 USDT。

## 哪些交易发生了变化？ {{#effect span=12}}

{delta}

70 / 3 / 4 过滤了原来的 9 笔盈利单和 12 笔亏损单，合计避开 268.34 USDT 净亏损。空仓后又出现 3 笔原策略没做的交易，2 赢 1 亏，合计亏损 22.15 USDT。

90 / 2 / 3 过滤掉的 9 笔原交易合计盈利 5.74 USDT。新增的 1 笔交易净赚 37.49 USDT，带来这组收益的改善。金额按原始精度计算后再展示。

## 一笔空单贡献了多少？ {{#major span=12}}

三组都保留了北京时间 2026 年 1 月 30 日 00:00 的空单。这一笔净赚 317.17 USDT，按交易方向计算的 DI 差为 +30.06，ADX14 为 49.47。在 70 / 3 / 4 的新版账单中是第 14 笔。

从期末净额直接扣除这笔盈利，三组中只有 70 / 3 / 4 仍有正收益。这里衡量的是利润集中度，没有假设跳过这笔交易后会出现哪些新信号。

## 反向 DI 允许领先多少？ {{#limits span=12}}

下表每格依次列出期末净盈亏和净胜率。上限越低，入场限制越严格。所有组合都从第一根正式 K 线开始逐根重算。

{sweep}

70 / 3 / 4 的上限从 15 调到 10 或 20 点，期末净盈亏分别降至 +272.19 和 +230.84 USDT。同一段行情既用来选出原版前三名，又用于比较各个阈值，尚未经过样本外验证。

## 入场条件和资金设置 {{#method span=12}}

- 采用上次 28 组中按期末净盈亏排在前三的通道参数。做多等收盘跌破外轨后，首根收涨且收回橙色下轨的关键 K，做空方向相反。止损取首次突破至关键 K 的极值，按扣费前 1∶1 止盈。
- 关键 K 收盘确认 Wilder DMI14。多单取 +DI 减 −DI，空单取 −DI 减 +DI。按默认值，差值必须大于或等于 −15。未通过则清除本轮信号，重新等待破轨。ADX14 仅用于展示。
- 北京时间 2025-12-23 08:00 起至 2026-12-23 08:00 止，结束边界不计入。使用原表 280 根预热和 8,760 根正式 K 线，行情来自币安归档和公开接口。[](source:bars)
- 各组本金 10,000 USDT，每笔固定保证金 400 USDT，10 倍杠杆，单边手续费 0.05%。关键 K 收盘价模拟成交，次根起检查止盈止损。同根双触且顺序不明时止损优先。未计资金费、额外滑点和强平。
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
