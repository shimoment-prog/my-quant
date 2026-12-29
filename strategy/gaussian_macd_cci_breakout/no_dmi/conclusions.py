"""Generate the Chinese Archify draft from the local five-year accounts."""

import csv
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from statistics import median

OUT = Path(__file__).resolve().parent / "results"


def csvrows(name):
    with (OUT / name).open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def pct(v):
    n = Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{n}%"


def money(v):
    return f"{float(v):+,.2f}".replace("-", "−")


def table(cols, rows):
    return "\n".join(
        "| " + " | ".join(map(str, r)) + " |"
        for r in [cols, ["---"] * len(cols), *rows]
    )


def main():
    grid = json.loads((OUT / "grid.json").read_text())
    selected = json.loads((OUT / "selected.json").read_text())
    candidates = selected[:5]
    assert [r["id"] for r in candidates] == [30824, 28521, 30670, 30847, 30356]
    assert all(r["tf"] == "30m" for r in candidates)
    assert sum(r["net"] > 0 for r in grid) == 10521
    assert sum(r["years"] == 5 for r in grid) == 158
    assert sum(r["years"] == 5 and r["wr"] >= 50 for r in grid) == 21
    result = table(
        [
            "编号",
            "筛选依据",
            "平仓",
            "胜率",
            "净盈亏",
            "最大回撤",
            "盈利年度",
            "最长连赢 / 连亏",
        ],
        [
            [
                x["id"],
                x["label"],
                x["trades"],
                pct(x["wr"]),
                money(x["net"]),
                pct(x["dd"]),
                f"{x['years']} / 5",
                f"{x['mw']} / {x['ml']}",
            ]
            for x in candidates
        ],
    )
    params = table(
        [
            "编号",
            "高斯周期 / 极点 / 倍数",
            "MACD 快 / 慢",
            "CCI 周期 / 阈值",
            "最小止损距离",
            "目标",
        ],
        [
            [
                x["id"],
                f"{x['period']} / {x['poles']} / {x['mult']:g}",
                f"{x['fast']} / {x['slow']}",
                f"{x['cci']} / ±{x['limit']}",
                f"{x['stop']}%",
                f"{x['rr']:g}R",
            ]
            for x in candidates
        ],
    )
    exits = table(
        ["编号", "目标", "止损距离下限", "胜率", "净盈亏", "最大回撤", "盈利年度"],
        [
            [
                x["id"],
                f"{float(x['rr']):g}R",
                f"{x['stop']}%",
                pct(x["wr"]),
                money(x["net"]),
                pct(x["dd"]),
                x["years"],
            ]
            for x in csvrows("exits.csv")
            if float(x["stop"]) == 0.5 or x["id"] == "30847"
        ],
    )
    old = csvrows("previous.csv")
    assert all(float(x["difference"]) < 0 for x in old)
    before = table(
        [
            "原组",
            "新编号",
            "原胜率",
            "现胜率",
            "原净盈亏",
            "现净盈亏",
            "原回撤",
            "现回撤",
        ],
        [
            [
                x["previous_id"],
                x["id"],
                pct(x["previous_wr"]),
                pct(x["current_wr"]),
                money(x["previous_net"]),
                money(x["current_net"]),
                pct(x["previous_dd"]),
                pct(x["current_dd"]),
            ]
            for x in old
        ],
    )
    peryear = table(
        ["编号", "2021–22", "2022–23", "2023–24", "2024–25", "2025–26", "末年单独重跑"],
        [
            [x["id"], *[money(x[f"y{i}"]) for i in range(1, 6)], money(x["test_net"])]
            for x in candidates
        ],
    )
    sensitivity = csvrows("sensitivity.csv")

    def vary(x):
        return [float(r["net"]) for r in sensitivity if r["parent_id"] == str(x["id"])]

    checks = table(
        [
            "编号",
            "只做首单",
            "含加码",
            "加码单已平净额",
            "每边多扣 0.03% 后",
            "改一项后仍盈利",
        ],
        [
            [
                x["id"],
                money(x["base_net"]),
                money(x["net"]),
                money(x["add_net"]),
                money(x["stress_net"]),
                f"{sum(y > 0 for y in vary(x))} / {len(vary(x))}",
            ]
            for x in candidates[:4]
        ],
    )
    forecasts = []
    for k, label in (("net", "净利润"), ("wr", "胜率")):
        top = csvrows(f"train_{k}-top50.csv")
        vals = [float(x["test_net"]) for x in top]
        forecasts.append(
            [
                label,
                f"{sum(y > 0 for y in vals)} / 50",
                money(median(vals)),
                money(vals[0]),
            ]
        )
    forward = table(
        ["前四年排名依据", "末年盈利数", "末年净盈亏中位数", "排名第一的末年净盈亏"],
        forecasts,
    )
    text = f"""# ETH 高斯突破加码 · 恢复 CCI，关闭 DMI 和 ADX {{#eth-cci}}

**优先复核 30 分钟的 30824 组。** 它在 695 笔平仓中净赢 386 笔，胜率 55.54%，五年净赚 5,315.54 USDT。若更重视净利润，30670 组五年净赚 9,530.80 USDT，最长连亏 14 笔。

- 15 分钟、30 分钟和 1 小时共 46,656 组。净盈利 10,521 组，占 22.55%。
- 158 组在五个年度均盈利，其中 21 组胜率达到 50%。
- 原来使用 CCI、DMI、ADX 的五组，只关掉 DMI 和 ADX，五组净利润都下降。

@answer scope="币安 ETHUSDT 永续 · 2021-12-22 至 2026-12-22 · 北京时间"
@meta locale=zh-CN
@source market title="币安 ETHUSDT 永续成交价归档" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/ETHUSDT/
@source mark title="币安 ETHUSDT 永续标记价归档" url=https://data.binance.vision/?prefix=data/futures/um/monthly/markPriceKlines/ETHUSDT/

## 兼顾胜率和净利润，先看哪几组？ {{#shortlist span=12}}

以下五组都使用 30 分钟 K 线。金额为 USDT，净盈亏按期末权益减去本金，胜率只看已平仓净额。除 28521 组外，表内其余各组期末各持有一笔。

{result}

若希望胜率过半且五年均盈利，28521 组净利最高。与 30824 组相比，回撤少 3.77 个百分点，胜率低 1.35 个百分点。

## 如何配置指标和止损？ {{#rules span=12}}

{params}

多单要求中轨向上，阳线收在上轨外。MACD 4C 的 DIF 为正且上升，CCI 为正且上升，不能超过正阈值。空单反向。止损距离须达到表内下限且小于 8%。

首单止损设在中轨。平仓当根或之后，同向 CCI 要先越过极值阈值。此后再次满足全部条件才加码，止损设在同侧外轨。每轮最多加码三次，加码止损后结束本轮，始终只持一单。

## 为什么同一套指标会得出两种排名？ {{#exit span=12}}

固定高斯 250 / 4 / 2、MACD 12 / 26、CCI 10 和 ±200。先保持止损距离下限为 0.5%，独立重跑三个止盈目标，再看 2R 下放宽止损筛选的影响。

{exits}

目标从 1R 提到 2R，胜率下降约 17 个百分点，净利增加 4,627.80 USDT。再把止损下限从 0.5% 降至 0.3%，只增加 40.80 USDT。持仓时间会影响后续开仓机会。

## 哪些年度贡献了收益？ {{#years span=12}}

{peryear}

每年 12 月 22 日零点按账户权益分段，持仓跨年延续。最后一列从空仓开始，指标有预热，资金与加码状态清零。28521 组第二年仅赚 44.47 USDT，30670 组约一半收益来自第四年。

## 保持原五组 CCI 参数，只关闭 DMI 和 ADX 呢？ {{#paired span=12}}

{before}

原 05 组为 1 小时。开仓限制放宽后，平仓从 432 笔增至 800 笔，最大回撤升到 47.66%。

另做了上轮不含 CCI 的两组对照。用 CCI 20、±200 取代方向过滤后，21790 对应组净亏 5,000.87，23831 对应组净亏 1,468.01。这两组也换了加码触发条件。

## 加码和成本影响多大？ {{#sensitivity span=12}}

{checks}

只做首单的账户从头独立重跑，后续交易机会也会改变。成本测试保持成交记录不变，每次买卖按名义金额多扣 0.03%。最后一列每次只替换一个参数，MACD 快慢线成对替换。

30824 组仅将 CCI 周期从 10 改回 20，结果转为净亏 679.72 USDT。28521 组仅将高斯周期从 250 改为 200，结果转为净亏 2,039.97 USDT。

## 只提前看前四年，末年还能盈利吗？ {{#future span=12}}

仅用前四年排名，各取 50 组。固定参数后，单独回测从 2025 年 12 月 22 日开始的一年。

{forward}

多个组合只差一个参数。上述五年优胜组已使用末年数据选参，仍需用新行情验证。

## 数据与成交如何处理？ {{#methods span=12}}

- 每组本金 10,000 USDT，保证金 400 USDT，杠杆 10 倍。单边手续费 0.05%，开仓和止损各计 2 基点不利滑点。止盈按目标价成交。
- 采用原生 15 分钟 K 线，合成 30 分钟与 1 小时，另预热 14 天。按每根收盘标记价计算账户回撤。结束时刻不计入。[](source:market) [](source:mark)
- 同根双触发用 1 分钟数据确认顺序，仍有歧义时计止损。分钟重建与原生 15 分钟行情有 6 根不同，信号沿用原生数据。
- 计入 5,478 次历史资金费率。2,036 个早期结算价用同期标记价开盘值估算。未模拟排队、执行延迟或强平。
"""
    (OUT / "candidate.archify.md").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
