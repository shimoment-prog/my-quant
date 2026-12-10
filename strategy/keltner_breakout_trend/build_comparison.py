#!/usr/bin/env python3
"""Build a validated comparison page and combined ledger for four trend variants."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from html import escape
import json
import subprocess
from pathlib import Path


VARIANTS = {
    "A": "基础趋势突破",
    "B": "突破 + ADX",
    "C": "突破 + 相对成交额",
    "D": "突破 + ADX + 相对成交额",
}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def number(value, digits=2, signed=False):
    if value is None:
        return "—"
    sign = "+" if signed else ""
    return f"{value:{sign},.{digits}f}"


def collect(run: Path, variant: str):
    result_path = run / "cases" / variant / "results" / "result.json"
    result = read_json(result_path)
    validation_path = run / "validation" / variant / "result.json"
    return {
        "variant": variant,
        "label": VARIANTS[variant],
        "result": result,
        "summary": result["engine_summary"],
        "validation": read_json(validation_path) if validation_path.exists() else None,
    }


def ledger_rows(run: Path, item: dict):
    variant = item["variant"]
    path = run / "cases" / variant / "results" / "review" / "trade-ledger.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames
        if not fields or "交易" not in fields:
            raise ValueError(f"Invalid ledger at {path}")
        rows = list(reader)
    ids = [row["交易"] for row in rows]
    if ids != [str(trade["id"]) for trade in item["result"]["trades"]]:
        raise ValueError(f"Ledger and result have different trades in {variant}")
    return fields, [
        {"对照组": variant, "对照名称": item["label"], **row} for row in rows
    ]


def write_ledger(run: Path, items: list[dict]):
    ledgers = [ledger_rows(run, item) for item in items]
    fields = list(dict.fromkeys(field for columns, _ in ledgers for field in columns))
    target = run / "trade-ledger-all.csv"
    with target.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["对照组", "对照名称", *fields])
        writer.writeheader()
        for _, rows in ledgers:
            writer.writerows(rows)
    return target, sum(len(rows) for _, rows in ledgers)


def write_comparison_csv(run: Path, items: list[dict]):
    target = run / "comparison.csv"
    fields = [
        "对照组", "名称", "平仓笔数", "胜率%", "净收益USDT", "期末权益USDT",
        "最大回撤%", "平均净R", "最长连赢", "最长连亏", "后两年净收益USDT",
        "后两年胜率%",
    ]
    with target.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in items:
            s = item["summary"]
            v = item["validation"]["engine_summary"] if item["validation"] else {}
            writer.writerow({
                "对照组": item["variant"], "名称": item["label"],
                "平仓笔数": s.get("closed_trades"), "胜率%": s.get("win_rate_percent"),
                "净收益USDT": s["net_mark_to_market"],
                "期末权益USDT": s.get("final_equity"),
                "最大回撤%": s.get("max_drawdown_percent_at_bar_close"),
                "平均净R": s.get("average_net_r"),
                "最长连赢": s.get("longest_winning_streak"),
                "最长连亏": s.get("longest_losing_streak"),
                "后两年净收益USDT": v.get("net_mark_to_market"),
                "后两年胜率%": v.get("win_rate_percent"),
            })
    return target


def percent(value):
    return f"{number(value)}%" if value is not None else "—"


def time_window(meta):
    start = datetime.fromtimestamp(meta["start_time"], timezone.utc)
    end = datetime.fromtimestamp(meta["end_time"], timezone.utc)
    return f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d}（UTC）"


def write_draft(run: Path, items: list[dict], comparison_csv: Path, ledger_count: int):
    meta = items[0]["result"]["meta"]
    symbol = meta["symbol"]
    interval = meta["interval"]
    period = time_window(meta)
    net_leader = max(items, key=lambda item: item["summary"]["net_mark_to_market"])
    rate_leader = max(items, key=lambda item: item["summary"]["win_rate_percent"] or 0)
    net = number(net_leader["summary"]["net_mark_to_market"], signed=True)
    rate = percent(rate_leader["summary"]["win_rate_percent"])
    headline = f"{net_leader['variant']} 组期末净收益最高，为 {net} USDT。"
    headline += f"{rate_leader['variant']} 组净胜率最高，为 {rate}。"
    rows = []
    for item in items:
        s = item["summary"]
        row = (
            f"| {item['variant']} | {item['label']} | {s.get('closed_trades', 0)} | "
            f"{percent(s['win_rate_percent'])} | {number(s['net_mark_to_market'], signed=True)} | "
            f"{percent(s['max_drawdown_percent_at_bar_close'])} | {number(s['average_net_r'], 3)} | "
            f"{s['longest_winning_streak']} / {s['longest_losing_streak']} |"
        )
        rows.append(row)
    if all(item["validation"] is not None for item in items):
        recent_window = time_window(items[0]["validation"]["meta"])
        recent_rows = []
        for item in items:
            v = item["validation"]["engine_summary"]
            recent_rows.append(
                f"| {item['variant']} | {v['closed_trades']} | {percent(v['win_rate_percent'])} | "
                f"{number(v['net_mark_to_market'], signed=True)} | "
                f"{percent(v['max_drawdown_percent_at_bar_close'])} |"
            )
        recent = f"""## 后两年独立回放 {{#recent span=12}}

{recent_window}。四组沿用相同的参数，从各自的初始资金起重新计算。

| 对照组 | 平仓笔数 | 净胜率 | 期末净收益 USDT | 最大回撤 |
| --- | --- | --- | --- | --- |
{chr(10).join(recent_rows)}

"""
    else:
        recent = ""
    sizing = meta["sizing"]
    fee = meta["costs"]["fee_percent_per_side"]
    slip = meta["costs"]["adverse_slippage_bps_per_side"] / 100
    open_count = sum(item["summary"]["open_trades"] for item in items)
    text = f"""# {symbol} 顺势突破四组对照回测 {{#trend-comparison}}

{headline}

@answer scope="{symbol} 永续 · {interval} · 趋势突破四组对照"
@meta locale=zh-CN style=clean
@source candles title="币安 ETHUSDT 永续小时行情" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/ETHUSDT/1h/

## 五年结果 {{#results span=12}}

{period}。净收益按期末收盘权益计算，包含未平仓头寸的估值。

| 对照组 | 规则 | 平仓笔数 | 净胜率 | 期末净收益 USDT | 最大回撤 | 平均净 R | 最长连赢 / 连亏 |
| --- | --- | --- | --- | --- | --- | --- | --- |
{chr(10).join(rows)}

@chart type=bar data={comparison_csv.name} x=对照组 y="净收益USDT" unit=USDT title="各组期末净收益"

胜率只统计已平仓交易。平均净 R 是每笔净盈亏除以初始风险金额后取平均。最大回撤按 1 小时收盘权益计算。

{recent}## 入场、退出和成本 {{#method span=12}}

已收盘的 4 小时 K 线给出交易方向。收盘在 EMA50 上方且 EMA50 向上时可做多，空头条件对称。1 小时收盘穿越肯特纳外轨后，于下一根开盘成交。外轨用 EMA20 加减 2 倍 Wilder ATR20。

初始止损距实际入场价 2 倍 ATR14，ATR 取信号 K 的值。多单持有期间，收盘低于 EMA20 时，在下一根开盘退出。空单条件对称。跳空越过止损时，以开盘价为撮合基准。

B 组要求 ADX14 至少为 20。C 组要求信号 K 的成交额达到前 20 根中位数的 1.2 倍。D 组同时检查两项。

每组本金 {number(meta['initial_capital'], 0)} USDT，每笔保证金 {number(sizing['value'], 0)} USDT，杠杆 {number(sizing['leverage'], 0)} 倍。手续费单边 {fee:g}%，不利滑点单边 {slip:g}%，价格按最小步长作不利取整。模拟成本包括手续费与固定滑点，资金费、盘口冲击和强平未计。

四组账单共 {ledger_count:,} 行，期末持仓合计 {open_count} 笔。数据为币安官方永续 K 线，区间结束时间排他。[](source:candles)
"""
    path = run / "comparison.archify.md"
    path.write_text(text, encoding="utf-8")
    return path


def finalize(run: Path, draft: Path):
    archify = Path.home() / ".agents/skills/archify/bin/archify.mjs"
    output = run / "comparison.html"
    command = ["node", str(archify), "finalize", "explainer", str(draft), str(output), "--json"]
    subprocess.run(command, cwd=run, check=True)
    return output


def write_index(run: Path):
    reviews = []
    for variant, label in VARIANTS.items():
        path = f"cases/{variant}/results/review/review.html"
        if not (run / path).is_file():
            raise FileNotFoundError(run / path)
        reviews.append(f'<a href="{path}" target="_blank">{variant} · {escape(label)}</a>')
    destination = run / "index.html"
    destination.write_text(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark light">
  <title>ETH 顺势回测</title>
  <style>
    body {{ margin: 0; display: flex; min-height: 100vh; flex-direction: column;
      font: 15px/1.5 system-ui, sans-serif; background: Canvas; color: CanvasText; }}
    nav {{ display: flex; flex-wrap: wrap; gap: .7rem 1rem; padding: .7rem 1rem;
      border-bottom: 1px solid color-mix(in srgb, CanvasText 20%, Canvas); }}
    a {{ color: LinkText; text-underline-offset: .18em; }}
    a:focus-visible {{ outline: 2px solid currentColor; outline-offset: .2em; }}
    iframe {{ display: block; width: 100%; flex: 1; min-height: 80vh; border: 0; }}
  </style>
</head>
<body>
  <nav aria-label="四组逐笔交易及下载">
    <a href="comparison.html" target="_blank">对照报告</a>
    {' '.join(reviews)}
    <a href="trade-ledger-all.csv" download>逐笔明细 CSV</a>
  </nav>
  <iframe src="comparison.html" title="四组回测对照"></iframe>
</body>
</html>
""",
        encoding="utf-8",
    )
    return destination


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    run = args.run_dir.resolve()
    items = [collect(run, variant) for variant in VARIANTS]
    csv_path = write_comparison_csv(run, items)
    ledger_path, count = write_ledger(run, items)
    draft = write_draft(run, items, csv_path, count)
    output = finalize(run, draft)
    index = write_index(run)
    print(json.dumps({"index": str(index), "comparison": str(output), "csv": str(csv_path),
                      "ledger": str(ledger_path), "rows": count}, ensure_ascii=False))


if __name__ == "__main__":
    main()
