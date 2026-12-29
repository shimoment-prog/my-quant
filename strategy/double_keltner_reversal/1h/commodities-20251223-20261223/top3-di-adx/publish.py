"""Publish the cross-market Archify explainer and require validation receipts."""

import json
import subprocess
from pathlib import Path
from grid import ROOT, read, write_csv


def table(header, seq):
    def line(values):
        return "| " + " | ".join(map(str, values)) + " |"

    return "\n".join([line(header), line(["---"] * len(header))] + [line(row) for row in seq])


def label(r):
    return f"{r['asset'].replace('原油', '')} {r['di']} / {r['adx']}"


def export():
    data = read(ROOT / "comparisons.json")
    picks = data["picks"]
    main = data["main"]
    extra = data["extra"]

    def money(v):
        return f"{v:+,.2f}"

    def cols(headers, func):
        return table(["品种与 DI / ADX"] + headers.split(), [[label(r), *func(r)] for r in picks])

    results = cols(
        "平仓 赢/亏 胜率 期末净额 最大回撤 连赢/连亏",
        lambda r: [
            r["closed"],
            f"{r['wins']} / {r['losses']}",
            f"{r['rate']:.2f}%",
            money(r["net"]),
            f"{r['dd']:.2f}%",
            f"{r['wstreak']} / {r['lstreak']}",
        ],
    )
    controls = cols(
        "无过滤 仅DI 加ADX ADX增量 减少笔数 新增单",
        lambda r: [*[money(r[k]) for k in ("original", "di_net", "net", "da")], r["removed"], r["added"]],
    )
    risk = cols(
        "前半段 后半段 去最大两笔盈利 单边多付3bp 最远止损",
        lambda r: [*[money(r[k]) for k in ("first", "last", "ex2", "stress3")], f"{r['maxstop']:.2f}%"],
    )
    points = cols(
        "DI减1 DI加1 ADX减1 ADX加1 相邻5点最低",
        lambda r: [*[money(x["net"]) for x in extra if x["center"] == r["id"]], money(r["low"])],
    )
    direction = cols(
        "已平多单 已平空单 前三分之一 中三分之一 后三分之一",
        lambda r: [money(r[k]) for k in ("long", "short", "s1", "s2", "s3")],
    )
    assets = []
    for sym in dict.fromkeys(r["symbol"] for r in main):
        rows = [r for r in main if r["symbol"] == sym]
        joint = [r for r in rows if r["adx"]]
        assets.append(
            [
                rows[0]["asset"],
                rows[0]["start"],
                f"{sum(r['net'] > 0 for r in rows)} / 105",
                sum(r["da"] > 0 for r in joint),
                sum(r["same"] for r in joint),
                sum(r["da"] < 0 for r in joint),
                sum(r["better"] for r in rows),
            ]
        )
    panels = table(
        ["品种", "起点（北京时间）", "盈利组", "加 ADX 提高", "不变", "降低", "盈利且胜过两种对照"], assets
    )
    write_csv("increment.csv", [["组合", "净增额"]] + [[label(r), round(r["da"], 2)] for r in picks])
    article = f"""# 双肯特纳逆势 · 加上 ADX 后，哪些组合值得跟踪？ {{#research}}

**先跟踪布伦特 40 / 3 / 4、反向 DI ≤ 15、ADX < 45。** 16 笔中 11 赢 5 亏，净赚 540.65 USDT，最大回撤 1.84%。把 DI 或 ADX 单独调整 1 点，四种改法都在前半段和后半段盈利。样本只有约八个月，适合继续观察。

- 白银 40 / 3 / 4、DI ≤ 30、ADX < 55 在主测试中盈利最多，净赚 859.94 USDT。前半段赚 861.15，后半段亏 1.21。研究重点是利润能否在后续行情重现。
- 420 组中 174 组盈利，5 组无交易。360 组有 ADX 上限，只有 75 组较相同 DI 的版本提高净额，37 组交易完全相同，248 组降低净额。

@answer scope="币安商品永续 · 1 小时 · 截至北京时间 2026-12-23 08:00"
@meta locale=zh-CN style=clean
@source bars title="币安合约历史行情 · 月度 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/

## 五组候选都采用 40 / 3 / 4 {{#shortlist span=12}}

{results}

表内 DI 指反向领先上限，允许等于阈值。ADX 采用严格小于。金额均为 USDT，净胜率只统计已平仓交易。两组白银在期末各持有一笔多单，已平净额分别为 720.57 和 844.61，期末净额包含开仓手续费和浮动盈亏。

## ADX 多赚的钱来自哪里？ {{#benefit span=12}}

{controls}

@chart type=bar data=increment.csv x=组合 y=净增额 unit=USDT title="相对同通道、同 DI 且不限制 ADX 的净额变化"

- 布伦特 15 / 45 少做了 3 笔盈利单和 3 笔亏损单，六笔合计净亏 130.04。加入 ADX 后，胜率从 63.64% 升至 68.75%，回撤从 3.22% 降至 1.84%。
- 白银 15 / 55 只少做一笔亏损 71.67 的交易。白银 30 / 55 少做 9 笔，2 赢 7 亏，合计净亏 667.94，又新增一笔亏损 49.43 的交易。增量按未舍入金额计算。
- 每组独立重放原始 K 线。某笔被过滤后，后续空仓时段会变化，可能出现新的交易。以上按方向、进场时间、退出 K 线和净额匹配已平仓交易。

## 收益能否跨时段维持？ {{#time span=12}}

{risk}

按各合约正式 K 线数量对半分，以收盘权益差计算。布伦特分界为北京时间 {picks[0]["mid"]}，白银为 {picks[1]["mid"]}。去掉最大两笔盈利只做减法。费用压力测试在原成交名义额上对每次开、平仓各多扣 0.03%，不改变成交路径。

{direction}

前三分之一、中三分之一和后三分之一按相同方法另行切分。布伦特 15 / 45 的多单贡献 464.13，空单贡献 76.52。两组布伦特 ADX < 40 版本最后三分之一都亏损 113.59。建议只保留一组作对照。

## 参数微调会怎样？ {{#sensitivity span=12}}

{points}

每次只改一个阈值。最后一列只取原网格内与中心相差 5 点的直接相邻组合，不含不限档。另做的 20 组单点补测全部盈利，其中 6 组和中心成交相同，19 组减去最大两笔盈利后仍为正。这些补测单独列示。

- 白银 15 / 55 改成 14 / 55 或 16 / 55，期末分别为 +958.91 和 +952.37，但后半段仅 +71.65 和 +7.44。改成 15 / 54 后去掉两笔最大盈利，净额降至 −13.52。
- 白银 30 / 55 收紧至 30 / 50 后净额只剩 +124.66。布伦特 15 / 45 放宽至 15 / 46 后，最大回撤从 1.84% 升至 3.63%。该组仍盈利，但回撤接近翻倍。

## 四个品种的差别 {{#markets span=12}}

{panels}

每个品种的 105 组包括 15 组仅用 DI 以及 90 组同时限制 ADX 的版本。提高、不变、降低三列均用后 90 组与各自仅 DI 版本比较。

- 黄金的 90 组都没有因 ADX 增加收益。仅 DI 的 70 / 3 / 4、上限 15 点净赚 437.95，减去最大两笔盈利后为 −192.02。
- WTI 的原版 30 / 3 / 4 净赚 798.74，47 笔，胜率 53.19%，最大回撤 4.59%。该品种 105 组均未超过各自原版。
- 白银 70 / 2 / 3、DI ≤ 30、ADX < 30 净赚 828.27。ADX 上限改为 35 后净亏 69.57，且原组合一笔计划止损距离达 10.20%，有在止损前强平的风险。

## 筛选口径与限制 {{#assumptions span=12}}

1. 按各品种原版 28 组的期末净额选前三。反向 DI 上限取 10、15、20、25、30，ADX 上限取 30、35、40、45、50、55 或不限。另核验 12 组无过滤原版。按同品种和同通道归并相同成交，主测试有 350 种路径，含空记录。
2. 同时盈利并超过原版和仅 DI 版本的有 24 组。再要求至少平仓 15 笔，剔除两笔最大盈利后净额仍正。相邻 5 点版本须全部盈利，计划止损距离均小于 10%，剩下 5 组。筛选条件和通道都在这段历史上选取，切分前后段只用于诊断。后续应用新行情验证。
3. 行情来自币安交易 K 线归档及公开接口，结束时间不计入。另取 280 根预热。黄金正式期 8,760 小时、白银 8,110 小时、两种原油各 6,095 小时。各自覆盖不同，不能把金额直接当作同期限收益率。[](source:bars)
4. EMA 中轨加减 Wilder ATR 倍数。收盘破外轨后，等待第一根收回内轨的反向关键 K，做多收涨，做空收跌。按 DMI14 计算，多单取 +DI 减 −DI，空单取 −DI 减 +DI。方向差不低于上限的负值且 ADX14 符合条件才进场，失败后重等破轨。
5. 每组独立本金 10,000 USDT，每笔保证金 400 USDT、10 倍杠杆，数量向下取整，单边手续费 0.05%。按关键 K 收盘成交，以首次破轨至关键 K 极值止损，目标为扣费前 1∶1，下一根起判断退出，同根双触按止损优先。回撤按小时收盘权益，主测试未计资金费、额外滑点及强平。10% 为初筛线，实际强平还受维持保证金和账户模式影响。
"""
    (ROOT / "candidate.archify.md").write_text(article)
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
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if not res.stdout:
        raise RuntimeError(res.stderr)
    receipt = json.loads(res.stdout)
    print(receipt.get("ok"), receipt.get("diagnostics"), receipt.get("gates"))
    assert receipt["ok"] and not read(ROOT / "report.finalize.json")["update"]["noticeRequired"]


if __name__ == "__main__":
    export()
