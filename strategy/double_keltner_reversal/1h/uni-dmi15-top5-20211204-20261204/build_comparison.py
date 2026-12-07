#!/usr/bin/env python3
"""Build the UNIUSDT DMI comparison and link the five trade reviews."""

import csv
from decimal import Decimal
import hashlib
from html import escape
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parent
ARCHIFY = Path.home() / ".agents/skills/archify/bin/archify.mjs"
CHART_LIBRARY = ROOT.parents[4] / "my-work-skill/strategy-backtest/assets/chart_assets/lightweight-charts-4.2.3.js"
OVERVIEW_TEMPLATE = ROOT.parents[1] / "15m/uni-5y-20211204-20261204/index.template.html"
BASELINE_PAGE = "../uni-5y-20211204-20261204/index.html"
INTERVAL = "北京时间 2021-12-04 08:00 至 2026-12-04 08:00"


def label(row):
    return row["case"].replace("-", " / ")


def money(value, signed=True):
    return "—" if value is None else format(value, "+,.2f" if signed and value else ",.2f")


def pct(value):
    return "—" if value is None else f"{value:.2f}%"


def table(headers, rows):
    return [
        "| " + " | ".join(str(cell).replace("|", "\\|") for cell in fields) + " |"
        for fields in [headers, ["---"] * len(headers), *rows]
    ]


def headline_for(cases, dmi_cases):
    best = cases[0]
    improved = sum(row["net_mark_to_market"] > dmi_cases[row["case"]]["net_mark_to_market"] for row in cases)
    return (
        f"在 DMI 基础上加 ADX 后，五组中有 {improved} 组期末净盈亏提高。"
        f"加 ADX 后 {label(best)} 排第一，期末净盈亏 {money(best['net_mark_to_market'])} USDT。"
    )


def comparison_rows(cases, dmi_cases):
    rows = []
    for row in cases:
        base = row["baseline"]
        dmi = dmi_cases[row["case"]]
        variants = (base, dmi, row)
        rows.append((
            label(row), row["selection_rank"],
            " → ".join(f"{variant['closed_trades']:,}" for variant in variants),
            " → ".join(pct(variant["win_rate_percent"]) for variant in variants),
            " → ".join(money(variant["net_mark_to_market"]) for variant in variants),
            money(row["net_mark_to_market"] - dmi["net_mark_to_market"]),
            " → ".join(pct(variant["max_drawdown_percent_at_bar_close"]) for variant in variants),
        ))
    return rows


HEADERS = ("周期 / 橙轨 / 蓝轨", "原名次", "平仓笔数", "净胜率", "期末净盈亏", "再加 ADX 的净变化", "最大回撤")
VARIANTS = ("原策略", "加 DMI", "加 DMI 和 ADX")
COMPARISON_NOTE = "每项按原策略 → 加 DMI → 加 DMI 和 ADX 显示。金额单位为 USDT。"


def write_draft(cases, dmi_cases, headline):
    trade_rows = [
        (
            label(row), dmi_cases[row["case"]]["filtered_candidates"],
            row["filtered_candidates"], row["open_trades"],
            money(row["closed_net_pnl"]), money(row["final_equity"], signed=False),
            f"{row['max_win_streak']} / {row['max_loss_streak']}",
        )
        for row in cases
    ]
    with (ROOT / "net-comparison.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("参数", *VARIANTS))
        writer.writerows(
            (label(row), row["baseline"]["net_mark_to_market"],
             dmi_cases[row["case"]]["net_mark_to_market"], row["net_mark_to_market"])
            for row in cases
        )
    draft = [
        "# UNIUSDT 双肯特纳逆势 DMI 与 ADX 五年回测 {#uni-dmi}",
        "", headline, "",
        '@answer scope="币安 UNIUSDT USDT 永续 · 1 小时 · 五组参数 · 近五年"',
        "@meta locale=zh-CN style=clean",
        '@source candles title="币安 UNIUSDT 永续 1 小时历史 K 线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/UNIUSDT/1h/',
        "",
        "## 三种入场规则对照 {#comparison span=12}",
        "",
        f'@chart type=bar data=net-comparison.csv x=参数 y="{",".join(VARIANTS)}" unit=USDT title="五组参数期末净盈亏对照"',
        "",
        *table(HEADERS, comparison_rows(cases, dmi_cases)),
        "",
        COMPARISON_NOTE,
        "",
        "净胜率以平仓笔数为分母。",
        "期末净盈亏计入最后一根 K 线的持仓估值。最大回撤按每根 1 小时 K 线的收盘权益计算。",
        "",
        "## 加 DMI 和 ADX 后的资金与交易统计 {#trades span=12}",
        "",
        *table(
            ("周期 / 橙轨 / 蓝轨", "DMI 方案过滤数", "DMI 和 ADX 方案过滤数", "期末持仓", "已平仓净盈亏", "期末权益", "连赢 / 连亏"),
            trade_rows,
        ),
        "",
        "金额单位为 USDT。连赢和连亏取各组按平仓顺序的最长连续笔数。",
        "",
        "## 行情、过滤与资金口径 {#method span=12}",
        "",
        f"{INTERVAL}。使用币安 UNIUSDT 永续 1 小时 K 线。[](source:candles)",
        "",
        "五组按此前同区间无 DMI 回测的期末净盈亏选出。本次对比沿用选参数的历史区间。",
        "",
        "收盘越过蓝轨后，等待关键 K 线收回橙轨内侧。做多需收涨，做空需收跌。",
        "",
        "用关键 K 线收盘时的 Wilder DMI(14) 判断，多单要求 +DI 减 −DI 至少为 −15 点，空单要求 −DI 减 +DI 至少为 −15 点。",
        "DMI 和 ADX 同时使用时，还要求该根关键 K 线收盘的 Wilder ADX(14) 严格小于 45。",
        "",
        "通过时按该根收盘成交。过滤后清除这次信号，等待下一次蓝轨触发。",
        "",
        "止损采用蓝轨触发至关键 K 线的区间最低价或最高价，止盈为 1R。",
        "同根 K 线触及止盈和止损时，优先按止损退出。越过止损的跳空按开盘价成交。",
        "",
        "每组本金 10,000 USDT，单笔保证金 400 USDT，10 倍杠杆，单边手续费 0.05%。",
        "回测估值只计策略成交和规定手续费，资金费、交易所强平与额外滑点均未计入。",
    ]
    (ROOT / "candidate.archify.md").write_text("\n".join(draft) + "\n", encoding="utf-8")


def monthly_data(cases, dmi_cases):
    months = [point["month"] for point in cases[0]["monthly"]]
    if not months or months != sorted(set(months)):
        raise ValueError("Monthly equity requires distinct months in chronological order")
    dmi_rows = [dmi_cases[row["case"]] for row in cases]
    all_rows = [*dmi_rows, *cases]
    if any([point["month"] for point in row["monthly"]] != months for row in all_rows):
        raise ValueError("Equity histories must cover the same months")
    with (ROOT / "monthly-equity.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["月份（UTC）", *(f"加 DMI · {label(row)}" for row in dmi_rows),
                         *(f"加 DMI 和 ADX · {label(row)}" for row in cases)])
        for index, month in enumerate(months):
            writer.writerow([month, *(row["monthly"][index]["equity"] for row in all_rows)])
    return json.dumps(
        [
            {"label": label(row), "data": [
                {"time": point["month"] + "-01", "value": float(point["equity"])}
                for point in row["monthly"]
            ], "dmiData": [
                {"time": point["month"] + "-01", "value": float(point["equity"])}
                for point in dmi_cases[row["case"]]["monthly"]
            ]}
            for row in cases
        ],
        ensure_ascii=False, separators=(",", ":"),
    )


def write_index(cases, dmi_cases, headline):
    rows = []
    for row, cells in zip(cases, comparison_rows(cases, dmi_cases)):
        dmi_directory = f"cases/{row['case']}/results"
        adx_directory = f"cases/{row['case']}-adx45/results"
        data_cells = "".join(f"<td>{escape(str(value))}</td>" for value in cells)
        detail = (
            f'<td><a href="{dmi_directory}/review/review.html">K 线与交易</a> '
            f'<a href="{dmi_directory}/trade-ledger.csv" download>CSV</a></td>'
            f'<td><a href="{adx_directory}/review/review.html">K 线与交易</a> '
            f'<a href="{adx_directory}/trade-ledger.csv" download>CSV</a></td>'
        )
        rows.append(f"<tr>{data_cells}{detail}</tr>")
    template = OVERVIEW_TEMPLATE.read_text(encoding="utf-8")
    table_start = template.index("      <thead>")
    table_end = template.index("      </thead>", table_start) + len("      </thead>")
    headers = (*HEADERS, "DMI 复盘", "DMI 和 ADX 复盘")
    header_html = "".join(f'<th scope="col">{escape(value)}</th>' for value in headers)
    template = template[:table_start] + f"      <thead><tr>{header_html}</tr></thead>" + template[table_end:]
    row_markers = {
        "UNIUSDT 双肯特纳逆势 · 15 分钟 · 五年回测": "UNIUSDT 双肯特纳逆势加 DMI 和 ADX · 1 小时 · 五年回测",
        "UNIUSDT 双肯特纳逆势回测": "UNIUSDT 双肯特纳逆势加 DMI 和 ADX 回测",
        "币安 USDT 永续 · 15 分钟": "币安 USDT 永续 · 1 小时",
        '<a href="ranking.csv" download>五组参数汇总 CSV</a>':
            '<a href="ranking.csv" download>加 DMI 汇总 CSV</a>'
            '<a href="ranking-dmi-adx.csv" download>加 DMI 和 ADX 汇总 CSV</a>',
        '<a href="trade-ledger-all-5.csv" download>五组逐笔账单 CSV</a>':
            '<a href="trade-ledger-all-5.csv" download>加 DMI 五组逐笔 CSV</a>'
            '<a href="trade-ledger-dmi-adx-all-5.csv" download>加 DMI 和 ADX 五组逐笔 CSV</a>',
        "近一年参数筛选": "原五年回测",
        "金额单位为 USDT。近一年名次用于选择本次回测的五组参数，筛选区间位于五年回测区间内。":
            COMPARISON_NOTE + "五组参数取原五年回测净盈亏前五。",
        "<p class=\"note\">回测未计入交易所强平。__RISK_NOTE__</p>":
            "<p class=\"note\">单边手续费 0.05%。资金费、强平与额外滑点未计入。</p>",
        "每月取最后一根 15 分钟 K 线的收盘权益。可勾选曲线、滚轮缩放和拖动图表。":
            "每月取最后一根 1 小时 K 线的收盘权益，月份按 UTC 划分。可勾选曲线、滚轮缩放和拖动。",
        '<div id="monthly-legend" class="legend" aria-label="显示曲线"></div>':
            '<label for="equity-variant">权益曲线方案</label> '
            '<select id="equity-variant"><option value="adx">加 DMI 和 ADX</option>'
            '<option value="dmi">加 DMI</option></select>'
            '<div id="monthly-legend" class="legend" aria-label="显示曲线"></div>',
        "monthly.map(({label, data}, index) =>": "monthly.map(({label, data, dmiData}, index) =>",
        "return {label, line, checkbox, last: data.at(-1)};":
            "return {label, line, checkbox, data, dmiData, last: data.at(-1)};",
        "  document.getElementById('monthly-reset').addEventListener":
            """  document.getElementById('equity-variant').addEventListener('change', event => {
    for (const item of series) {
      const points = event.target.value === 'dmi' ? item.dmiData : item.data;
      item.line.setData(points);
      item.last = points.at(-1);
    }
    showLatest();
  });
  document.getElementById('monthly-reset').addEventListener""",
        "__INTERVAL__": INTERVAL,
        "__HEADLINE__": escape(headline),
        "__PRIOR_PAGE__": BASELINE_PAGE,
        "__TABLE_ROWS__": "\n        ".join(rows),
        "__MONTHLY_DATA__": monthly_data(cases, dmi_cases),
        "__CHART_JS__": CHART_LIBRARY.read_text(encoding="utf-8"),
    }
    for marker, replacement in row_markers.items():
        if template.count(marker) != 1:
            raise ValueError(f"Expected one template marker {marker!r}")
        template = template.replace(marker, replacement)
    (ROOT / "index.html").write_text(template, encoding="utf-8")


def main():
    dmi_cases = {row["case"]: row for row in read_ranking("ranking.json")}
    cases = read_ranking("ranking-dmi-adx.json")
    for row in cases:
        row["case"] = row["case"].removesuffix("-adx45")
    if {row["case"] for row in cases} != dmi_cases.keys():
        raise ValueError("Both variants must cover the same parameter sets")
    cases.sort(key=lambda row: row["net_mark_to_market"], reverse=True)
    headline = headline_for(cases, dmi_cases)
    write_draft(cases, dmi_cases, headline)
    subprocess.run(
        ["node", str(ARCHIFY), "finalize", "explainer", "candidate.archify.md", "comparison.html", "--json"],
        cwd=ROOT, check=True,
    )
    receipt = json.loads((ROOT / "comparison.finalize-summary.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256((ROOT / "comparison.html").read_bytes()).hexdigest()
    if receipt["status"] != "pass" or receipt["artifact"]["sha256"] != digest:
        raise ValueError("Archify deliverable does not match its passing receipt")
    write_index(cases, dmi_cases, headline)


def read_ranking(filename):
    cases = json.loads((ROOT / filename).read_text(encoding="utf-8"), parse_float=Decimal)
    if sorted(row["selection_rank"] for row in cases) != list(range(1, 6)):
        raise ValueError("The comparison requires exactly the five selected parameter sets")
    return cases


if __name__ == "__main__":
    main()
