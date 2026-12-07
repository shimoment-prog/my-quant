#!/usr/bin/env python3
"""Package the double Keltner trade chart and its Archify report."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from itertools import groupby, zip_longest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKILL = ROOT.parents[2] / "my-work-skill" / "strategy-backtest"
CHART_DECLARATION = (
    "    const LC=window.LightweightCharts,meta=data.meta,summary=data.summary,"
    "bars=data.candles,trades=data.trades,indicators=data.indicators||[];"
)
COMPACT_DECLARATION = """    const LC = window.LightweightCharts;
    const {meta, summary, trades, firstTime, intervalSeconds} = data;
    const timeAt = index => firstTime + intervalSeconds * index;
    const bars = data.candles.map(([open, high, low, close], index) => ({
      time: timeAt(index), open, high, low, close,
    }));
    const indicators = data.indicators.map(({values, ...indicator}) => ({
      ...indicator, values: values.map((value, index) => ({time: timeAt(index), value})),
    }));"""
OSCILLATOR_START = "let pane=panes[0];if(ind.pane==='oscillator'){"
OSCILLATOR_END = "panes.push(pane);}const series=pane.chart.addLineSeries("
DMI_START = """      let pane = panes[0];
      if (ind.pane === 'oscillator') {
        if (!dmiPane) {
          const box = document.createElement('section');
          box.className = 'review-oscillator';
          const heading = document.createElement('div');
          heading.className = 'text-small';
          const adx = indicators.find(indicator => indicator.id === 'adx');
          const paneTitle = adx ? 'DMI · +DI / −DI / ' + adx.name : 'DMI · +DI / −DI';
          heading.textContent = paneTitle;
          const node = document.createElement('div');
          node.className = 'review-oscillator-chart';
          node.setAttribute('role', 'img');
          node.setAttribute('aria-label', paneTitle + ' 指标窗');
          box.append(heading, node);
          q('eth-oscillator-panes').append(box);
          dmiPane = {chart: LC.createChart(node, options(node)), node, series: []};
          panes.push(dmiPane);
        }
        pane = dmiPane;
      }
      const series=pane.chart.addLineSeries("""


def replace_once(content, before, after):
    if content.count(before) != 1:
        raise ValueError(f"Chart template changed at {before[:100]}")
    return content.replace(before, after, 1)


def augment_chart(path, *, entry_dmi_length=None, dmi_pane=False, compact=False):
    chart = path.read_text(encoding="utf-8")
    chart = replace_once(chart, "蓝框：策略提供的信号 K（若有）",
                         "◆ 蓝轨触发　蓝框：橙轨关键 K　◆ 止损取值")
    chart = replace_once(
        chart,
        "visibleTrades.forEach(({t})=>{list.push({time:markerTime(t.entry_time)",
        """visibleTrades.forEach(({t})=>{
      if(t===trades[selectedIndex]){
        const position=t.direction==='long'?'belowBar':'aboveBar';
        const shared=t.stop_source_time===t.base_time;
        list.push({time:t.base_time,position,color:colors.blue,shape:'square',text:shared?'蓝轨触发 / 止损取值':'蓝轨触发',size:.7});
        if(t.stop_source_time!==t.base_time)
          list.push({time:t.stop_source_time,position,color:colors.orange,shape:'square',text:'止损取值',size:.7});
      }
      list.push({time:t.key_time""",
    )
    chart = replace_once(
        chart,
        "from:Math.max(-1,center-20)",
        "from:Math.max(-1,Math.min(center-20,logical(t.base_time)-8))",
    )
    chart = replace_once(chart, "策略信号 K", "橙轨关键 K")
    chart = replace_once(chart, "t.key_time===time||markerTime(t.entry_time)===time||",
                         "t.key_time===time||")
    chart = replace_once(
        chart,
        "· ${valid(t.key_time)?'信号K开盘 '+fmtDate(t.key_time)+' · ':''}入场",
        "· 蓝轨触发K ${fmtDate(t.base_time)} · 关键K ${fmtDate(t.key_time)} · 收盘入场",
    )
    chart = replace_once(
        chart,
        '<button id="eth-export-ledger" type="button">导出完整 CSV</button>',
        '<a id="eth-export-ledger" href="trade-ledger.csv" download>下载完整 CSV</a>',
    )
    lines = chart.splitlines(keepends=True)
    lines = [line for line in lines if "q('eth-export-ledger').addEventListener" not in line]
    chart = "".join(lines)
    chart = replace_once(
        chart,
        'id="eth-time-header">进场时间</th>',
        'id="eth-time-header">进场时间</th><th>平仓时间或区间</th>',
    )
    chart = replace_once(
        chart,
        "${esc(fmtDate(t.entry_time))}</td><td>${price(t.entry_price)}",
        "${esc(fmtDate(t.entry_time))}</td><td>${esc(valid(t.exit_time)?fmtDate(t.exit_time):"
        "valid(t.exit_bar_start)?fmtDate(t.exit_bar_start)+' ～ '+fmtDate(t.exit_bar_end):'—')}</td>"
        "<td>${price(t.entry_price)}",
    )
    chart = replace_once(chart, 'colspan="12">没有符合筛选的交易', 'colspan="13">没有符合筛选的交易')
    chart = replace_once(chart, 'colspan="7">全区间合计', 'colspan="8">全区间合计')
    chart = replace_once(chart, "${esc(t.exit_reason||'')}",
                         "${esc(({stop:'止损',target:'止盈',stop_gap:'跳空止损',target_gap:'跳空止盈'})[t.exit_reason]||'')}")
    if compact:
        chart = replace_once(chart, CHART_DECLARATION, COMPACT_DECLARATION)
    if dmi_pane:
        chart = replace_once(chart, "    const indicatorSeries=[];", "    const indicatorSeries=[];\n    let dmiPane;")
        start = chart.index(OSCILLATOR_START)
        end = chart.index(OSCILLATOR_END, start) + len(OSCILLATOR_END)
        chart = chart[:start] + "\n" + DMI_START + chart[end:]
        chart = replace_once(chart, "?'（独立窗）':''", "?'（DMI）':''")
    if entry_dmi_length is not None:
        adx_label = f"ADX{entry_dmi_length}"
        chart = replace_once(chart, '>进场时间</th><th>平仓时间或区间',
                             f'>进场时间</th><th>DI 差（按交易方向）</th><th>{adx_label}</th><th>平仓时间或区间')
        chart = replace_once(chart, '${esc(fmtDate(t.entry_time))}</td>',
                             '${esc(fmtDate(t.entry_time))}</td><td>${esc(t.entry_di_gap)}</td>'
                             '<td>${esc(t.entry_adx)}</td>')
        chart = replace_once(chart, 'colspan="13">没有符合筛选的交易', 'colspan="15">没有符合筛选的交易')
        chart = replace_once(chart, 'colspan="8">全区间合计', 'colspan="10">全区间合计')
        chart = replace_once(chart, '点击交易编号回到对应 K 线。',
                             f'点击交易编号回到对应 K 线。DI 差与 {adx_label} 取关键 K 收盘时的数值。'
                             '做多用 +DI 减 −DI，做空用 −DI 减 +DI。')
    path.write_text(chart, encoding="utf-8")


def attach_entry_indicators(result, values=None):
    """Format key candle values for the HTML table and the downloaded CSV."""
    trades = result["trades"]
    if values is None and any("di_gap" not in trade or "adx" not in trade for trade in trades):
        return False
    for trade in trades:
        gap, adx = trade.get("di_gap"), trade.get("adx")
        if values is not None and (gap is None or adx is None):
            plus, minus, adx_at_close = values[trade["key_time"]]
            sign = 1 if trade["direction"] == "long" else -1
            gap = sign * (plus - minus) if gap is None else gap
            adx = adx_at_close if adx is None else adx
        trade["entry_di_gap"] = "—" if gap is None else f"{gap:+.4f}"
        trade["entry_adx"] = "—" if adx is None else f"{adx:.4f}"
    return True


def write_indicator_ledger(source, target, trades, dmi_length):
    with source.open(encoding="utf-8-sig", newline="") as original, \
            target.open("w", encoding="utf-8-sig", newline="") as enriched:
        reader = csv.reader(original)
        writer = csv.writer(enriched)
        header = next(reader)
        position = header.index("进场时间") + 1
        writer.writerow(header[:position] + ["DI 差（按交易方向）", f"ADX{dmi_length}"] + header[position:])
        for row, trade in zip_longest(reader, trades):
            if row is None or trade is None or row[0] != str(trade["id"]):
                raise ValueError("逐笔账单的交易编号与指标记录不一致")
            writer.writerow(row[:position] + [trade["entry_di_gap"], trade["entry_adx"]] + row[position:])


def compact_chart(result):
    """Bundle an hourly view without repeating timestamps on every series."""
    meta = result["meta"]
    start, end = meta["start_time"], meta["end_time"]
    step = 3600
    times = range(start, end, step)
    candles = [bar for bar in result["candles"] if bar["time"] >= start]
    if len(candles) != len(times) or end % step != start % step:
        raise ValueError("正式期间 K 线数量不一致")
    if any(bar["time"] != time for bar, time in zip(candles, times)):
        raise ValueError("正式期间 K 线不连续")
    oscillators = {line["id"]: line for line in result["indicators"] if line["pane"] == "oscillator"}
    if set(oscillators) not in ({"dmi_plus", "dmi_minus"}, {"dmi_plus", "dmi_minus", "adx"}):
        raise ValueError("DMI 副图指标与配置不一致")
    threshold = meta["parameters"].get("adx_strict_max")
    if threshold is not None and oscillators.get("adx", {}).get("levels") != [threshold]:
        raise ValueError("ADX 副图缺少配置中的阈值线")
    indicators = []
    for indicator in result["indicators"]:
        points = [point for point in indicator["values"] if point["time"] >= start]
        if len(points) != len(times) or any(point["time"] != time for point, time in zip(points, times)):
            raise ValueError(f"指标时间与正式 K 线不一致，{indicator['id']}")
        indicators.append({**indicator, "values": [round(point["value"], 8) for point in points]})
    return {
        "meta": meta, "summary": result["summary"], "trades": result["trades"],
        "firstTime": start, "intervalSeconds": step,
        "candles": [[bar[key] for key in ("open", "high", "low", "close")] for bar in candles],
        "indicators": indicators,
    }


def longest_streaks(trades):
    def outcome(trade):
        net = trade["net_pnl"]
        return (net > 0) - (net < 0)

    closed = [trade for trade in trades if trade["status"] == "closed"]
    closed.sort(key=lambda trade: trade["exit_time"] if trade["exit_time"] is not None else trade["exit_bar_end"])
    longest = {1: [], -1: []}
    for direction, group in groupby(closed, key=outcome):
        rows = list(group)
        if direction and len(rows) > len(longest[direction]):
            longest[direction] = rows
    return longest


def draw_monthly_equity(output, months, currency):
    from PIL import Image, ImageDraw, ImageFont

    labels = [row["month"] for row in months]
    values = [row["equity"] for row in months]
    width = max(1440, 128 + 92 * len(labels))
    left, top, right, bottom = 106, 64, width - 78, 420
    minimum, maximum = min(values), max(values)
    target = max((maximum - minimum) / 7, 0.01)
    magnitude = 10 ** math.floor(math.log10(target))
    step = next(magnitude * factor for factor in (1, 2, 2.5, 5, 10) if magnitude * factor >= target)
    low = math.floor(minimum / step) * step
    high = max(low + step, math.ceil(maximum / step) * step)

    image = Image.new("RGB", (width, 500), "#f8fafc")
    draw = ImageDraw.Draw(image)
    font_path = Path("/System/Library/Fonts/Supplemental/Arial.ttf")
    font_name = str(font_path) if font_path.is_file() else "DejaVuSans.ttf"
    axis_font = ImageFont.truetype(font_name, 25)
    label_font = ImageFont.truetype(font_name, 24)
    ink, grid, blue = "#42536a", "#dbe3ed", "#2765ce"
    draw.text((left, 24), currency, font=axis_font, fill=ink)
    for tick in range(round((high - low) / step) + 1):
        value = low + tick * step
        y = bottom - tick * step / (high - low) * (bottom - top)
        draw.line((left, y, right, y), fill=grid, width=2)
        tick_text = f"{value:,.0f}" if step == int(step) else f"{value:,.2f}"
        draw.text((left - 15, y), tick_text, font=axis_font, fill=ink, anchor="rm")
    points = []
    for index, (label, value) in enumerate(zip(labels, values)):
        x = left + (right - left) * index / (len(labels) - 1) if len(labels) > 1 else (left + right) / 2
        y = bottom - (value - low) / (high - low) * (bottom - top)
        draw.line((x, top, x, bottom), fill=grid, width=1)
        draw.text((x, bottom + 24), label, font=label_font, fill=ink, anchor="mt")
        points.append((x, y))
    draw.line(points, fill=blue, width=5)
    for x, y in points:
        draw.ellipse((x - 7, y - 7, x + 7, y + 7), fill=blue, outline="#ffffff", width=2)
    image.save(output / "monthly-equity.png")


def write_explainer(output, result, audit):
    stats = result["engine_summary"]
    meta = result["meta"]
    start = datetime.fromtimestamp(meta["start_time"], timezone.utc).strftime("%Y-%m-%d")
    end = datetime.fromtimestamp(meta["end_time"], timezone.utc).strftime("%Y-%m-%d")
    with (output / "monthly-equity.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("月份", "账户权益"))
        writer.writerows((item["month"], f"{item['equity']:.2f}") for item in stats["monthly"])
    draw_monthly_equity(output, stats["monthly"], meta["currency"])
    streaks = longest_streaks(result["trades"])

    def describe_streak(rows, label):
        if not rows:
            return f"{label} 0 笔"
        total = sum(Decimal(str(trade["net_pnl"])) for trade in rows)
        first, last = rows[0]["id"], rows[-1]["id"]
        span = f"第 {first} 笔" if first == last else f"第 {first} 至 {last} 笔"
        return f"{label} {len(rows)} 笔（{span}，合计 {total:+,.2f} {meta['currency']}）"

    wins = describe_streak(streaks[1], "最长连赢")
    losses = describe_streak(streaks[-1], "最长连亏")
    start_dt = datetime.fromtimestamp(meta["start_time"], timezone.utc)
    end_dt = datetime.fromtimestamp(meta["end_time"] - 1, timezone.utc)
    direction_rows = []
    def formatted(value, pattern, suffix=""):
        return "—" if value is None else format(value, pattern) + suffix

    for key, label in (("long", "多单"), ("short", "空单")):
        s = stats[key]
        direction_rows.append(
            f"| {label} | {s['closed_trades']} | {s['winning_trades']} | "
            f"{formatted(s['win_rate_percent'], '.2f', '%')} | {s['net_pnl']:+,.2f} |"
        )
    directions = "\n".join(direction_rows)
    params, sizing = meta["parameters"], meta["sizing"]
    entry_filter = meta.get("execution", {}).get("entry_filter")
    entry_rule = f"{entry_filter}\n\n" if entry_filter else ""
    net = stats["net_mark_to_market"]
    title = f"{meta['strategy_name']} · {meta['symbol']} {meta['interval']}"
    main = f"""# {title} {{#double-keltner-result}}

本次回测净盈亏 **{net:+,.2f} USDT**，收益率 **{stats['return_percent']:+.2f}%**，期末权益 {stats['final_equity']:,.2f} USDT。

- 平仓 {stats['closed_trades']} 笔，{stats['winning_trades']} 赢、{stats['losing_trades']} 亏，净胜率 {formatted(stats['win_rate_percent'], '.2f', '%')}。
- 按每根K线收盘权益计算，最大回撤 {stats['max_drawdown_percent_at_bar_close']:.2f}%。
- {losses}。
- {wins}。

@answer scope="{meta['symbol']} 永续 · {meta['interval']} · {start} 到 {end} UTC"
@meta locale=zh-CN style=clean
@source binance-klines title="币安官方合约历史K线" url=https://data.binance.vision/?prefix=data/futures/um/monthly/klines/

## 双通道怎么产生交易？ {{#trade-rules}}

| 项目 | 多单 | 空单 |
| --- | --- | --- |
| 基础K | 收盘低于蓝下轨 | 收盘高于蓝上轨 |
| 后续关键K | 收涨且收盘高于橙下轨 | 收跌且收盘低于橙上轨 |
| 成交价 | 关键K收盘 | 关键K收盘 |
| 固定止损 | 基础K至关键K的最低价 | 基础K至关键K的最高价 |
| 固定止盈 | 进场价加一倍止损距离 | 进场价减一倍止损距离 |

中轨用收盘价 EMA{params['ema_length']}，宽度用 Wilder ATR{params['atr_length']}。橙轨按 {params['inner_multiplier']} 倍绘制三轨，蓝轨按 {params['outer_multiplier']} 倍绘制上下轨。

基础K和关键K都计入止损取值。空仓时寻找下一根或更晚的首根关键K。等待不限时，遇到反向蓝轨触发时改为等反向关键K。持仓与平仓所在K均跳过新信号。

{entry_rule}## 多单和空单分别赚亏多少？ {{#direction-result}}

| 方向 | 平仓 | 净盈利笔数 | 净胜率 | 净盈亏 USDT |
| --- | --- | --- | --- | --- |
{directions}

闭单毛盈亏 {stats['gross_pnl']:+,.2f} USDT，手续费 {stats['fees_paid']:,.2f} USDT。共 {stats['open_trades']} 笔期末持仓。净利润因子 {formatted(stats['profit_factor_net'], '.3f')}，日收益年化夏普 {formatted(stats['daily_sharpe_rf0'], '.2f')}。

## 账户资金变化 {{#account-equity span=12}}

@image path=monthly-equity.png alt="按月查看的账户权益折线图" caption="每个点取该月最后一根已覆盖 K 线的收盘权益。月份按 UTC 归属。"

区间首月从 {start_dt.month} 月 {start_dt.day} 日开始，末月截至 {end_dt.month} 月 {end_dt.day} 日。

每笔保证金 {sizing['value']:g} USDT，{sizing['leverage']:g} 倍杠杆。固定仓位按合约数量步长向下取整。单边手续费 {meta['costs']['fee_percent_per_side']:g}%，止盈止损的 1:1 使用扣费前距离。

## 如何核对成交和数据？ {{#audit-scope}}

行情来自币安官方归档。年度区间结束时间排他，另取 {meta['warmup_bars']} 根预热K线。[](source:binance-klines)

独立复算核对了 {audit['closed_trades_checked']} 笔闭单、{audit['indicator_points_checked']:,} 个通道点和 {audit['equity_points_checked']:,} 个收盘权益点。止盈止损从入场后的K线开始检查。K内触价平仓显示该K的时间区间。

开盘跳过止损按开盘价。若开盘在保护价之间且同K触及两侧，先计止损。本次双触 {stats['ambiguous_trades']} 笔。

额外滑点设为零。资金费和交易所强平未纳入。最远的计划止损距离为进场价的 {audit['max_stop_distance_percent']:.2f}%。
"""
    (output / "candidate.archify.md").write_text(main, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--result-dir", type=Path, help="Defaults to RUN_DIR/results")
    args = parser.parse_args()
    results = (args.result_dir or args.run_dir / "results").resolve()
    output = results / "review"
    output.mkdir(exist_ok=True)

    renderer_spec = importlib.util.spec_from_file_location("backtest_renderer", SKILL / "scripts/render_review.py")
    renderer = importlib.util.module_from_spec(renderer_spec)
    renderer_spec.loader.exec_module(renderer)
    result_path = results / "result.json"
    raw_result = result_path.read_bytes()
    result = renderer.validate_result(json.loads(raw_result))
    audit = json.loads((results / "audit.json").read_text())
    if audit["status"] != "pass" or audit["result_sha256"] != hashlib.sha256(raw_result).hexdigest():
        raise ValueError("审计文件必须对应当前回测结果")
    dmi_length = result["meta"]["parameters"].get("dmi_length")
    entry_indicators = dmi_length is not None and attach_entry_indicators(result)
    ledger = output / "trade-ledger.csv"
    if entry_indicators:
        with tempfile.TemporaryDirectory() as directory:
            plain_ledger = Path(directory) / "trade-ledger.csv"
            renderer.write_ledger(plain_ledger, result)
            write_indicator_ledger(plain_ledger, ledger, result["trades"], dmi_length)
    else:
        renderer.write_ledger(ledger, result)
    compact = dmi_length is not None and result["meta"]["interval"] == "1h"
    payload = compact_chart(result) if compact else result
    renderer.render_fragment(payload, output / "chart-fragment.html")
    augment_chart(output / "chart-fragment.html", entry_dmi_length=dmi_length if entry_indicators else None,
                  dmi_pane=dmi_length is not None, compact=compact)
    write_explainer(output, result, audit)

    report = output / "backtest-report.html"
    subprocess.run([shutil.which("node") or "node", str(renderer.resolve_archify()),
                    "finalize", "explainer", str(output / "candidate.archify.md"), str(report), "--json"],
                   cwd=output, check=True)
    meta = result["meta"]
    period = (f"{renderer.local_text(meta['start_time'], meta['timezone'])} — "
              f"{renderer.local_text(meta['end_time'], meta['timezone'])} · {meta['interval']} · {meta['market']}")
    with tempfile.TemporaryDirectory() as directory:
        shell_path = Path(directory) / "review-shell.html"
        shell_template = (SKILL / "assets/archify_review_shell.template.html").read_text(encoding="utf-8")
        shell_path.write_text(
            replace_once(shell_template, "selectView('chart');",
                         "selectView(location.hash === '#account-equity' ? 'report' : 'chart');"),
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(SKILL / "scripts/build_archify_review.py"),
             "--chart-fragment", str(output / "chart-fragment.html"), "--report", str(report), "--result", str(result_path),
             "--output", str(output / "review.html"), "--title", f"{meta['strategy_name']} · {meta['symbol']}",
             "--period-label", period, "--shell", str(shell_path)],
            check=True,
        )


if __name__ == "__main__":
    main()
