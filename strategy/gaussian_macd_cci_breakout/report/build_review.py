#!/usr/bin/env python3
"""Package the Gaussian strategy results with the shared Archify review components."""

from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import tempfile
import sys
from html import escape
from pathlib import Path


HERE = Path(__file__).resolve().parent
SKILL = HERE.parents[2].parent / "my-work-skill" / "strategy-backtest"
RESULTS = HERE.parent / "15m" / "results"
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
    const mids=valueMaps.get("mid");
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
      series.setData(bars.map(({time},i) => {
        const value = values.get(time);
        if (!valid(value)) return {time};
        const prevTime=bars[i-1]?.time;
        if(ind.pane==='price'){
          const rising=mids.get(time)>mids.get(prevTime);
          return {time,value,color: ind.id==='mid'?(rising?'#1dc994':'#ee596f'):(rising?'#219b75':'#bd415d')};
        }
        if (!histogram) return {time,value};
        return {time,value,color:value >= 0 ? (value>values.get(prevTime)?'#23b990':'#167759'):(value<values.get(prevTime)?'#ef5268':'#ad3747')};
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
    path.write_text(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8"
    )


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
    if (
        (end - start) % step
        or len(candles) != len(times)
        or any(bar["time"] != time for bar, time in zip(candles, times))
    ):
        raise ValueError(f"The chart requires all closed candles on the {interval} time grid")
    indicators = []
    for indicator in result["indicators"]:
        config = {key: value for key, value in indicator.items() if key != "values"}
        points = {point["time"]: point["value"] for point in indicator["values"]}
        values = [round(points[time], 8) if time in points else None for time in times]
        if config["pane"] == "oscillator":
            key = config["id"].lower()
            if key in {
                "dif",
                "dea",
                "histogram",
                "hist",
                "macd",
                "macd_dif",
                "macd_dea",
                "macd_hist",
                "macd_histogram",
                "macd_signal",
                "signal",
            }:
                config["group"] = "MACD 4C · DIF 12 / 26"
                config["histogram"] = key == "dif"
                if key in {"dif", "macd_dif"}:
                    config["levels"] = [0]
            elif key.startswith("cci"):
                config["levels"] = config.get("levels") or [-200, 0, 200]
        indicators.append({**config, "values": values})
    return {
        "meta": meta,
        "summary": result["summary"],
        "trades": result["trades"],
        "firstTime": start,
        "intervalSeconds": step,
        "indicators": indicators,
        "candles": [[bar[key] for key in ("open", "high", "low", "close")] for bar in candles],
    }


def format_value(value, pattern=".2f", suffix=""):
    return "—" if value is None else format(value, pattern) + suffix


def comparison_table(rows):
    headings = ("方案", "平仓笔数", "胜率", "净盈亏（USDT）", "期末权益（USDT）", "最大回撤", "利润因子")
    values = [
        [
            row["name"],
            str(row["trades"]),
            format_value(row["win_rate_pct"], ".2f", "%"),
            format_value(row["net_pnl"], "+,.2f"),
            format_value(row["final_equity"], ",.2f"),
            format_value(row["max_drawdown_pct"], ".2f", "%"),
            format_value(row["profit_factor"], ".3f"),
        ]
        for row in rows
    ]
    return headings, values


def comparison_markdown(rows):
    headings, values = comparison_table(rows)

    def row(cells):
        return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"

    table = "\n".join([row(headings), row(["---"] * len(headings)), *(row(cells) for cells in values)])
    return f"## 加码能提高收益吗？ {{#entry-comparison}}\n\n{table}\n\n"


def comparison_html(rows, secondary_ledger):
    headings, values = comparison_table(rows)
    dynamic = "by_exit" in rows[0]
    title = "首单退出方式对比" if dynamic else "加码与只做首单对比"
    download = "下载原首单 1R 逐笔账单" if dynamic else "下载只做首单的逐笔账单"

    def row(tag, cells):
        return "<tr>" + "".join(f"<{tag}>{escape(cell)}</{tag}>" for cell in cells) + "</tr>"

    table = row("th", headings) + "</thead><tbody>" + "".join(row("td", cells) for cells in values)
    if secondary_ledger is None:
        return (
            '<section aria-label="三组止盈目标对比"><h3>三组止盈目标对比</h3>'
            '<div class="review-ledger-scroll" tabindex="0"><table class="table"><thead>'
            + table + '</tbody></table></div></section>'
        )
    data_url = "data:text/csv;charset=utf-8;base64," + base64.b64encode(secondary_ledger.read_bytes()).decode(
        "ascii"
    )
    return (
        f'<section aria-label="{title}"><h3>{title}</h3>'
        '<div class="review-ledger-scroll" tabindex="0"><table class="table"><thead>'
        + table
        + '</tbody></table></div><a href="'
        + data_url
        + f'" download="trade-ledger-base.csv">{download}</a></section>'
    )


def render_chart(renderer, result, comparison, secondary_ledger, path, *, macd=None):
    assets = renderer.ROOT / "assets"
    html = (assets / "trade_chart.template.html").read_text(encoding="utf-8")
    library = (assets / "chart_assets" / "lightweight-charts-4.2.3.js").read_text(encoding="utf-8")
    html = replace_once(
        html, CHART_LIBRARY_TAG, "<script>\n" + library.replace("</script", "<\\/script") + "\n</script>"
    )
    data = compact_chart(result)
    if macd is not None:
        import macd_display
        macd_display.augment_chart(data, macd)
    html = replace_once(html, "__TRADE_DATA_JSON__", renderer.json_script(data))
    html = replace_once(
        html,
        "    const LC=window.LightweightCharts,meta=data.meta,summary=data.summary,bars=data.candles,trades=data.trades,indicators=data.indicators||[];",
        COMPACT_DECLARATION,
    )
    start = html.index("    const indicatorSeries=[];")
    end = html.index("    const result=t=>", start)
    html = html[:start] + OSCILLATOR_PANES + "\n" + html[end:]
    html = replace_once(html, "?'（独立窗）':''", "?'（'+esc(ind.group?'MACD':'副图')+'）':''")
    html = replace_once(
        html,
        '  <section id="eth-trade-ledger"',
        comparison_html(comparison, secondary_ledger) + '\n  <section id="eth-trade-ledger"',
    )
    # Avoid creating SVG nodes for every trade each time the user drags a small chart window.
    html = replace_once(
        html,
        "const a=Math.min(start,finish),w=",
        "if(Math.max(start,finish)<0||Math.min(start,finish)>plotRight)return;const a=Math.min(start,finish),w=",
    )
    html = html.replace("#${esc(t.id)} ${t.direction", "#${esc(t.id)} ${esc(t.phase)} · ${t.direction")
    html = html.replace("#${t.id} ${t.direction", "#${t.id} ${t.phase} · ${t.direction")
    html = html.replace("t.entry_time),position:t.direction", "t.key_time),position:t.direction")
    html = html.replace("text:`#${t.id}${t.direction", "text:`#${t.id} ${t.phase} ${t.direction")
    html = html.replace(
        "['编号','方向',",
        "['编号','方向','轮次','信号收盘价','DIF','前一根DIF','CCI','前一根CCI','前置极值CCI',",
    )
    html = html.replace(
        "[t.id,t.direction,fmtDate",
        "[t.id,t.direction,t.phase,t.reference,t.key_dif,t.previous_dif,t.key_cci,t.previous_cci,t.extreme_cci,fmtDate",
    )
    html = html.replace("center-20", "center-42")
    if macd is not None:
        html = macd_display.enhance_template(html, replace_once)
    if result["meta"].get("exit_rule") in ("cci_dif_turn", "cci_fixed_rr"):
        import first_display

        html = first_display.enhance(html, replace_once, path.with_name("trade-ledger.csv"),
                                     fixed_rr=result["meta"].get("reward_risk"))
    if len(html.encode("utf-8")) >= 16_000_000:
        raise ValueError("The inline chart exceeded the shared review's 16 MB limit")
    path.write_text(html, encoding="utf-8")


def enrich(path, payload):
    import csv

    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    keys = [
        "phase",
        "reference",
        "key_dif",
        "previous_dif",
        "key_cci",
        "previous_cci",
        "extreme_cci",
        "exit_reason",
        "net_pnl",
    ]
    rows[0][2:2] = [
        "轮次",
        "信号收盘价",
        "DIF",
        "前一根DIF",
        "CCI",
        "前一根CCI",
        "前置极值CCI",
        "出场原因",
        "净盈亏 USDT",
    ]
    if payload["trades"] and "key_dea" in payload["trades"][0]:
        keys.extend(["key_dea", "previous_dea", "key_hist", "previous_hist", "macd_cross"])
        rows[0][11:11] = ["DEA", "前一根DEA", "MACD柱", "前一根MACD柱", "交叉"]
    assert len(rows) == len(payload["trades"]) + 1
    for row, t in zip(rows[1:], payload["trades"]):
        row[2:2] = [round(t[k], 9) if isinstance(t[k], float) else t[k] for k in keys]
    if payload["meta"].get("exit_rule") in ("cci_dif_turn", "cci_fixed_rr"):
        import first_display

        first_display.exit_columns(rows, payload["trades"], fixed_rr=payload["meta"].get("reward_risk"))
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        csv.writer(fh).writerows(rows)


def details(comp):
    s, b = comp
    a = s["additions"]
    out = [
        "两种方案各自独立运行。加码持仓可能跨过下一轮信号，首单笔数因此不同。",
        "",
        "## 哪些交易影响了收益？ {#by-stage span=12}",
        "",
        "| 交易类别 | 已平仓 | 净胜率 | 毛盈亏 | 手续费 | 净付资金费 | 净盈亏 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    groups = list(zip(["首单", "加码一", "加码二", "加码三"], s["by_stage"]))
    groups += [("加码合计", a), ("全部多单", s["by_side"]["long"]), ("全部空单", s["by_side"]["short"])]
    for label, r in groups:
        out.append(
            f"| {label} | {r['trades']} | {r['win_rate_pct']:.2f}% | {r['gross_pnl']:+,.2f} | {r['fees']:,.2f} | {r['funding_paid_net']:+,.2f} | {r['net_pnl']:+,.2f} |"
        )
    out.extend(
        [
            "",
            "金额单位为 USDT。毛盈亏已包含执行滑点，净付资金费为负表示收到资金费。轮次和方向分别汇总，不能重复相加。",
            "",
            f"相较只做首单，加码版净胜率变化 {s['win_rate_pct'] - b['win_rate_pct']:+.2f} 个百分点，期末权益差额 {s['final_equity'] - b['final_equity']:+,.2f} USDT。",
            "",
            "",
        ]
    )
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--refresh-chart", action="store_true", help="Repackage an existing 15m review without changing the analysis or trades")
    parser.add_argument("--skill", type=Path, default=SKILL)
    args = parser.parse_args()
    sys.path.insert(0, str(args.skill.resolve() / "scripts"))
    import render_review as renderer

    inputs = args.results.resolve()
    output = (args.output or inputs / "review").resolve()
    if args.refresh_chart and not (output / "review.manifest.json").is_file():
        raise ValueError("No existing review to refresh")
    if not args.refresh_chart and output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("--output must be new or empty")
    result = renderer.validate_result(read_json(inputs / "result.json"))
    rule = result["meta"].get("exit_rule")
    if rule == "cci_fixed_rr":
        source = inputs.parents[2] / "results"
        secondary = None
        comparison = read_json(inputs.parent / "comparison.json")
        if result["meta"]["simulation"] not in comparison or comparison != result["meta"]["comparison"]:
            raise ValueError("Stale CCI/R comparison")
    else:
        source = inputs.parent.parent / "results" if rule == "cci_dif_turn" else inputs
        secondary = renderer.validate_result(read_json(source / "result-base.json"))
        comparison = read_json(inputs / "comparison.json")
        if len(comparison) != 2:
            raise ValueError("Expected the breakout strategy and one comparison run")
        for row, record in zip(comparison, (result, secondary)):
            if row["trades"] != record["summary"]["closed_trades"]:
                raise ValueError("Comparison count differs from validated trade records")

    output.mkdir(parents=True, exist_ok=True)
    import macd_display

    macd = macd_display.calculate(source, result)
    chart_result = macd_display.enrich_trades(result, macd)
    report = output / "backtest-report.html"
    validated = output / "validated-result.json"
    if args.refresh_chart:
        if read_json(validated) != result:
            raise ValueError("Backtest differs from the validated review")
        if not report.is_file():
            raise ValueError("Missing original review report")
    with tempfile.TemporaryDirectory(dir=output) as temp:
        stage = Path(temp)
        ledger = stage / "trade-ledger.csv"
        ledgers = {ledger: chart_result}
        secondary_ledger = None
        if secondary is not None:
            secondary_ledger = stage / "trade-ledger-base.csv"
            ledgers[secondary_ledger] = macd_display.enrich_trades(secondary, macd)
        for path, payload in ledgers.items():
            renderer.write_ledger(path, payload)
            enrich(path, payload)
        fragment = stage / "chart-fragment.html"
        render_chart(renderer, chart_result, comparison, secondary_ledger, fragment, macd=macd)
        for path in (*ledgers, fragment):
            path.replace(output / path.name)
    if not args.refresh_chart:
        build_analysis(renderer, output, result, comparison)
        write_json(validated, result)
        write_json(output / "summary.json", result["summary"])
    package_review(renderer, output, result)


def build_analysis(renderer, output, result, comparison):
    draft = output / "candidate.archify.md"
    if result["meta"].get("exit_rule") in ("cci_dif_turn", "cci_fixed_rr"):
        import first_display

        text = first_display.analysis(renderer, output, result, comparison)
    else:
        renderer.write_report(output, result)
        text = draft.read_text(encoding="utf-8")
        panel = "## 账户资金变化 {#account-equity span=12}"
        text = replace_once(text, panel, comparison_markdown(comparison) + details(comparison) + panel)
        text = text.replace("策略回测与逐笔交易账单", "ETHUSDT · 高斯通道顺势突破与加码")
        text = text.replace("其他成本", "资金费")
    draft.write_text(text, encoding="utf-8")
    report = output / "backtest-report.html"

    archify = renderer.resolve_archify()
    node = shutil.which("node")
    if not node:
        raise ValueError("Node.js is required to finalize the Archify report")
    subprocess.run(
        [node, str(archify), "finalize", "explainer", str(draft), str(report), "--json"],
        cwd=output,
        check=True,
    )


def package_review(renderer, output, result):
    fragment = output / "chart-fragment.html"
    report = output / "backtest-report.html"
    meta = result["meta"]
    zone = meta["timezone"]
    start = renderer.local_text(meta["start_time"], zone)
    end = renderer.local_text(meta["end_time"], zone)
    review = output / "review.html"
    validated = output / "validated-result.json"
    shell_args = []
    if meta.get("exit_rule") == "cci_fixed_rr":
        import first_display

        shell = output / "rr-shell.html"
        template = (renderer.ROOT / "assets/archify_review_shell.template.html").read_text()
        shell.write_text(first_display.rr_shell(template, meta, replace_once))
        shell_args = ["--shell", str(shell)]
    subprocess.run(
        [
            sys.executable,
            str(renderer.ROOT / "scripts" / "build_archify_review.py"),
            *shell_args,
            "--chart-fragment",
            str(fragment),
            "--report",
            str(report),
            "--output",
            str(review),
            "--title",
            f"{meta['strategy_name']} · {meta['symbol']}",
            "--period-label",
            f"{start} — {end} · {meta['interval']} · {meta['market']}",
            "--result",
            str(validated),
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
