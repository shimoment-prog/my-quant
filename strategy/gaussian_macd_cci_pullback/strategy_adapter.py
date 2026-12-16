"""Replay the Gaussian midline pullback on linear Binance perpetual candles."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path


BAR_SECONDS = {'5m': 300, '15m': 900, '30m': 1800, '1h': 3600}


@dataclass(frozen=True)
class Bar:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Indicators:
    mid: float
    upper: float
    lower: float
    dif: float
    dea: float
    histogram: float
    cci: float | None


@dataclass(frozen=True)
class Signal:
    side: int
    key_index: int
    stop: float
    checks: list


def epoch(value):
    return int(datetime.fromisoformat(value).timestamp())


def read_bars(path, start, end, bar_seconds):
    with path.open(newline='') as source:
        rows = csv.DictReader(source)
        time_column = 'open_time' if 'open_time' in rows.fieldnames else 'time'
        bars = []
        for row in rows:
            stamp = int(row[time_column])
            time = stamp // 1000 if stamp >= 10**12 else stamp
            if start <= time < end:
                bars.append(Bar(time, *(float(row[k]) for k in ('open', 'high', 'low', 'close')),
                                float(row.get('volume') or 0)))
    if [bar.time for bar in bars] != list(range(start, end, bar_seconds)):
        raise ValueError(f'{path} does not cover the requested regular {bar_seconds // 60}-minute grid')
    for bar in bars:
        if (not all(math.isfinite(x) for x in (bar.open, bar.high, bar.low, bar.close, bar.volume))
                or not (0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high)
                or bar.volume < 0):
            raise ValueError(f'Invalid OHLCV in {path} at {bar.time}')
    return bars


def read_funding(path, start, end, bar_seconds):
    funding = {}
    with path.open(newline='') as source:
        for row in csv.DictReader(source):
            raw = int(row['funding_time'])
            seconds = raw / 1000 if raw >= 10**12 else raw
            time = round(seconds / bar_seconds) * bar_seconds
            if abs(seconds - time) > 1:
                raise ValueError(f'Funding timestamp is off the {bar_seconds // 60}-minute grid: {row}')
            if start <= time < end:
                rate = float(row['funding_rate'])
                mark = float(row['mark_price'])
                if time in funding or not (math.isfinite(rate) and math.isfinite(mark) and mark > 0):
                    raise ValueError(f'Invalid or duplicate funding event: {row}')
                funding[time] = rate, mark
    expected = list(range((start + 28799) // 28800 * 28800, end, 28800))
    if sorted(funding) != expected:
        raise ValueError(f'Funding schedule differs from 8-hour grid: {len(funding)} events vs {len(expected)}')
    return funding


def ema_step(previous, value, alpha):
    return previous + alpha * (value - previous)


def calculate_indicators(bars, config):
    poles = config['gaussian_poles']
    beta = (1 - math.cos(math.tau / config['gaussian_period'])) / (1.414 ** (2 / poles) - 1)
    alpha = -beta + math.sqrt(beta * beta + 2 * beta)
    multiplier = config['gaussian_multiplier']
    cci_n = config['cci_period']
    fast_alpha, slow_alpha, signal_alpha = (2 / (1 + config[f'macd_{k}']) for k in ('fast', 'slow', 'signal'))
    price_stages, range_stages = [0.0] * poles, [0.0] * poles
    fast = slow = bars[0].close
    signal = 0.0
    previous_close = bars[0].close
    typical_prices, output = [], []
    for bar in bars:
        typical = (bar.high + bar.low + bar.close) / 3
        typical_prices.append(typical)
        width = max(bar.high - bar.low, abs(bar.high - previous_close), abs(bar.low - previous_close))
        price = typical
        for i in range(poles):
            price_stages[i] = price = ema_step(price_stages[i], price, alpha)
            range_stages[i] = width = ema_step(range_stages[i], width, alpha)
        fast = ema_step(fast, bar.close, fast_alpha)
        slow = ema_step(slow, bar.close, slow_alpha)
        dif = fast - slow
        signal = ema_step(signal, dif, signal_alpha)
        cci = None
        if len(typical_prices) >= cci_n:
            window = typical_prices[-cci_n:]
            average = sum(window) / cci_n
            deviation = sum(abs(value - average) for value in window) / cci_n
            if deviation > 0:
                cci = (typical - average) / (0.015 * deviation)
        output.append(Indicators(price, price + multiplier * width, price - multiplier * width,
                                 dif, signal, dif - signal, cci))
        previous_close = bar.close
    return output


def tick_round(value, step, up):
    units = round(value / step, 9)
    return round((math.ceil(units) if up else math.floor(units)) * step, 10)


def describe(label, value, passed=True):
    return {'label': label, 'value': value, 'pass': passed}


class Pullback:
    def __init__(self, config, use_macd):
        self.config = config
        self.use_macd = use_macd
        self.touch = None

    def check_close(self, i, bars, indicators):
        bar, prev = bars[i], bars[i - 1]
        current, prior = indicators[i], indicators[i - 1]
        older_mid = indicators[i - self.config['trend_lookback']].mid
        side = 1 if current.mid > older_mid else -1 if current.mid < older_mid else 0
        inside_far_band = (side == 1 and bar.close >= current.lower) or (side == -1 and bar.close <= current.upper)
        if self.touch is not None:
            touch_index, touch_side = self.touch
            if side != touch_side or not inside_far_band or i - touch_index >= self.config['window_bars']:
                self.touch = None
        if not inside_far_band:
            return None
        touched = (side == 1 and prev.close > prior.mid and bar.low <= current.mid
                   or side == -1 and prev.close < prior.mid and bar.high >= current.mid)
        if self.touch is None and touched:
            self.touch = i, side
        if self.touch is None or prior.cci is None or current.cci is None:
            return None
        if not (side * (bar.close - bar.open) > 0 and side * (bar.close - current.mid) > 0
                and side * prior.cci <= 0 < side * current.cci):
            return None
        if self.use_macd and side * current.dif <= 0:
            return None
        touch_index, _ = self.touch
        self.touch = None
        touch_bar, before_touch = bars[touch_index], bars[touch_index - 1]
        touch_middle, prior_middle = indicators[touch_index].mid, indicators[touch_index - 1].mid
        segment = bars[touch_index:i + 1]
        extreme = min(x.low for x in segment) if side == 1 else max(x.high for x in segment)
        step = self.config['tick_size']
        stop = tick_round(extreme - side * step, step, side < 0)
        wick = touch_bar.low if side == 1 else touch_bar.high
        touch_op = '≤' if side == 1 else '≥'
        sign_op = '>' if side == 1 else '<'
        checks = [
            describe('高斯中轨方向', f'{current.mid:.4f} {sign_op} 3 根前 {older_mid:.4f}'),
            describe('回踩前收盘与中轨', f'{before_touch.close:.2f} {sign_op} {prior_middle:.4f}'),
            describe('影线回踩中轨', f'{wick:.2f} {touch_op} {touch_middle:.4f}'),
            describe('关键 K 棒开盘与收盘', f'收 {bar.close:.2f} {sign_op} 开 {bar.open:.2f}'),
            describe('关键 K 棒收盘回到中轨趋势侧', f'{bar.close:.2f} {sign_op} {current.mid:.4f}'),
            describe('CCI 穿越零轴', f'{prior.cci:.3f} → {current.cci:.3f}'),
            describe('回踩确认范围', f'含触线当根第 {i - touch_index + 1} / {self.config["window_bars"]} 根'),
            describe('固定止损', f'回踩段极值 {extreme:.2f}，止损 {stop:.2f}')
        ]
        if self.use_macd:
            checks.append(describe('MACD DIF 零轴过滤', f'{current.dif:.5f} {sign_op} 0'))
        return Signal(side, i, stop, checks)


def protective_exit(bar, side, stop, target):
    if side * (bar.open - stop) <= 0:
        return bar.open, '止损（开盘越过保护价）', True, True, False
    if side * (bar.open - target) >= 0:
        return target, '止盈', True, False, False
    adverse, favorable = (bar.low, bar.high) if side == 1 else (bar.high, bar.low)
    hit_stop = side * (adverse - stop) <= 0
    hit_target = side * (favorable - target) >= 0
    if hit_stop:
        reason = '止损（同根双触发）' if hit_target else '止损'
        return stop, reason, False, True, hit_target
    if hit_target:
        return target, '止盈', False, False, False
    return None


def simulate(bars, marks, indicators, funding, config, use_macd):
    start, end = epoch(config['start']), epoch(config['end_exclusive'])
    bar_seconds = BAR_SECONDS[config['interval']]
    capital = balance = peak = config['initial_capital']
    max_drawdown, max_adverse_mark_pct = 0.0, 0.0
    fee_rate = config['fee_rate']
    slip = config['market_slippage_bps'] / 10_000
    step, quantity_step = config['tick_size'], config['quantity_step']
    leverage, margin = config['leverage'], config['margin']
    trades, equity = [], [{'time': start, 'equity': capital}]
    setup = Pullback(config, use_macd)
    pending = position = None
    counts = dict(dual_touch=0, invalid_entry_open=0, insufficient_balance=0, funding_charges=0)
    if len(bars) != len(marks):
        raise ValueError('Trade and mark series must cover the same bars')
    for i, (bar, mark) in enumerate(zip(bars, marks)):
        if bar.time < start:
            continue
        # Settlement goes to positions carried into this opening boundary.
        if position and bar.time in funding:
            rate, settlement_mark = funding[bar.time]
            charge = position['side'] * position['quantity'] * settlement_mark * rate
            position['other_costs'] += charge
            position['funding_events'].append({'time': bar.time, 'rate': rate, 'mark_price': settlement_mark,
                                                'cost': charge})
            counts['funding_charges'] += 1
        if pending:
            assert position is None and i == pending.key_index + 1
            side = pending.side
            entry = tick_round(bar.open * (1 + side * slip), step, side == 1)
            risk = side * (entry - pending.stop)
            quantity = tick_round(margin * leverage / entry, quantity_step, False)
            notional = entry * quantity
            opening_fee = notional * fee_rate
            if side * (bar.open - pending.stop) <= 0 or risk <= 0:
                counts['invalid_entry_open'] += 1
            elif balance < notional / leverage + opening_fee:
                counts['insufficient_balance'] += 1
            else:
                target = tick_round(entry + side * risk * config['reward_risk'], step, side == 1)
                position = dict(id=len(trades) + 1, side=side, direction='long' if side == 1 else 'short',
                                status='open', key_time=bars[pending.key_index].time, entry_time=bar.time,
                                entry_price=entry, quantity=quantity, stop=pending.stop, target=target,
                                entry_notional=notional, margin_used=notional / leverage, leverage=leverage,
                                fees=opening_fee, other_costs=0.0, funding_events=[], checks=pending.checks,
                                exit_time=None, exit_bar_start=None, exit_bar_end=None, exit_price=None,
                                gross_pnl=None, net_pnl=None, balance_after=None, exit_reason=None)
            pending = None
        if position:
            side, entry, quantity = position['side'], position['entry_price'], position['quantity']
            adverse_mark = mark.low if side == 1 else mark.high
            adverse_pct = max(0, side * (entry - adverse_mark) / entry) * 100
            max_adverse_mark_pct = max(max_adverse_mark_pct, adverse_pct)
            protect = protective_exit(bar, side, position['stop'], position['target'])
            if protect:
                raw_price, reason, at_open, is_stop, double = protect
                price = tick_round(raw_price * (1 - side * slip), step, side == -1) if is_stop else raw_price
                gross = side * (price - entry) * quantity
                fees = position['fees'] + price * quantity * fee_rate
                net = gross - fees - position['other_costs']
                balance += net
                counts['dual_touch'] += int(double)
                position.update(status='closed', exit_time=bar.time if at_open else None,
                                exit_bar_start=bar.time, exit_bar_end=bar.time + bar_seconds,
                                exit_price=price, exit_reason=reason, gross_pnl=gross, fees=fees,
                                net_pnl=net, balance_after=balance)
                trades.append(position)
                position = None
        current_equity = balance
        if position:
            current_equity += (position['side'] * (mark.close - position['entry_price']) * position['quantity']
                               - position['fees'] - position['other_costs'])
        peak = max(peak, current_equity)
        max_drawdown = max(max_drawdown, 100 * (peak - current_equity) / peak)
        equity.append({'time': bar.time + bar_seconds, 'equity': current_equity})
        if position is None and bar.time + bar_seconds < end:
            pending = setup.check_close(i, bars, indicators)
    if position:
        trades.append(position)
    closed = [x for x in trades if x['status'] == 'closed']
    wins = [x for x in closed if x['net_pnl'] > 0]
    losses = [x for x in closed if x['net_pnl'] < 0]
    profit, loss = sum(x['net_pnl'] for x in wins), -sum(x['net_pnl'] for x in losses)
    summary = dict(name='含 MACD 方向过滤' if use_macd else '不含 MACD 方向过滤',
                   trades=len(closed), opened=len(trades), wins=len(wins), losses=len(losses),
                   flats=len(closed) - len(wins) - len(losses),
                   win_rate_pct=100 * len(wins) / len(closed) if closed else 0,
                   net_pnl=balance - capital, open_trades=int(position is not None),
                   final_equity=equity[-1]['equity'], max_drawdown_pct=max_drawdown,
                   profit_factor=profit / loss if loss else None,
                   avg_net_pnl=(balance - capital) / len(closed) if closed else 0,
                   fees=sum(t['fees'] for t in trades), funding_paid_net=sum(t['other_costs'] for t in trades),
                   gross_pnl=sum(t['gross_pnl'] for t in closed),
                   max_adverse_mark_pct=max_adverse_mark_pct, **counts)
    return trades, equity, summary


def chart_payload(bars, indicators):
    candles = [dict(time=b.time, open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume) for b in bars]
    series = []
    fields = [('mid', '高斯中轨', 'price', '#f59e0b'), ('upper', '高斯上轨', 'price', '#8b9bfb'),
              ('lower', '高斯下轨', 'price', '#8b9bfb'), ('dif', 'MACD DIF', 'oscillator', '#38bdf8'),
              ('dea', 'MACD DEA', 'oscillator', '#fbbf24'), ('histogram', 'MACD 柱', 'oscillator', '#2dd4bf'),
              ('cci', 'CCI(20)', 'oscillator', '#a78bfa')]
    for field, title, pane, color in fields:
        item = dict(id=field, name=title, pane=pane, color=color, values=[])
        if field in {'dif', 'dea', 'histogram'}:
            item.update(group='MACD', levels=[0])
        if field == 'cci':
            item['levels'] = [-100, 0, 100]
        for bar, reading in zip(bars, indicators):
            value = getattr(reading, field)
            if value is not None:
                item['values'].append(dict(time=bar.time, value=round(value, 8)))
        series.append(item)
    return candles, series


def make_meta(config, use_macd, summary, comparison, data_dir):
    minutes = BAR_SECONDS[config['interval']] // 60
    source = f'币安 USD-M ETHUSDT 成交价和标记价格 {minutes} 分钟 K 线'
    if minutes == 15:
        source += '，由经过校验的币安原始 5 分钟 K 线合成'
    elif minutes == 60:
        source += '，由经过校验的币安原始 30 分钟 K 线合成'
    description = ('高斯中轨与 3 根前比较判断方向。前一根收盘在趋势侧，本根影线触及中轨后等待含触线当根的 5 根。'
                   '中轨方向消失、反向或收盘越过反方向外轨时取消。关键 K 收盘回到趋势侧、颜色与方向一致，'
                   'CCI 穿越零轴。' + ('关键 K 的 DIF 须位于趋势方向一侧。' if use_macd else '仅使用高斯通道和 CCI 参与进场。')
                   + '下一根开盘模拟进场。止损距回踩到信号的最低或最高价一个最小价格单位，止盈按实际成交价计算 1.5R 并按价格精度向外取整。'
                   '区间左闭右开，期末持仓以标记价格估值。')
    return dict(strategy_name='高斯中轨回踩 · ' + summary['name'], strategy_description=description,
                symbol=config['symbol'], market=config['market'], currency='USDT', quantity_unit='ETH',
                interval=config['interval'], timezone=config['timezone'], start_time=epoch(config['start']),
                end_time=epoch(config['end_exclusive']), initial_capital=config['initial_capital'],
                sizing=dict(mode='fixed_margin', value=config['margin'], leverage=config['leverage'],
                            description='每单目标保证金 400 USDT × 10，数量向下取整至 0.001 ETH，单仓，多空均可。'),
                price_step=config['tick_size'], quantity_step=config['quantity_step'],
                costs={'单边手续费': '0.05%（进场和退出均采用）', '市价单不利滑点': '2 个基点，应用于进场与止损',
                       '限价止盈': '触及时按目标价成交', '资金费': '按币安历史实际费率和结算标记价，归整到对应的 K 线开盘边界，先结算原持仓'},
                parameters={'高斯通道': 'HLC3 / TR，144 周期，4 极点，1.414 倍，普通响应',
                            'MACD': '收盘价 EMA 12/26/9，' + ('DIF 零轴过滤' if use_macd else '图中保留供对照'),
                            'CCI': 'HLC3，20 周期，零轴交叉', '趋势斜率跨度': '3 根',
                            '确认窗口': '含触线当根 5 根', '止损缓冲': '0.01 USDT', '止盈': '1.5R'},
                source_description=f'{source}，历史资金费率及结算标记价。数据与来源记录位于 {data_dir.name}/。',
                limitations=[f'{minutes} 分钟内同时触及止损和止盈且开盘未先触发时，按止损先成交。',
                             f'区间内的止损止盈成交时间只定位到 {minutes} 分钟 K 线，触发采用合约成交价。',
                             '权益按每根 K 线结束时的标记价格记录。撮合采用固定滑点，未模拟订单簿流动性和交易所强平流程。'],
                accounting_mode='closed_pnl', final_equity=summary['final_equity'], equity_time_basis='bar_close',
                comparison=comparison, simulation=summary)


def write_json(path, content):
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(content, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n', encoding='utf-8')
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--mark-file')
    args = parser.parse_args()
    config = json.loads(args.request.read_text())
    interval = config['interval']
    if interval not in BAR_SECONDS:
        raise ValueError(f'Unsupported interval {interval!r}. Use {", ".join(BAR_SECONDS)}.')
    if config['gaussian_reduced_lag'] or config['gaussian_fast_response']:
        raise ValueError('This adapter uses the ordinary Gaussian filter')
    bar_seconds = BAR_SECONDS[interval]
    warmup, start, end = map(epoch, (config['warmup_start'], config['start'], config['end_exclusive']))
    if not warmup < start < end or any(stamp % bar_seconds for stamp in (warmup, start, end)):
        raise ValueError('Warmup and trading boundaries must be ordered and aligned with the selected bar interval')
    bars = read_bars(args.data / f'candles-{interval}.csv', warmup, end, bar_seconds)
    marks = read_bars(args.data / (args.mark_file or f'mark-price-{interval}.csv'), warmup, end, bar_seconds)
    funding = read_funding(args.data / 'funding.csv', start, end, bar_seconds)
    indicators = calculate_indicators(bars, config)
    first = (start - warmup) // bar_seconds
    candles, series = chart_payload(bars[first:], indicators[first:])
    runs = [simulate(bars, marks, indicators, funding, config, use_macd) for use_macd in (True, False)]
    comparison = [run[2] for run in runs]
    args.output.mkdir(parents=True, exist_ok=True)
    for name, use_macd, (trades, equity, summary) in zip(('result.json', 'result-without-macd.json'), (True, False), runs):
        meta = make_meta(config, use_macd, summary, comparison, args.data)
        write_json(args.output / name, dict(schema_version=1, meta=meta, candles=candles, indicators=series,
                                          trades=trades, equity=equity))
    write_json(args.output / 'comparison.json', comparison)
    print(json.dumps({'candles': len(candles), 'warmup_bars': first, 'funding_observations': len(funding),
                      'variants': comparison}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
