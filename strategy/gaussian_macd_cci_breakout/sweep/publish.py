"""Build audited result summaries and a standalone Archify research note."""

import csv
import json
import statistics
import subprocess
from pathlib import Path

OUT = Path(__file__).resolve().parent / "results"
rows = json.loads((OUT / "raw.json").read_text())
main = [x for x in rows if x["main"]]
cases = json.loads((OUT / "details.json").read_text())
keys = "interval period poles rr di adx stop".split()
lookup = {tuple(x[k] for k in keys): x for x in rows}
byid = {x["id"]: x for x in rows}
levels = {k: sorted({x[k] for x in main}) for k in keys}
assert len(rows) == len(lookup) == 6912 and len(main) == 2916
assert len(cases) == 15


def dump(fn, body):
    with (OUT / fn).open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(body)


def close_rows(r):
    p = [r[k] for k in keys]
    for i, k in enumerate(keys[1:], 1):
        for step in [-1, 1]:
            col = levels[k]
            j = col.index(r[k]) + step
            if 0 <= j < len(col):
                yield lookup[tuple(p[:i] + [col[j]] + p[i + 1 :])]


def enrich():
    for r in main:
        neighbors = list(close_rows(r))
        for prefix in ["", "cap8_"]:
            r[prefix + "near"] = sum(t[prefix + "net"] > 0 for t in neighbors)
            r["adjacent"] = len(neighbors)
            r[prefix + "median"] = statistics.median(t[prefix + "net"] for t in neighbors)
            for k in ["di", "adx", "stop"]:
                without = lookup[tuple(0 if field == k else r[field] for field in keys)]
                r[prefix + "minus_" + k] = r[prefix + "net"] - without[prefix + "net"]
    for r in rows:
        r["cap8_increment"] = r["cap8_net"] - r["cap8_base_net"]
    for x in cases:
        r = byid[x["source"]]
        p = "cap8_" if x["cap"] else ""
        folder = OUT / "cases" / x["id"] / "results" / "review"
        for f in ["review.html", "trade-ledger.csv", "trade-ledger-base.csv"]:
            assert (folder / f).is_file()
        assert json.loads((folder / "backtest-report.finalize-summary.json").read_text())["ok"]
        assert not json.loads((folder / "backtest-report.finalize.json").read_text())["update"][
            "noticeRequired"
        ]
        for k, stem in [("main", ""), ("base", "base_"), ("train", "train_"), ("test", "test_")]:
            assert abs(x[k]["final_equity"] - 10000 - r[p + stem + "net"]) < 0.00001
        r[p + "review"] = x["id"]
        r[p + "tag"] = x["tag"]
        r[p + "mw"] = x["main"]["win_streak"]
        r[p + "ml"] = x["main"]["loss_streak"]


def export():
    labels = dict(
        zip(
            "id main interval period poles rr di adx stop n wins rate net settled opened dd maxstop wide over adds addwins addnet long pf fees funding gross dual ambig mw ml ex2 stress q1 q2 q3 q4 increment near adjacent median minus_di minus_adx minus_stop tag review".split(),
            "组合 主测试 K线 高斯周期 极点 盈亏比 顺向DI下限 ADX严格下限 最小止损% 平仓 盈利笔数 净胜率% 期末净额 已平净额 持仓 最大回撤% 最远止损% 止损距离至少10%笔数 毛亏超过400笔数 加码已平 加码赢 加码净额 多单已平净额 利润因子 已平手续费 已平净付资金费 已平毛额 双触发 未判明 最长连胜 最长连亏 去两笔最大盈利 单边另扣3bp 第1段 第2段 第3段 第4段 较仅首单 相邻盈利数 相邻总数 相邻净额中位数 引入DI增量 引入ADX增量 引入止损下限增量 备注 复盘ID".split(),
        )
    )
    for pref, desc in [("base_", "仅首单"), ("train_", "前9个月"), ("test_", "后3个月")]:
        for k in ["n", "wins", "rate", "net", "dd", "settled", "opened"]:
            labels[pref + k] = desc + labels[k]
    for k in list(labels):
        if "cap8_" + k in main[0]:
            labels["cap8_" + k] = "止损小于8%_" + labels[k]
    for i in (7, 9, 10):
        for k in ("net", "n", "wins", "rate", "dd", "opened", "over", "maxstop"):
            labels[f"cap{i}_" + k] = f"止损小于{i}%_" + labels[k]

    def csvval(r, k):
        v = r.get(k)
        if k in ("di", "adx", "stop") and not v:
            return "关闭"
        return round(v, 7) if isinstance(v, float) else v

    for fn, batch in [("main.csv", main), ("controls.csv", [r for r in rows if not r["main"]])]:
        dump(
            fn,
            [list(labels.values())]
            + [[csvval(r, k) for k in labels] for r in sorted(batch, key=lambda x: -x["net"])],
        )
    table = [
        [
            "组别",
            "K线",
            "周期",
            "极点",
            "R",
            "顺向DI下限",
            "ADX严格下限",
            "止损下限%",
            "止损严格上限%",
            "平仓",
            "赢",
            "胜率%",
            "净额",
            "已平仓净额",
            "回撤%",
            "前9个月净额",
            "后3个月净额",
            "仅首单净额",
            "加码账户增量",
            "连赢",
            "连亏",
            "逐笔复盘",
        ]
    ]
    for t in cases:
        r = byid[t["source"]]
        x = t["main"]
        table.append(
            [
                t["tag"],
                *[r[k] for k in keys],
                t["cap"] or "不限",
                x["trades"],
                x["wins"],
                x["win_rate_pct"],
                x["final_equity"] - 10000,
                x["net_pnl"],
                x["max_drawdown_pct"],
                t["train"]["final_equity"] - 10000,
                t["test"]["final_equity"] - 10000,
                t["base"]["final_equity"] - 10000,
                x["final_equity"] - t["base"]["final_equity"],
                x["win_streak"],
                x["loss_streak"],
                f"cases/{t['id']}/results/review/review.html",
            ]
        )
    dump("shortlist.csv", table)


def markdown(head, items):
    lines = [head, ["---"] * len(head)] + items
    return "\n".join("| " + " | ".join(map(str, line)) + " |" for line in lines)


def report():
    metrics = []
    for i, tag in [
        (7, "15m · 250 / 3"),
        (8, "30m · 144 / 4"),
        (10, "15m · 250 / 4"),
        (9, "15m · 200 / 4"),
        (11, "1h · 100 / 4"),
    ]:
        t = cases[i]
        r = byid[t["source"]]
        metrics.append(
            [
                tag,
                f"{r['net']:+.2f}",
                *[f"{r['cap' + str(j) + '_net']:+.2f}" for j in [7, 8, 9, 10]],
                f"{r['cap8_near']} / {r['adjacent']}",
            ]
        )
    factor = []
    for k, label in [
        ("period", "高斯周期"),
        ("poles", "极点数"),
        ("rr", "目标 R"),
        ("di", "DI 下限"),
        ("adx", "ADX 下限"),
        ("stop", "止损下限 %"),
    ]:
        for v in levels[k]:
            a = [x for x in main if x[k] == v]
            factor.append(
                [
                    f"{label} {v}",
                    len(a),
                    sum(x["net"] > 0 for x in a),
                    f"{statistics.median(x['net'] for x in a):+.2f}",
                    f"{statistics.median(x['rate'] for x in a):.2f}%",
                ]
            )
    params = markdown(["参数档位", "总组数", "盈利组数", "期末净额中位数", "净胜率中位数"], factor)
    bounds = markdown(
        ["周期与高斯参数", "不限上界", "小于 7%", "小于 8%", "小于 9%", "小于 10%", "8% 版相邻盈利数"],
        metrics,
    )
    dump("bars.csv", [["周期", "盈利组数"], ["15 分钟", 322], ["30 分钟", 343], ["1 小时", 114]])
    doc = f"""# ETH 顺势突破加码 · 盈利与胜率能否同时提升？ {{#eth-gaussian}}

**优先复核 15 分钟 250 周期 3 极和 30 分钟 144 周期 4 极。** 两组都设 1R 止盈、ADX14 > 30、止损距离至少 0.5%。顺向 DI 分别至少领先 15 点和 10 点。补测时再要求止损距离小于 8%，两组分别净赚 2,736.96 和 2,765.98 USDT。

- 2,916 组主测试中有 779 组盈利，86 组同时盈利且净胜率达到 55%。这 86 组中，全年平仓至少 100 笔且前后两段均盈利的有 39 组。
- 30 分钟主测试净利润最高组全年赚 2,601.08，末三个月单独运行却亏 544.00。直接按前九个月的净利润选前五，后面三个月五组都亏损。

@answer scope="币安 ETHUSDT 永续 · 北京时间 2025-12-22 至 2026-12-22 · 样本内研究"
@meta locale=zh-CN style=clean
@source bars title="币安 ETHUSDT 永续成交价 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/ETHUSDT/15m/
@source marks title="币安 ETHUSDT 永续标记价 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/markPriceKlines/ETHUSDT/15m/

## 原参数范围内的代表组合 {{#leaders span=12}}

每组依次列出高斯周期和极点、顺向 DI 最低领先点数、ADX 严格下限及最小止损距离。期末净额含未平仓仓位，胜率按已平仓净盈亏统计。金额单位均为 USDT。

| K 线与高斯参数 | 目标 | DI / ADX | 止损下限 | 平仓 | 净胜率 | 期末净额 | 最大回撤 | 后三个月 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 15m · 250 / 3 | 1R | 15 / 30 | 0.5% | 169 | 59.17% | +1,905.19 | 13.40% | +1,145.47 |
| 30m · 144 / 4 | 1R | 10 / 30 | 0.5% | 155 | 56.13% | +2,166.42 | 8.85% | +375.22 |
| 30m · 250 / 4 | 1R | 10 / 30 | 0.8% | 89 | 56.18% | +2,601.08 | 9.52% | −544.00 |
| 15m · 200 / 3 | 1.5R | 5 / 25 | 0.5% | 228 | 46.05% | +2,380.21 | 10.28% | +921.60 |
| 1h · 250 / 4 | 1.5R | 10 / 20 | 0.5% | 50 | 46.00% | +1,239.75 | 16.44% | −62.12 |

主测试净胜率最高组为 1 小时、200 周期 3 极、1R、DI ≥ 5、ADX > 30、最小止损 0.3%。59 笔中赢 36 笔，胜率 61.02%，已平仓赚 504.88。计入最后一笔未平仓后期末亏 115.10。

## 为什么补测止损上限？ {{#bounds span=12}}

原规则下有 1,891 组至少出现一笔参考止损距离达到 10% 的交易，1,810 组曾有单笔毛亏超过 400。10 倍杠杆下，逐仓账户可能在触及策略止损前就被强平。补测直接跳过宽止损信号，在同方向继续等待，保持原止损价计算规则。

{bounds}

每个上限都从头重放。最后一列固定 K 线级别和 8% 上限，每次只把其余六项中的一项换到相邻一档。近邻组合共用大量成交。7%、8%、9% 和 10% 均为看到初步结果后追加的条件，尚未验证未来稳定性。

## 要保留加码吗？ {{#adds span=12}}

以下五组都限定止损距离小于 8%。两账户在相同行情上独立运行，加码占用的时间可能改变之后的首单机会。

| K 线与高斯参数 | 目标 | DI / ADX | 最小止损 | 平仓 · 胜率 | 含加码净额 | 仅首单净额 | 加码增量 | 最长连赢 / 连亏 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 15m · 250 / 3 | 1R | 15 / 30 | 0.5% | 166 · 60.24% | +2,736.96 | +2,128.93 | +608.02 | 10 / 5 |
| 30m · 144 / 4 | 1R | 10 / 30 | 0.5% | 153 · 56.86% | +2,765.98 | +1,691.83 | +1,074.15 | 8 / 8 |
| 15m · 250 / 4 | 1R | 15 / 30 | 0.3% | 152 · 61.18% | +2,717.09 | +1,077.30 | +1,639.79 | 12 / 6 |
| 15m · 200 / 4 | 2R | 15 / 20 | 0.5% | 103 · 45.63% | +3,697.13 | +3,861.76 | −164.63 | 5 / 6 |
| 1h · 100 / 4 | 1R | 10 / 30 | 0.3% | 82 · 60.98% | +1,554.60 | +445.16 | +1,109.44 | 6 / 3 |

15 分钟 250 周期 3 极的回撤为 8.96%。已平多单亏 99.29，利润主要来自空单。30 分钟 144 周期 4 极回撤 11.51%，已平多单赚 163.19。两组都需要在不同趋势环境中复核。

## 哪些条件贡献较大？ {{#explain span=12}}

- 在 15 分钟 250 周期 3 极、止损小于 8% 版本上，单独取消 DI 要求后利润少 548.53，取消 ADX 后少 983.33，取消 0.5% 下限后少 42.34。方向与强度贡献更明显。
- 在 30 分钟 144 周期 4 极、止损小于 8% 版本上，单独取消 DI 要求后少 424.19，取消 ADX 后少 255.94。取消上限后，去掉 ADX 反而多赚 279.12。条件之间会相互影响。
- 2R 的主测试净胜率中位数只有 34.62%。若看重胜率，先看 1R。各档净额中位数均为负，不能只根据几组赢家判断整套策略稳定盈利。

@chart type=bar data=bars.csv x=周期 y=盈利组数 title="每个 K 线级别的 972 个主测试中有多少组赚钱？"

{params}

## 用不同时间段复核 {{#time span=12}}

以北京时间 2026-09-22 00:00 为界，前九个月和后三个月都从 10,000 USDT 空仓启动，指标沿用此前历史。切分会改变跨期持仓和加码状态，分段净额不能直接相加。

按前九个月至少平仓 60 笔、净胜率至少 50%、净盈利筛出 327 组。其中 129 组后三个月盈利。前五组按前九个月净额排序，后三个月亏损 544.00 至 851.99。

加入 8% 上限后重复相同筛选，350 组中有 231 组在后三个月盈利，前五组依然全亏。本文重点组合经过全年数据筛选，后三个月仅用于诊断。

## 信号和账户设置 {{#method span=12}}

- 交易时间为北京时间 2025-12-22 00:00 至 2026-12-22 00:00，排除结束点。预热 14 天。币安原生 15 分钟成交和标记价各 35,040 根。按自然时间合成 30 分钟和 1 小时。[](source:bars) [](source:marks)
- 通道使用 HLC3、真实波幅和 1.414 倍。高斯中轨上升、阳线收在上轨外、DIF 为正且上升、CCI 在 (0,200] 且上升时做多，空单相反。DIF 用 EMA12 减 EMA26，CCI 取 20，DMI 和 ADX 均用 Wilder 14。
- 多单取 +DI 减 −DI，空单相反。差值达到下限且 ADX 严格超过阈值才进场。止损距离用信号收盘价到向外取整后止损的距离除以收盘价。过滤失败继续等待下一根合格 K 线。
- 首单止损为中轨。平仓后同色趋势内，CCI 超过同向 200 极值再重新符合入场条件，止损设在同侧外轨。单次只持一笔，最多再入场三次，加码止损后结束本轮。
- 每组本金 10,000 USDT，每笔目标保证金 400 USDT，10 倍杠杆，数量向下取整。单边手续费 0.05%，入场和止损各加 2 个基点不利滑点。按 1,095 个结算时点计入资金费。回撤取各周期收盘标记价权益。
- 止盈止损从下一根开始，双触调用 1 分钟行情，仍不明确则按止损优先。未模拟强平、盘口排队和实际延迟。8% 上限也不能排除强平和跳空风险。
"""
    for i in [7, 8, 10, 9, 11]:
        c = cases[i]
        print(
            c["id"],
            f"base {c['base']['final_equity'] - 10000:+,.2f}",
            [round(byid[c["source"]]["cap8_minus_" + k], 2) for k in ["di", "adx", "stop"]],
        )
    (OUT / "candidate.archify.md").write_text(doc)
    res = subprocess.run(
        [
            "node",
            str(Path.home() / ".agents/skills/archify/bin/archify.mjs"),
            "finalize",
            "explainer",
            "candidate.archify.md",
            "report.html",
            "--json",
        ],
        cwd=OUT,
        capture_output=True,
        text=True,
    )
    receipt = json.loads(res.stdout)
    print(receipt["ok"], str(receipt.get("diagnostics"))[:1300])
    assert (
        receipt["ok"]
        and not json.loads((OUT / "report.finalize.json").read_text())["update"]["noticeRequired"]
    )


if __name__ == "__main__":
    enrich()
    export()
    report()
