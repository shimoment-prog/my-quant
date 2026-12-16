#!/usr/bin/env python3
"""Freeze Binance USD-M ETHUSDT public data for the 2026-H2 5m backtest."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import csv
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import urlencode

sys.dont_write_bytecode = True
HELPER = Path.home() / 'myproject/my-work-skill/strategy-backtest/scripts/binance_history.py'
spec = importlib.util.spec_from_file_location('binance_history', HELPER)
assert spec is not None and spec.loader is not None
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)

HERE = Path(__file__).resolve().parent
SYMBOL = 'ETHUSDT'
START = 1780934400000
TRADE_START = 1781366400000
END = 1797177600000
STEP = 300_000
FUNDING_STEP = 8 * 3_600_000
REST_BASE = 'https://fapi.binance.com/fapi/v1'
FIELDS = ('open_time', 'open', 'high', 'low', 'close', 'volume')


def write_csv(name, fields, rows):
    output = io.StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(fields)
    writer.writerows(rows)
    data = output.getvalue().encode('utf-8')
    history.atomic_bytes(HERE / name, data)
    return hashlib.sha256(data).hexdigest()


def archive_requests():
    for category in ('klines', 'markPriceKlines'):
        for month in range(6, 12):
            yield category, 'monthly', '2026-{:02d}'.format(month)
        for day in range(1, 14):
            yield category, 'daily', '2026-12-{:02d}'.format(day)


def fetch_archive(task):
    category, frequency, label = task
    filename = f'{SYMBOL}-5m-{label}.zip'
    url = f'{history.BASE_URL}/{frequency}/{category}/{SYMBOL}/5m/{filename}'
    cache = HERE / 'raw' / category
    try:
        data, source = history.archive_bytes(url, cache)
        source['raw_cache_file'] = str((cache / filename).relative_to(HERE))
        rows = history.archive_rows(data, filename, STEP)
        print(f'{category} {label} {len(rows)} candles', flush=True)
        return category, rows, source
    except HTTPError as error:
        if error.code != 404 or frequency != 'daily':
            raise
    day = date.fromisoformat(label)
    day_start = history.date_ms(day)
    day_end = history.date_ms(day + timedelta(days=1))
    query = urlencode({'symbol': SYMBOL, 'interval': '5m', 'startTime': day_start,
                       'endTime': day_end - 1, 'limit': 300})
    rest_url = f'{REST_BASE}/{category}?{query}'
    records, source = read_endpoint(rest_url, cache / f'{filename[:-4]}-rest.json')
    rows = [history.parse_kline(row, STEP, rest_url) for row in records]
    print(f'{category} {label} {len(rows)} candles via REST', flush=True)
    return category, rows, source


def read_endpoint(url, path):
    if path.exists():
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if path.with_suffix('.json.sha256').read_text().strip() != digest:
            raise ValueError(f'Cached REST response hash mismatch for {path}')
    else:
        raw = history.fetch(url, history.MAX_REST_BYTES)
        digest = hashlib.sha256(raw).hexdigest()
        history.atomic_bytes(path, raw)
        history.atomic_bytes(path.with_suffix('.json.sha256'), (digest + '\n').encode('ascii'))
    return json.loads(raw), {'url': url, 'sha256': digest, 'bytes': len(raw),
                             'raw_cache_file': str(path.relative_to(HERE)),
                             'official_sha256_verified': False, 'kind': 'rest'}


def funding():
    query = urlencode({'symbol': SYMBOL, 'startTime': START - 60_000,
                       'endTime': END + 60_000, 'limit': 1_000})
    url = f'{REST_BASE}/fundingRate?{query}'
    records, source = read_endpoint(url, HERE / 'raw' / 'funding-rate.json')
    if not isinstance(records, list) or len(records) >= 1_000:
        raise ValueError('Unexpected funding response length or schema.')
    rows = []
    slots = []
    for item in records:
        raw_time = int(item['fundingTime'])
        slot = ((raw_time + FUNDING_STEP // 2) // FUNDING_STEP) * FUNDING_STEP
        if item['symbol'] != SYMBOL or abs(raw_time - slot) > 60_000:
            raise ValueError('Unexpected funding symbol or settlement schedule.')
        if not START <= slot < END:
            continue
        rate, price = item['fundingRate'], item['markPrice']
        if not Decimal(rate).is_finite() or not Decimal(price).is_finite() or Decimal(price) <= 0:
            raise ValueError('Invalid funding rate or mark price.')
        rows.append((raw_time, rate, price))
        slots.append(slot)
    if slots != list(range(START, END, FUNDING_STEP)):
        raise ValueError('Missing, duplicate or unordered ETHUSDT funding settlement.')
    print(f'fundingRate {len(rows)} verified settlements', flush=True)
    return rows, slots, source


def filters():
    url = f'{REST_BASE}/exchangeInfo'
    records, source = read_endpoint(url, HERE / 'raw' / 'exchange-info.json')
    market = next(item for item in records['symbols'] if item['symbol'] == SYMBOL)
    if market['contractType'] != 'PERPETUAL' or market['marginAsset'] != 'USDT':
        raise ValueError('Unexpected ETHUSDT contract type or margin asset.')
    relevant = {'PRICE_FILTER', 'LOT_SIZE', 'MARKET_LOT_SIZE', 'MIN_NOTIONAL'}
    return {
        'symbol': SYMBOL,
        'contract_type': market['contractType'],
        'margin_asset': market['marginAsset'],
        'filters': {item['filterType']: item for item in market['filters']
                    if item['filterType'] in relevant},
        'source': source,
    }


def main():
    rows = {'klines': [], 'markPriceKlines': []}
    sources = {'klines': [], 'markPriceKlines': []}
    with ThreadPoolExecutor(max_workers=10) as pool:
        funding_future = pool.submit(funding)
        filters_future = pool.submit(filters)
        for category, batch, source in pool.map(fetch_archive, archive_requests()):
            rows[category].extend(batch)
            sources[category].append(source)
        missing_by_category = {}
        gap_requests = []
        for category, batch in rows.items():
            existing = {row[0] for row in batch}
            missing = set(range(START, END, STEP)) - existing
            missing_by_category[category] = missing
            days = sorted({datetime.fromtimestamp(ms / 1_000, timezone.utc).date() for ms in missing})
            gap_requests.extend((category, 'daily', day.isoformat()) for day in days)
        for category, batch, source in pool.map(fetch_archive, gap_requests):
            supplemental = [row for row in batch if row[0] in missing_by_category[category]]
            source['candles_used_as_gap_fill'] = len(supplemental)
            rows[category].extend(supplemental)
            sources[category].append(source)
        funding_rows, slots, funding_source = funding_future.result()
        market_filters = filters_future.result()
    now = datetime.now(timezone.utc)
    checks = {}
    outputs = {'klines': 'candles-5m.csv', 'markPriceKlines': 'mark-price-5m.csv'}
    for category, output in outputs.items():
        ordered = history.validate_range(rows[category], START, END, STEP, int(now.timestamp() * 1_000))
        if len({row[0] for row in rows[category]}) != len(rows[category]):
            raise ValueError(f'{category} has duplicated source candles.')
        checks[output] = {
            'rows': len(ordered),
            'warmup_rows': (TRADE_START - START) // STEP,
            'trade_range_rows': (END - TRADE_START) // STEP,
            'first_open_ms': ordered[0][0], 'last_open_ms': ordered[-1][0],
            'missing': 0, 'duplicates': 0, 'invalid_ohlcv': 0,
            'official_checksums_verified': sum(item['official_sha256_verified'] for item in sources[category]),
            'sources': sources[category],
            'sha256': write_csv(output, FIELDS, (row[:6] for row in ordered)),
        }
    checks['funding.csv'] = {
        'rows': len(funding_rows), 'trade_range_rows': sum(slot >= TRADE_START for slot in slots),
        'missing': 0, 'duplicates': 0, 'schedule_ms': FUNDING_STEP,
        'first_scheduled_time_ms': slots[0], 'last_scheduled_time_ms': slots[-1],
        'max_abs_scheduled_offset_ms': max(abs(row[0] - slot) for row, slot in zip(funding_rows, slots)),
        'note': 'funding_time is the Binance REST millisecond time. Settlement slots are every 8 hours and have small millisecond offsets.',
        'source': funding_source,
        'sha256': write_csv('funding.csv', ('funding_time', 'funding_rate', 'mark_price'), funding_rows),
    }
    manifest = {
        'source': 'Binance USDT-margined ETHUSDT perpetual futures official public market data',
        'downloaded_at': now.isoformat(), 'local_timezone': 'Asia/Shanghai',
        'warmup_start_ms': START, 'trade_start_ms': TRADE_START, 'end_exclusive_ms': END,
        'interval_ms': STEP, 'series': checks,
    }
    for output, content in [('coverage.json', manifest), ('market-filters.json', market_filters)]:
        history.atomic_bytes(HERE / output, (json.dumps(content, indent=2) + '\n').encode('utf-8'))
    print('Validated and saved', {name: info['rows'] for name, info in checks.items()}, flush=True)


if __name__ == '__main__':
    main()
