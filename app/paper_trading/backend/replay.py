"""Replay exchange candles and ordered public trades against one account copy."""
from __future__ import annotations

import copy

from .engine import INTERVAL_MS
from .market import MarketDataError


def apply_control(engine, policy, control):
    """A user command takes effect at its own time, never at the gap start."""
    action, stamp = control['action'], control['time_ms']
    events = []
    if action in {'pause', 'resume', 'stop', 'close'}:
        events += engine.cancel_setup('用户操作：' + action)
    if action in {'pause', 'resume'}:
        policy['manual_paused'] = action == 'pause'
    elif action in {'stop', 'close'}:
        policy['end_requested'] = True
        if action == 'close' or policy.get('end_action') != 'close':
            policy['end_action'] = action
        if action == 'close' and engine.state['position']:
            engine.state['pending_exit'] = {'reason': 'manual_stop', 'received_ms': stamp, 'signal_time_ms': stamp}
            events.append(engine._event('exit_signal', '用户请求平仓，等待操作时间之后的价格', stamp, engine.state['pending_exit']))
    for event in events:
        event['time_ms'] = stamp
    return events


def replay(engine, client, start_ms, end_ms, after_id, policy, controls, stop_event, recovered_at_ms, progress=None):
    """Mutates only the caller's private engine. Failure must discard this copy.

    Market history is authoritative about order; OHLC never supplies fill prices.
    K closes precede trades at the same millisecond. HTTP receipt time is retained
    as provenance, while event time drives the simulated historical clock.
    """
    policy = copy.deepcopy(policy)
    controls = sorted(copy.deepcopy(controls), key=lambda item: item['time_ms'])
    pending_controls = list(controls)
    applied = []
    events, candles = [], []
    stopped, quote_count, stop_ms = False, 0, None
    step = INTERVAL_MS[engine.config['interval']]
    engine.execution_context = {'mode': 'historical_replay', 'replayed_at_ms': recovered_at_ms,
                                'from_ms': start_ms, 'through_ms': end_ms}

    def check():
        if stop_event.is_set():
            raise MarketDataError('历史补算已中止，原账户保持不变')

    def commands(through):
        nonlocal stopped, stop_ms
        while pending_controls and pending_controls[0]['time_ms'] <= through:
            control = pending_controls.pop(0)
            events.extend(apply_control(engine, policy, control))
            applied.append(control['id'])
            if policy.get('end_requested') and not engine.state['position']:
                stopped = True
                stop_ms = control['time_ms']
                break

    def bars():
        cursor = engine.state['last_bar_close_ms']
        boundary = end_ms // step * step
        count = 0
        while cursor < boundary:
            check()
            rows = client.klines(engine.config['symbol'], engine.config['interval'], limit=1500,
                                 start_ms=cursor, end_ms=boundary - 1)
            completed = [row for row in rows if row['close_time_ms'] + 1 <= boundary]
            if not completed or completed[0]['open_time_ms'] != cursor:
                raise MarketDataError('历史K线不完整，账户补算尚未提交')
            for row in completed:
                if row['open_time_ms'] != cursor:
                    raise MarketDataError('历史K线存在缺口，账户补算尚未提交')
                cursor = row['close_time_ms'] + 1
                count += 1
                if count > 100000:
                    raise MarketDataError('待补K线超过100000根，请缩短恢复区间')
                yield {**row, **{key: float(row[key]) for key in ('open', 'high', 'low', 'close', 'volume')}}

    bar_iter = iter(bars())
    next_bar = next(bar_iter, None)

    def close_bars(through):
        nonlocal next_bar
        while next_bar and next_bar['close_time_ms'] + 1 <= through and not stopped:
            check()
            stamp = next_bar['close_time_ms'] + 1
            commands(stamp)
            if stopped:
                return
            events.extend(engine.on_bar(next_bar, stamp,
                allow_entries=not policy.get('manual_paused') and not policy.get('end_requested') and not policy.get('strategy_error')))
            candles.append(copy.deepcopy(engine.state['bars'][-1]))
            next_bar = next(bar_iter, None)

    for quote in client.iter_agg_trades(engine.config['symbol'], start_ms, end_ms,
                                       after_id=after_id, stop_event=stop_event):
        check()
        stamp = quote['timestamp_ms']
        close_bars(stamp)
        commands(stamp)
        if stopped:
            break
        events.extend(engine.on_quote(float(quote['price']), stamp, quote['trade_id'], stamp))
        quote_count += 1
        if policy.get('end_requested') and not engine.state['position']:
            stopped = True
            stop_ms = stamp
            break
        if progress and quote_count % 1000 == 0:
            progress(stamp, quote_count)
    if not stopped:
        close_bars(end_ms)
        commands(end_ms)
    engine.execution_context = None
    return {'engine': engine, 'policy': policy, 'applied_controls': applied, 'events': events,
            'candles': candles, 'stopped': stopped, 'quote_count': quote_count,
            'through_ms': end_ms if not stopped else (stop_ms or engine.state['last_quote_timestamp_ms'] or start_ms)}
