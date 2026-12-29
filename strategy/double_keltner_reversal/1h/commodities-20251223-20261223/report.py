"""Produce a self-contained Archify comparison report from the verified tables."""

import subprocess
import json
from pathlib import Path
from summarize import date, amount, ratebest, read, HERE, to_csv

s = read(HERE / "summary.json")
main = s["series"]["available"]
prior = s["series"]["prior"]
common = s["common"]
oil = s["oil"]
a, b, c, d = main.keys()


def table(heads, rows):
    return "\n".join(
        "| " + " | ".join(str(x) for x in line) + " |"
        for line in [heads, ["---"] + ["---:"] * (len(heads) - 1), *rows]
    )


def pct(n):
    return f"{n:.2f}%"


def pos(rows):
    return sum(r["net"] > 0 for r in rows)


best = table(
    [
        "合约",
        "周期 / 橙 / 蓝",
        "平仓",
        "净胜率",
        "期末净盈亏",
        "收益率",
        "最大回撤",
        "最长连赢 / 连亏",
        "盈利组数",
    ],
    [
        [
            r["asset"],
            r["name"],
            r["closed"],
            pct(r["rate"]),
            amount(r["net"]),
            pct(r["roi"]),
            pct(r["dd"]),
            f"{r['wstreak']} / {r['lstreak']}",
            f"{pos(lst)} / 28",
        ]
        for lst in main.values()
        for r in lst[:1]
    ],
)
win = table(
    ["合约", "胜率最高参数", "净赢 / 平仓", "净胜率", "期末净盈亏", "最大回撤"],
    [
        [
            r["asset"],
            r["name"],
            f"{r['wins']} / {r['closed']}",
            pct(r["rate"]),
            amount(r["net"]),
            pct(r["dd"]),
        ]
        for rows in main.values()
        for r in [ratebest(rows)]
    ],
)
compare = table(
    ["品种", "首根 K 线", "主表起点", "主表根数", "744 根预热后起点", "对照最佳参数", "对照净盈亏"],
    [
        [
            r["asset"],
            (date(read(HERE / "sources" / symbol / "manifest.json")["first"])),
            r["start"],
            f"{r['bars']:,}",
            r0["start"],
            r0["name"],
            amount(r0["net"]),
        ]
        for symbol in main
        for r, r0 in [(main[symbol][0], prior[symbol][0])]
    ],
)
oil_rows = table(
    ["周期 / 橙 / 蓝", "WTI", "布伦特", "合计净盈亏", "平仓", "净胜率", "组合收益率", "组合最大回撤"],
    [
        [
            r["name"],
            amount(r["parts"][c]),
            amount(r["parts"][d]),
            amount(r["net"]),
            r["closed"],
            pct(r["rate"]),
            pct(r["roi"]),
            pct(r["dd"]),
        ]
        for r in oil[:5]
    ],
)
common_rows = table(
    ["周期 / 橙 / 蓝", "平仓", "净胜率", "黄金", "白银", "WTI", "布伦特", "合计净盈亏", "最大回撤"],
    [
        [
            r["name"],
            r["closed"],
            pct(r["rate"]),
            *[amount(v) for v in r["parts"].values()],
            amount(r["net"]),
            pct(r["dd"]),
        ]
        for r in common
    ],
)
to_csv(
    "net-comparison.csv",
    ["参数", "净盈亏"],
    [(r["name"].replace(" ", ""), f"{r['net']:.2f}") for r in common],
    excel=False,
)
r = ratebest(common)
text = f"""# 黄金、白银和原油的双肯特纳逆势回测 {{#commodities}}

**两种原油共用 40 / 3 / 4 时，合计净赚 {oil[0]["net"]:,.2f} USDT，净胜率 {pct(oil[0]["rate"])}。** 从 4 月 13 日起跑到 12 月 23 日，这组参数在两种原油的合计净盈亏和净胜率上都排第一。

- 黄金只有 9 组盈利，白银 28 组全部亏损。两种贵金属的最高胜率组扣费后都亏损。
- 只有黄金有完整一年记录。将四个合约的起点统一到 5 月 2 日后，28 组里仅 4 组合计盈利，没有一组在四个合约上同时盈利。

@answer scope="币安 USDT 永续 · 1 小时 · 截至 2026-12-23 08:00 北京时间"
@meta locale=zh-CN style=clean
@source candles title="币安永续合约月度 K 线归档" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/
@source rest title="币安合约 K 线接口" url=https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data
@source contracts title="币安合约规格" url=https://fapi.binance.com/fapi/v1/exchangeInfo

## 每个品种哪组净盈亏最高？ {{#winners span=12}}

{best}

金额单位为 USDT。每个品种用自己的可用区间，按期末权益减去本金排名。各行交易时间不同，收益率未年化。净胜率等于净盈利笔数除以已平仓笔数。

黄金 90 / 2 / 3 的第 7 笔空单净赚 317.17 USDT，其余 99 笔合计亏损 82.75 USDT。两种原油的最佳组若各自扣除最大一笔盈利，其余交易仍合计盈利，WTI 为 524.47 USDT，布伦特为 117.77 USDT。

## 按净胜率选，结果会变吗？ {{#rates span=12}}

{win}

黄金 30 / 3 / 4 的平仓毛盈利为 267.00 USDT，手续费为 371.85 USDT。白银 70 / 2 / 3 平仓毛盈利为 328.67 USDT，平仓交易手续费为 499.62 USDT，平仓净亏损 170.95 USDT。计入 1 笔在仓交易的浮盈和开仓费后，白银期末净亏损 171.03 USDT。

白银这组有 5 笔止损距离达到或超过 10%，其中第 4、6、18 笔的毛亏损都超过 400 USDT。若使用 10 倍逐仓杠杆且不追加保证金，可能在止损前被强平。

## 两种原油用同一组参数 {{#oil span=12}}

从 2026 年 4 月 13 日 09:00 起跑，两个账户各 10,000 USDT。以下按合计净盈亏列出前五名。

{oil_rows}

40 / 3 / 4 在 WTI 的胜率为 56.36%，净赚 797.59 USDT，按未取整净额计算，距净利第一名仅差 1.16 USDT。在布伦特上它同时拿到净利和胜率第一。两种原油有相似的市场风险，合计 116 笔交易可能集中在相同的行情。

## 四个合约用相同的起点和参数 {{#common span=12}}

2026 年 5 月 2 日 17:00 同时空仓开始，每个合约 5,631 根正式 K 线。四个账户本金合计 40,000 USDT。组合回撤按同一小时四个账户的权益之和计算。

**30 / 3 / 4** 的合计净盈亏最高，平仓 203 笔，107 赢、96 亏，期末仍有 1 笔在仓。平仓净赚 358.22 USDT，期末净赚 373.55 USDT，收益率 0.93%。只有 WTI 贡献正收益。

净胜率最高的是 **{r["name"]}**，胜率 {pct(r["rate"])}，期末净盈亏 {amount(r["net"])} USDT。四组盈利参数中，30 / 2.5 / 3.5 的胜率最高，为 53.09%。

@chart type=bar data=net-comparison.csv x=参数 y=净盈亏 unit=USDT title="共同区间的 28 组期末净盈亏"

{common_rows}

## 为什么黄金有一年，其他合约没有？ {{#time span=12}}

目标区间是北京时间 2025-12-23 08:00 至 2026-12-23 08:00，结束边界不计入。合约分别是黄金 XAUUSDT、白银 XAGUSDT、WTI 原油 CLUSDT 和布伦特原油 BZUSDT。行情取自各合约的成交 K 线。[](source:contracts)

{compare}

黄金在目标起点前只有 280 根小时 K 线。主表各品种都先用 280 根计算指标，再开始交易。对照表按原 Top 30 报告预热 744 根，起点同时后移，因此两版差异也包含了交易区间的变化。

两种原油的最优参数保持一致，黄金和白银的排名发生变化。白银在两版中均无盈利组合。

月度行情取自币安官方归档，12 月数据用公开接口补齐。按品种检查首根、每小时连续性和重复数据，未用其他交易所或现货拼接。[](source:candles) [](source:rest)

## 如何复算这笔交易？ {{#rules span=12}}

- EMA 和 Wilder ATR 使用相同周期，取 30、40、50、60、70、80、90。橙轨和蓝轨的倍数组合为 2 / 3、2.5 / 3.5、2.75 / 3.75、3 / 4。未加 DMI 或 ADX。
- 收盘跌破蓝色下轨后，等首根收涨且收盘高于橙色下轨的关键 K 做多。做空方向相反。按关键 K 收盘价入场，止损取首次突破到关键 K 的极值，按价格距离设 1∶1 止盈。
- 每次只持一单，止盈止损从下一根 K 开始检查。同一根 K 内同时触及两侧且开盘在中间时优先计止损。跳空越过止损按开盘价，越过止盈按目标价。
- 每组独立本金 10,000 USDT，每笔固定保证金 400 USDT，杠杆 10 倍。数量按当前合约步长向下取整，单边手续费 0.05%。期末持仓按最后收盘价估值，扣除已付开仓费。
- 逐笔核对交易条件、费用及每小时权益。最大回撤按小时收盘计算，盘中回撤可能更大。额外滑点设为零，未计资金费和强平。排名在同一批样本上筛选，尚未经过样本外验证。
"""
(HERE / "candidate.archify.md").write_text(text)
result = subprocess.run(
    [
        "node",
        str(Path.home() / ".agents/skills/archify/bin/archify.mjs"),
        "finalize",
        "explainer",
        "candidate.archify.md",
        "report.html",
        "--json",
    ],
    cwd=HERE,
    capture_output=True,
    text=True,
)
print(result.stdout[:2800], result.stderr[:600])
result.check_returncode()
assert json.loads(result.stdout)["ok"]
