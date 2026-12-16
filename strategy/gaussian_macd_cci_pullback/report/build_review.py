#!/usr/bin/env python3
"""Package the Gaussian strategy results with the shared Archify review components."""

from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path


HERE = Path(__file__).resolve().parent
SKILL = HERE.parents[2].parent / "my-work-skill" / "strategy-backtest"
RESULTS = HERE.parent / "5m" / "results"
CHART_LIBRARY_TAG = '<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js"></script>'
COMPACT_DECLARATION = """    const LC = window.LightweightCharts;
    const {meta, summary, trades, firstTime, intervalSeconds} = data;
    const timeAt = index => firstTime + index * intervalSeconds;
    const bars = data.candles.map(([open, high, low, close], index) => ({
      time: timeAt(index), open, high, low, close,
    }));
    const indicators = data.indicators.map(({values, ...indicator}) => ({
      ...indicator,
      values: values.flatMap((value, index) => value === null ? [] : [{time: timeAt(index), value}]),
    }));"""
OSCILLATOR_PANES = """    const indicatorSeries = [];
    const oscillatorPanes = new Map();
    indicators.forEach((ind, index) => {
      let pane = panes[0];
      if (ind.pane === 'oscillator') {
        const name = ind.group || ind.name;
        if (!oscillatorPanes.has(name)) {
          const box = document.createElement('section');
          box.className = 'review-oscillator';
          const heading = document.createElement('div');
          heading.className = 'text-small';
          heading.textContent = name;
          const node = document.createElement('div');
          node.className = 'review-oscillator-chart';
          node.setAttribute('role', 'img');
          node.setAttribute('aria-label', name + ' 指标窗');
          box.append(heading, node);
          q('eth-oscillator-panes').append(box);
          pane = {chart: LC.createChart(node, options(node)), node, series: []};
          oscillatorPanes.set(name, pane);
          panes.push(pane);
        }
        pane = oscillatorPanes.get(name);
      }
      const values = valueMaps.get(ind.id);
      const histogram = ind.histogram === true;
      const settings = {color: colorFor(ind,index), priceLineVisible: false, lastValueVisible: !histogram};
      const series = histogram ? pane.chart.addHistogramSeries({...settings, base:0}) :
        pane.chart.addLineSeries({...settings, lineWidth:2, crosshairMarkerVisible:false});
      series.setData(bars.map(({time}) => {
        const value = values.get(time);
        if (!valid(value)) return {time};
        if (!histogram) return {time,value};
        return {time,value,color:value >= 0 ? '#238c76a6' : '#c6586ba6'};
      }));
      const levels = (ind.levels || []).filter(valid).map(level => series.createPriceLine({
        price:level, color:colors.muted, lineStyle:LC.LineStyle.Dashed, lineWidth:1, axisLabelVisible:true,
      }));
      pane.series.push({series,values});
      indicatorSeries.push({ind,index,series,levels});
    });"""


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Shared chart template changed at {old[:90]!r}")
    return text.replace(old, new, 1)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n",
                    encoding="utf-8")


def compact_chart(result):
    """Share the UTC time grid across candles and indicators in the offline page."""
    meta = result["meta"]
    interval = meta["interval"]
    interval_match = re.fullmatch(r"([1-9]\d*)([mh])", interval)
    if not interval_match:
        raise ValueError(f"The chart requires a minute or hour interval, got {interval!r}")
    amount, unit = interval_match.groups()
    step = int(amount) * {"m": 60, "h": 3600}[unit]
    start, end = meta["start_time"], meta["end_time"]
    times = range(start, end, step)
    candles = [bar for bar in result["candles"] if bar["time"] >= start]
    if (end - start) % step or len(candles) != len(times) or any(
        bar["time"] != time for bar, time in zip(candles, times)
    ):
        raise ValueError(f"The chart requires all closed candles on the {interval} time grid")
    indicators = []
    for indicator in result["indicators"]:
        config = {key: value for key, value in indicator.items() if key != "values"}
        points = {point["time"]: point["value"] for point in indicator["values"]}
        values = [round(points[time], 8) if time in points else None for time in times]
        if config["pane"] == "oscillator":
            key = config["id"].lower()
            if key in {"dif", "dea", "histogram", "hist", "macd", "macd_dif", "macd_dea", "macd_hist", "macd_histogram", "macd_signal", "signal"}:
                config["group"] = "MACD · DIF / DEA / 柱状图"
                config["histogram"] = "hist" in key or key == "macd"
                if key in {"dif", "macd_dif"}:
                    config["levels"] = [0]
            elif key.startswith("cci"):
                config["levels"] = [0]
        indicators.append({**config, "values": values})
    return {
        "meta": meta, "summary": result["summary"], "trades": result["trades"],
        "firstTime": start, "intervalSeconds": step, "indicators": indicators,
        "candles": [[bar[key] for key in ("open", "high", "low", "close")] for bar in candles],
    }


def format_value(value, pattern=".2f", suffix=""):
    return "—" if value is None else format(value, pattern) + suffix


def comparison_table(rows):
    headings = ("入场条件", "平仓笔数", "胜率", "净盈亏（USDT）", "期末权益（USDT）", "最大回撤", "利润因子")
    values = [
        [row["name"], str(row["trades"]), format_value(row["win_rate_pct"], ".2f", "%"),
         format_value(row["net_pnl"], "+,.2f"), format_value(row["final_equity"], ",.2f"),
         format_value(row["max_drawdown_pct"], ".2f", "%"), format_value(row["profit_factor"], ".3f")]
        for row in rows
    ]
    return headings, values


def comparison_markdown(rows):
    headings, values = comparison_table(rows)
    def row(cells):
        return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"
    table = "\n".join([row(headings), row(["---"] * len(headings)), *(row(cells) for cells in values)])
    return f"## 加入 MACD 后，结果怎样？ {{#macd-comparison}}\n\n{table}\n\n"


def comparison_html(rows, secondary_ledger):
    headings, values = comparison_table(rows)
    def row(tag, cells):
        return "<tr>" + "".join(f"<{tag}>{escape(cell)}</{tag}>" for cell in cells) + "</tr>"
    table = row("th", headings) + "</thead><tbody>" + "".join(row("td", cells) for cells in values)
    data_url = "data:text/csv;charset=utf-8;base64," + base64.b64encode(secondary_ledger.read_bytes()).decode("ascii")
    return (
        '<section aria-label="MACD 过滤对比"><h3>MACD 过滤对比</h3>'
        '<div class="review-ledger-scroll" tabindex="0"><table class="table"><thead>' + table +
        '</tbody></table></div><a href="' + data_url +
        '" download="trade-ledger-without-macd.csv">下载无 MACD 过滤的逐笔账单</a></section>'
    )


def render_chart(renderer, result, comparison, secondary_ledger, path):
    assets = renderer.ROOT / "assets"
    html = (assets / "trade_chart.template.html").read_text(encoding="utf-8")
    library = (assets / "chart_assets" / "lightweight-charts-4.2.3.js").read_text(encoding="utf-8")
    html = replace_once(html, CHART_LIBRARY_TAG, "<script>\n" + library.replace("</script", "<\\/script") + "\n</script>")
    html = replace_once(html, "__TRADE_DATA_JSON__", renderer.json_script(compact_chart(result)))
    html = replace_once(html,
                        "    const LC=window.LightweightCharts,meta=data.meta,summary=data.summary,bars=data.candles,trades=data.trades,indicators=data.indicators||[];",
                        COMPACT_DECLARATION)
    start = html.index("    const indicatorSeries=[];")
    end = html.index("    const result=t=>", start)
    html = html[:start] + OSCILLATOR_PANES + "\n" + html[end:]
    html = replace_once(html, "?'（独立窗）':''", "?'（'+esc(ind.group?'MACD':'副图')+'）':''")
    html = replace_once(html, "  <section id=\"eth-trade-ledger\"", comparison_html(comparison, secondary_ledger) +
                        '\n  <section id="eth-trade-ledger"')
    # Avoid creating SVG nodes for every trade each time the user drags a small chart window.
    html = replace_once(html, "const a=Math.min(start,finish),w=", "if(Math.max(start,finish)<0||Math.min(start,finish)>plotRight)return;const a=Math.min(start,finish),w=")
    if len(html.encode("utf-8")) >= 16_000_000:
        raise ValueError("The inline chart exceeded the shared review's 16 MB limit")
    path.write_text(html, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--skill", type=Path, default=SKILL)
    args = parser.parse_args()
    sys.path.insert(0, str(args.skill.resolve() / "scripts"))
    import render_review as renderer

    inputs = args.results.resolve()
    output = (args.output or inputs / "review").resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("--output must be new or empty")
    result = renderer.validate_result(read_json(inputs / "result.json"))
    secondary = renderer.validate_result(read_json(inputs / "result-without-macd.json"))
    comparison = read_json(inputs / "comparison.json")
    if len(comparison) != 2:
        raise ValueError("Expected the MACD strategy and one comparison run")
    for row, record in zip(comparison, (result, secondary)):
        if row["trades"] != record["summary"]["closed_trades"]:
            raise ValueError("Comparison count differs from validated trade records")

    output.mkdir(parents=True, exist_ok=True)
    ledger = output / "trade-ledger.csv"
    secondary_ledger = output / "trade-ledger-without-macd.csv"
    renderer.write_ledger(ledger, result)
    renderer.write_ledger(secondary_ledger, secondary)
    renderer.write_report(output, result)
    draft = output / "candidate.archify.md"
    text = draft.read_text(encoding="utf-8")
    panel = "## 账户资金变化 {#account-equity span=12}"
    text = replace_once(text, panel, comparison_markdown(comparison) + panel)
    draft.write_text(text, encoding="utf-8")
    fragment = output / "chart-fragment.html"
    report = output / "backtest-report.html"
    render_chart(renderer, result, comparison, secondary_ledger, fragment)

    archify = renderer.resolve_archify()
    node = shutil.which("node")
    if not node:
        raise ValueError("Node.js is required to finalize the Archify report")
    subprocess.run([node, str(archify), "finalize", "explainer", str(draft), str(report), "--json"], cwd=output, check=True)
    meta = result["meta"]
    zone = meta["timezone"]
    start = renderer.local_text(meta["start_time"], zone)
    end = renderer.local_text(meta["end_time"], zone)
    review = output / "review.html"
    validated = output / "validated-result.json"
    write_json(validated, result)
    subprocess.run([
        sys.executable, str(renderer.ROOT / "scripts" / "build_archify_review.py"),
        "--chart-fragment", str(fragment), "--report", str(report), "--output", str(review),
        "--title", f"{meta['strategy_name']} · {meta['symbol']}",
        "--period-label", f"{start} — {end} · {meta['interval']} · {meta['market']}",
        "--result", str(validated),
    ], check=True)
    write_json(output / "summary.json", result["summary"])


if __name__ == "__main__":
    main()
