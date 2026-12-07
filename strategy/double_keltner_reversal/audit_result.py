#!/usr/bin/env python3
"""Audit the adapter against a separate Decimal replay of the source candles."""

import argparse
import csv
import hashlib
import json
from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INDICATOR_TOLERANCE = 1e-8
MONEY_TOLERANCE = 1e-7
DMI_FIELDS = ('dmi_plus', 'dmi_minus', 'adx')


def decimal(value):
    return Decimal(str(value))


def utc(text):
    return int(datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp())


def interval_seconds(interval):
    return int(interval[:-1]) * {'m': 60, 'h': 3600, 'd': 86400}[interval[-1]]


def nearest(price, tick):
    return (price / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick


def read_candles(path, begin, end, seconds):
    bars = []
    with path.open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            bar = {key: decimal(row[key]) for key in ('open', 'high', 'low', 'close', 'volume')}
            time = int(row['open_time_ms']) // 1000
            assert int(row['open_time_ms']) == time * 1000
            assert int(row['close_time_ms']) == (time + seconds) * 1000 - 1
            assert 0 < bar['low'] <= min(bar['open'], bar['close'])
            assert max(bar['open'], bar['close']) <= bar['high']
            assert bar['volume'] >= 0
            bars.append({'time': time, **bar})
    assert [bar['time'] for bar in bars] == list(range(begin, end, seconds))
    return bars


def indicators(bars, parameters):
    ema_length = parameters.get('ema_length', parameters.get('length', 50))
    atr_length = parameters.get('atr_length', parameters.get('length', 50))
    inner = decimal(parameters.get('inner_multiplier', 2.75))
    outer = decimal(parameters.get('outer_multiplier', 3.75))
    ema = bars[0]['close']
    atr = None
    seed = []
    previous = ema
    series = []
    for bar in bars:
        ema += (bar['close'] - ema) * 2 / (ema_length + 1)
        tr = max(bar['high'], previous) - min(bar['low'], previous)
        previous = bar['close']
        if atr is None:
            seed.append(tr)
            if len(seed) == atr_length:
                atr = sum(seed) / atr_length
        else:
            atr += (tr - atr) / atr_length
        row = {'middle': ema, 'atr': atr}
        if atr is not None:
            row.update(inner_upper=ema + inner * atr, inner_lower=ema - inner * atr,
                       outer_upper=ema + outer * atr, outer_lower=ema - outer * atr)
        series.append(row)
    if parameters.get('dmi_length') is not None:
        for row, directional in zip(series, dmi_points(bars, parameters['dmi_length'])):
            row.update(zip(DMI_FIELDS, directional))
    return series


def dmi_points(bars, length):
    """Recompute Wilder directional indicators directly from decimal OHLC."""
    atr = plus_dm = minus_dm = Decimal(0)
    adx = adx_seed = Decimal(0)
    dx_count = 0
    previous = bars[0]
    for i, bar in enumerate(bars, 1):
        true_range = max(bar['high'], previous['close']) - min(bar['low'], previous['close'])
        upward = bar['high'] - previous['high']
        downward = previous['low'] - bar['low']
        changes = (
            true_range,
            upward if upward > max(downward, 0) else Decimal(0),
            downward if downward > max(upward, 0) else Decimal(0),
        )
        previous = bar
        if i <= length:
            atr, plus_dm, minus_dm = (current + change for current, change in
                                      zip((atr, plus_dm, minus_dm), changes))
        else:
            atr, plus_dm, minus_dm = ((current * (length - 1) + change) / length
                                      for current, change in zip((atr, plus_dm, minus_dm), changes))
        if i < length:
            yield None, None, None
            continue
        if i == length:
            atr, plus_dm, minus_dm = (value / length for value in (atr, plus_dm, minus_dm))
        plus_di = plus_dm * 100 / atr if atr else Decimal(0)
        minus_di = minus_dm * 100 / atr if atr else Decimal(0)
        total = plus_di + minus_di
        dx = abs(plus_di - minus_di) * 100 / total if total else Decimal(0)
        dx_count += 1
        if dx_count <= length:
            adx_seed += dx
            if dx_count == length:
                adx = adx_seed / length
        else:
            adx = (adx * (length - 1) + dx) / length
        yield plus_di, minus_di, adx if dx_count >= length else None


def exit_at(bar, position):
    """Apply separate open and in-range decisions to the bar after entry."""
    side, stop, target = (position[k] for k in ('side', 'stop', 'target'))
    if side * (bar['open'] - stop) <= 0:
        return bar['open'], 'stop_gap', True, False
    if side * (bar['open'] - target) >= 0:
        return target, 'target_gap', True, False
    if side == 1:
        hit_stop, hit_target = bar['low'] <= stop, bar['high'] >= target
    else:
        hit_stop, hit_target = bar['high'] >= stop, bar['low'] <= target
    if hit_stop:
        return stop, 'stop', False, hit_target
    if hit_target:
        return target, 'target', False, False
    return None


def replay(bars, levels, cfg):
    start, end = utc(cfg['start']), utc(cfg['end'])
    seconds = interval_seconds(cfg['interval'])
    account, filters = cfg['account'], cfg['filters']
    cash = decimal(account['initial_capital'])
    leverage = decimal(account['leverage'])
    desired_notional = leverage * decimal(account['fixed_margin'])
    fee_rate = decimal(account['fee_percent']) / 100
    parameters = cfg['parameters']
    reward_risk = decimal(parameters['reward_risk'])
    dmi_enabled = parameters.get('dmi_length') is not None
    max_adverse_di = decimal(parameters.get('max_adverse_di_points', 15))
    adx_limit = parameters.get('adx_strict_max')
    if adx_limit is not None:
        adx_limit = decimal(adx_limit)
    assert not dmi_enabled or seconds == 3600, 'DMI audit requires 1h candles'
    tick = decimal(filters['tick_size'])
    step = decimal(filters['qty_step'])
    assert account.get('slippage_ticks', 0) == 0, 'Audit covers the zero extra slippage main run'
    last_trigger = None
    position = None
    trades, equity = [], []
    rejected = Counter()
    for i, bar in enumerate(bars):
        time = bar['time']
        if time < start:
            continue
        close_time = time + seconds
        close_price = bar['close']
        band = levels[i]
        if position:
            exit_event = exit_at(bar, position)
            if exit_event:
                fill, reason, exact, both = exit_event
                gross = (fill - position['entry_price']) * position['side'] * position['quantity']
                exit_fee = fill * position['quantity'] * fee_rate
                fees = position['entry_fee'] + exit_fee
                cash += gross - exit_fee
                trades.append({
                    **position, 'status': 'closed', 'exit_price': fill, 'exit_reason': reason,
                    'exit_time': time if exact else None, 'exit_bar_start': time,
                    'exit_bar_end': close_time, 'ambiguous': both, 'gross_pnl': gross,
                    'net_pnl': gross - fees, 'fees': fees, 'exit_fee': exit_fee,
                    'balance_after': cash,
                })
                position = None
        elif close_time < end:
            breach = 1 if close_price < band['outer_lower'] else (
                -1 if close_price > band['outer_upper'] else 0)
            if breach:
                if last_trigger is None or breach != last_trigger[1]:
                    last_trigger = (i, breach)
            elif last_trigger is not None:
                begin, side = last_trigger
                inner = band['inner_lower' if side == 1 else 'inner_upper']
                valid_key = side * (close_price - inner) > 0 and side * (close_price - bar['open']) > 0
                directional = {}
                if valid_key:
                    last_trigger = None
                    if dmi_enabled:
                        plus, minus, adx = (band[field] for field in DMI_FIELDS)
                        assert plus is not None and minus is not None and adx is not None, time
                        gap = side * (plus - minus)
                        directional = dict(dmi_plus=plus, dmi_minus=minus, di_gap=gap, adx=adx)
                        valid_key = gap >= -max_adverse_di and (adx_limit is None or adx < adx_limit)
                        if not valid_key:
                            rejected['entry_filtered'] += 1
                if valid_key:
                    window = bars[begin:i + 1]
                    field = 'low' if side == 1 else 'high'
                    extreme = min(window, key=lambda b: b[field]) if side == 1 else max(window, key=lambda b: b[field])
                    entry = nearest(close_price, tick)
                    stop = nearest(extreme[field], tick)
                    target = nearest(entry + (entry - stop) * reward_risk, tick)
                    qty = ((desired_notional / entry / step).to_integral_value(rounding=ROUND_FLOOR)
                           * step)
                    notional = entry * qty
                    margin = notional / leverage
                    entry_fee = notional * fee_rate
                    if min(entry, stop, target) <= 0 or side * (entry - stop) < tick:
                        rejected['direction'] += 1
                    elif not (decimal(filters['min_qty']) <= qty <= decimal(filters['max_qty'])) or notional < decimal(filters['min_notional']):
                        rejected['filters'] += 1
                    elif cash < margin + entry_fee:
                        rejected['funds'] += 1
                    else:
                        cash -= entry_fee
                        position = {
                            **directional,
                            'direction': 'long' if side == 1 else 'short', 'side': side,
                            'entry_time': close_time, 'key_time': time, 'base_time': bars[begin]['time'],
                            'base_close': bars[begin]['close'],
                            'base_boundary': levels[begin]['outer_lower' if side == 1 else 'outer_upper'],
                            'stop_source_time': extreme['time'], 'stop_source_price': extreme[field],
                            'entry_price': entry, 'stop': stop, 'target': target,
                            'quantity': qty, 'entry_notional': notional, 'margin_used': margin,
                            'entry_fee': entry_fee, 'signal_atr': band['atr'],
                            'planned_risk': abs(entry - stop),
                        }
        mark = cash
        if position:
            mark += position['side'] * position['quantity'] * (close_price - position['entry_price'])
        equity.append({'time': close_time, 'cash': cash, 'equity': mark})
    if position:
        trades.append({**position, 'status': 'open', 'fees': position['entry_fee']})
    return trades, equity, rejected


def verify(request_path, data_path, result_dir):
    cfg = json.loads(request_path.read_text())
    result_path = result_dir / 'result.json'
    result = json.loads(result_path.read_text())
    begin, start, end = (utc(cfg[key]) for key in ('warmup_start', 'start', 'end'))
    seconds = interval_seconds(cfg['interval'])
    bars = read_candles(data_path, begin, end, seconds)
    levels = indicators(bars, cfg['parameters'])
    trades, curve, rejected = replay(bars, levels, cfg)
    dmi_enabled = cfg['parameters'].get('dmi_length') is not None
    filtered = rejected.pop('entry_filtered', 0)

    assert len(result['candles']) == len(bars)
    for actual, expected in zip(result['candles'], bars):
        assert actual['time'] == expected['time']
        for key in ('open', 'high', 'low', 'close', 'volume'):
            assert decimal(actual[key]) == expected[key], (expected['time'], key)
    ids = {'kc_inner_middle': 'middle', 'kc_inner_upper': 'inner_upper',
           'kc_inner_lower': 'inner_lower', 'kc_outer_upper': 'outer_upper',
           'kc_outer_lower': 'outer_lower'}
    if dmi_enabled:
        ids.update((name, name) for name in DMI_FIELDS)
    assert len(result['indicators']) == len(ids)
    assert {line['id'] for line in result['indicators']} == set(ids)
    point_count = 0
    max_indicator_error = 0
    for line in result['indicators']:
        key = ids[line['id']]
        expected = [(bar['time'], row[key]) for bar, row in zip(bars, levels)
                    if (row[key] is not None if key in DMI_FIELDS else row['atr'] is not None)]
        assert len(line['values']) == len(expected), line['id']
        for point, (time, value) in zip(line['values'], expected):
            assert point['time'] == time, (line['id'], time)
            error = abs(float(value) - point['value'])
            assert error < INDICATOR_TOLERANCE, (line['id'], time, error)
            max_indicator_error = max(error, max_indicator_error)
            point_count += 1

    assert len(trades) == len(result['trades']), (len(trades), len(result['trades']))
    for expected, actual in zip(trades, result['trades']):
        label = actual['id']
        for key in ('status', 'direction', 'entry_time', 'key_time', 'base_time', 'stop_source_time'):
            assert expected[key] == actual[key], (label, key, expected[key], actual[key])
        assert actual['signal_time'] == expected['entry_time']
        assert actual['other_costs'] == 0
        for key in ('entry_price', 'stop', 'target', 'quantity', 'entry_notional', 'margin_used',
                    'fees', 'entry_fee', 'base_close', 'base_boundary', 'stop_source_price',
                    'planned_risk', 'signal_atr'):
            assert abs(float(expected[key]) - actual[key]) < MONEY_TOLERANCE, (label, key, expected[key], actual[key])
        if dmi_enabled:
            for key in (*DMI_FIELDS, 'di_gap'):
                assert abs(float(expected[key]) - actual[key]) < INDICATOR_TOLERANCE, (label, key)
        if expected['status'] == 'closed':
            for key in ('exit_time', 'exit_bar_start', 'exit_bar_end', 'exit_reason', 'ambiguous'):
                assert expected[key] == actual[key], (label, key, expected[key], actual[key])
            for key in ('exit_price', 'gross_pnl', 'net_pnl', 'balance_after', 'exit_fee'):
                assert abs(float(expected[key]) - actual[key]) < MONEY_TOLERANCE, (label, key)
        else:
            for key in ('exit_time', 'exit_price', 'gross_pnl', 'net_pnl', 'balance_after'):
                assert actual[key] is None, (label, key)
        assert actual.get('checks') and all(check['pass'] for check in actual['checks']), label

    assert len(result['equity']) == len(curve)
    max_equity_error = 0
    peak = decimal(cfg['account']['initial_capital'])
    max_drawdown = Decimal(0)
    for actual, expected in zip(result['equity'], curve):
        assert actual['time'] == expected['time']
        for key in ('cash', 'equity'):
            error = abs(actual[key] - float(expected[key]))
            assert error < MONEY_TOLERANCE, (key, actual['time'], error)
            max_equity_error = max(max_equity_error, error)
        current = expected['equity']
        peak = max(current, peak)
        max_drawdown = max(max_drawdown, (peak - current) / peak)
    assert abs(float(curve[-1]['equity']) - result['meta']['final_equity']) < MONEY_TOLERANCE

    closed = [trade for trade in trades if trade['status'] == 'closed']
    wins = [trade for trade in closed if trade['net_pnl'] > 0]
    losses = [trade for trade in closed if trade['net_pnl'] < 0]
    risk_pct = [abs(t['entry_price'] - t['stop']) / t['entry_price'] for t in trades]
    max_gross_loss = max([-t['gross_pnl'] for t in losses] + [Decimal(0)])
    max_net_loss = max([-t['net_pnl'] for t in losses] + [Decimal(0)])
    planned_beyond_margin = []
    leverage = decimal(cfg['account']['leverage'])
    for trade, risk, actual in zip(trades, risk_pct, result['trades']):
        if risk * leverage < 1:
            continue
        last_bar = trade.get('exit_bar_start', bars[-1]['time'])
        adverse_prices = [b['low' if trade['side'] == 1 else 'high'] for b in bars
                          if trade['entry_time'] <= b['time'] <= last_bar]
        entry_price = trade['entry_price']
        # Exit-bar extremes can include moves after the exit. This is an upper
        # bound on a trade-price excursion, not a mark-price liquidation test.
        excursions = [(entry_price - p) * trade['side'] for p in adverse_prices]
        planned_beyond_margin.append({
            'trade_id': actual['id'], 'direction': trade['direction'],
            'entry_time': trade['entry_time'], 'entry_price': float(entry_price),
            'stop': float(trade['stop']), 'stop_distance_percent': float(100 * risk),
            'trade_price_adverse_excursion_upper_bound_percent':
                float(100 * max([Decimal(0)] + excursions) / entry_price),
        })
    summary = result['engine_summary']
    if dmi_enabled:
        assert summary['signal_counts']['entry_filtered'] == filtered
        assert summary['filtered_candidates'] == filtered
    for key, value in {'closed_trades': len(closed), 'open_trades': len(trades) - len(closed),
                       'winning_trades': len(wins), 'losing_trades': len(losses),
                       'rejected_entries': sum(rejected.values()),
                       'ambiguous_trades': sum(t['ambiguous'] for t in closed)}.items():
        assert summary[key] == value, (key, summary[key], value)
    for key, value in {'gross_pnl': sum(t['gross_pnl'] for t in closed),
                       'fees_paid': sum(t['fees'] for t in trades),
                       'closed_net_pnl': sum(t['net_pnl'] for t in closed),
                       'final_cash': curve[-1]['cash'], 'final_equity': curve[-1]['equity'],
                       'max_drawdown_percent_at_bar_close': 100 * max_drawdown}.items():
        assert abs(summary[key] - float(value)) < MONEY_TOLERANCE, (key, summary[key], value)
    audit = {
        'status': 'pass', 'method': 'Independent Decimal computation and per-bar replay',
        'data_sha256': hashlib.sha256(data_path.read_bytes()).hexdigest(),
        'request_sha256': hashlib.sha256(request_path.read_bytes()).hexdigest(),
        'result_sha256': hashlib.sha256(result_path.read_bytes()).hexdigest(),
        'candles_total': len(bars), 'warmup_candles': (start - begin) // seconds,
        'indicator_points_checked': point_count, 'max_indicator_error': max_indicator_error,
        'equity_points_checked': len(curve), 'max_equity_error': max_equity_error,
        'closed_trades_checked': len(closed), 'open_trades_checked': len(trades) - len(closed),
        'wins': len(wins), 'losses': len(losses), 'rejections': dict(rejected),
        'fees': float(sum(t['fees'] for t in closed)), 'gross_pnl': float(sum(t['gross_pnl'] for t in closed)),
        'net_closed_pnl': float(sum(t['net_pnl'] for t in closed)),
        'final_cash': float(curve[-1]['cash']), 'final_equity': float(curve[-1]['equity']),
        'max_drawdown_percent_bar_close': float(100 * max_drawdown),
        'exit_reason_counts': dict(Counter(t['exit_reason'] for t in closed)),
        'intrabar_stop_and_target': sum(t['ambiguous'] for t in closed),
        'max_stop_distance_percent': float(100 * max(risk_pct, default=Decimal(0))),
        'max_gross_loss': float(max_gross_loss), 'max_net_loss': float(max_net_loss),
        'stops_at_or_beyond_initial_margin_distance': len(planned_beyond_margin),
        'planned_stop_margin_observations': planned_beyond_margin,
        'realized_gross_loss_exceeds_margin_count': sum(-t['gross_pnl'] > t['margin_used'] for t in closed),
    }
    if dmi_enabled:
        audit['filtered_candidates'] = filtered
    (result_dir / 'audit.json').write_text(json.dumps(audit, indent=2) + '\n')
    print(json.dumps(audit, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', type=Path, default=ROOT / '1h/request.json')
    parser.add_argument('--data', type=Path)
    parser.add_argument('--result-dir', type=Path)
    options = parser.parse_args()
    folder = options.request.parent
    interval = json.loads(options.request.read_text())['interval']
    verify(options.request, options.data or folder / 'data' / f'candles-{interval}.csv',
           options.result_dir or folder / 'results')
