#!/usr/bin/env python3
"""Build the shared Archify review with compact full-window charts and a factor ledger."""

import argparse
import csv
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys

SKILL = Path(__file__).resolve().parents[3] / 'my-work-skill' / 'strategy-backtest'
sys.path.insert(0, str(SKILL / 'scripts'))
import render_review as review

FACTOR_COLUMNS = {
    'ADX14': 'adx',
    '相对成交额': 'relative_quote_volume',
    '信号ATR14': 'signal_atr',
    '初始风险USDT': 'initial_risk_amount',
    '净R': 'net_r',
    '平仓原因': 'exit_reason',
}
EXIT_LABELS = {
    'stop': '盘中止损', 'stop_gap': '开盘止损', 'midline': '中轨退出',
    'middle_exit': '中轨退出', 'open': '期末持仓',
}


def add_factors(path, trades):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.reader(stream)
        header = next(reader)
        rows = list(reader)
    if [row[0] for row in rows] != [str(trade['id']) for trade in trades]:
        raise ValueError('Trade ledger IDs differ from the calculated trades')
    with io.StringIO(newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow([*header, *FACTOR_COLUMNS])
        for row, trade in zip(rows, trades):
            extra = [trade.get(key) for key in FACTOR_COLUMNS.values()]
            if extra[-1]:
                extra[-1] = EXIT_LABELS.get(extra[-1], extra[-1])
            writer.writerow([*row, *extra])
        ledger = stream.getvalue()
    path.write_text(ledger, encoding='utf-8-sig')
    return ledger


def compact_payload(result):
    bars = result['candles']
    first = bars[0]['time']
    if any(bar['time'] != first + index * 3600 for index, bar in enumerate(bars)):
        raise ValueError('Hourly review requires contiguous bars')
    lines = []
    for line in result['indicators']:
        values = [None] * len(bars)
        for point in line['values']:
            offset = point['time'] - first
            if offset % 3600 or not 0 <= offset // 3600 < len(bars):
                raise ValueError(f"Off-grid indicator {line['id']}")
            values[offset // 3600] = round(point['value'], 8)
        lines.append({**line, 'values': values})
    return {
        'meta': {k: v for k, v in result['meta'].items() if k != 'data_source_metadata'},
        'summary': result['summary'],
        'trades': result['trades'],
        'firstTime': first,
        'candles': [[bar[k] for k in ('open', 'high', 'low', 'close')] for bar in bars],
        'indicators': lines,
    }


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f'Expected one trade chart template marker {before!r}')
    return text.replace(before, after)


def render_chart(result, chart_path, ledger):
    review.render_fragment(compact_payload(result), chart_path)
    chart = chart_path.read_text()
    chart = replace_once(chart,
        '    const LC=window.LightweightCharts,meta=data.meta,summary=data.summary,bars=data.candles,trades=data.trades,indicators=data.indicators||[];',
        '''    const LC = window.LightweightCharts;
    const {meta, summary, trades} = data;
    const timeAt = index => data.firstTime + index * 3600;
    const bars = data.candles.map(([open, high, low, close], index) => ({
      time: timeAt(index), open, high, low, close,
    }));
    const indicators = data.indicators.map(({values, ...indicator}) => ({
      ...indicator,
      values: values.map((value, index) => ({time: timeAt(index), value})),
    }));''')
    chart = replace_once(chart, '<th>平仓价</th>', '<th>平仓时间或区间</th><th>平仓价</th><th>ADX14</th><th>相对成交额</th><th>净 R</th>')
    chart = replace_once(chart, '${price(t.target)}</td><td>${price(t.exit_price)}</td>',
                          '''${price(t.target)}</td><td>${valid(t.exit_time) ? fmtDate(t.exit_time) :
        valid(t.exit_bar_start) ? fmtDate(t.exit_bar_start) + ' ～ ' + fmtDate(t.exit_bar_end) : '—'}</td><td>${price(t.exit_price)}</td><td>${fmt(t.adx)}</td><td>${fmt(t.relative_quote_volume, 3)}</td><td>${fmt(t.net_r, 3)}</td>''')
    chart = replace_once(chart, 'colspan="12">没有符合筛选的交易', 'colspan="16">没有符合筛选的交易')
    chart = replace_once(chart, 'colspan="7">全区间合计', 'colspan="11">全区间合计')
    chart = replace_once(chart, "${esc(t.exit_reason||'')}", "${esc(" + review.json_script(EXIT_LABELS) + "[t.exit_reason] || t.exit_reason || '')}")
    old_export = next(line for line in chart.splitlines() if "q('eth-export-ledger').addEventListener" in line)
    chart = replace_once(chart, old_export, f'''    q('eth-export-ledger').addEventListener('click', () => {{
      const csv = {review.json_script(chr(0xFEFF) + ledger)};
      const url = URL.createObjectURL(new Blob([csv], {{type: 'text/csv;charset=utf-8'}}));
      const link = document.createElement('a');
      link.href = url;
      link.download = `ETHUSDT-${{meta.variant}}-trade-ledger.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }});''')
    chart_path.write_text(chart, encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('result', type=Path)
    args = parser.parse_args()
    result_path = args.result.resolve()
    result = review.validate_result(json.loads(result_path.read_bytes()))
    output = result_path.parent / 'review'
    output.mkdir()
    ledger = output / 'trade-ledger.csv'
    review.write_ledger(ledger, result)
    enriched = add_factors(ledger, result['trades'])
    review.write_report(output, result)
    chart_path = output / 'chart-fragment.html'
    render_chart(result, chart_path, enriched)
    report = output / 'backtest-report.html'
    subprocess.run([shutil.which('node') or 'node', str(review.resolve_archify()),
                    'finalize', 'explainer', str(output / 'candidate.archify.md'),
                    str(report), '--json'], cwd=output, check=True)
    meta = result['meta']
    period = (f"{review.local_text(meta['start_time'], meta['timezone'])} — "
              f"{review.local_text(meta['end_time'], meta['timezone'])} · {meta['interval']} · {meta['market']}")
    subprocess.run([sys.executable, str(SKILL / 'scripts/build_archify_review.py'),
                    '--chart-fragment', str(chart_path), '--report', str(report),
                    '--output', str(output / 'review.html'), '--title', meta['strategy_name'] + ' · ' + meta['symbol'],
                    '--period-label', period, '--result', str(result_path)], check=True)


if __name__ == '__main__':
    main()
