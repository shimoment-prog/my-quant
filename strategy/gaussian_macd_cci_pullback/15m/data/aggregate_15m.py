"""Build the 15-minute ETHUSDT backtest inputs from the verified 5-minute run."""

import csv
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path


SOURCE_STEP = 300_000
TARGET_STEP = 900_000
FIELDS = ('open_time', 'open', 'high', 'low', 'close', 'volume')
SERIES = ('candles', 'mark-price')


def aggregate(source, name, start, end):
    stream = StringIO(source.decode('utf-8'))
    reader = csv.reader(stream)
    if tuple(next(reader)) != FIELDS:
        raise ValueError(f'Unexpected columns in {name}')

    output = StringIO()
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(FIELDS)
    for time in range(start, end, TARGET_STEP):
        group = []
        for expected_time in range(time, time + TARGET_STEP, SOURCE_STEP):
            row = next(reader, None)
            if row is None or len(row) != len(FIELDS) or int(row[0]) != expected_time:
                raise ValueError(f'Missing, duplicate, or out-of-order bar at {expected_time} in {name}')
            open_price, high, low, close, volume = (Decimal(value) for value in row[1:])
            if not (0 < low <= min(open_price, close) <= max(open_price, close) <= high and volume >= 0):
                raise ValueError(f'Invalid OHLCV at {expected_time} in {name}')
            group.append((open_price, high, low, close, volume))
        writer.writerow((
            time, group[0][0], max(bar[1] for bar in group), min(bar[2] for bar in group),
            group[-1][3], sum(bar[4] for bar in group),
        ))

    if next(reader, None) is not None:
        raise ValueError(f'Unexpected trailing bars in {name}')
    return output.getvalue().encode('utf-8')


def main():
    destination = Path(__file__).resolve().parent
    source = destination.parents[1] / '5m' / 'data'
    source_manifest_bytes = (source / 'coverage.json').read_bytes()
    source_manifest = json.loads(source_manifest_bytes)
    start = source_manifest['warmup_start_ms']
    trade_start = source_manifest['trade_start_ms']
    end = source_manifest['end_exclusive_ms']
    if (source_manifest['interval_ms'] != SOURCE_STEP or not start < trade_start < end
            or any(boundary % TARGET_STEP for boundary in (start, trade_start, end))):
        raise ValueError('Source coverage does not align with the 15-minute grid')

    source_names = [f'{name}-5m.csv' for name in SERIES] + ['funding.csv']
    inputs = {name: (source / name).read_bytes() for name in source_names}
    for name, content in inputs.items():
        if sha256(content).hexdigest() != source_manifest['series'][name]['sha256']:
            raise ValueError(f'Checksum mismatch for {name}')

    outputs = {}
    output_series = {}
    for name in SERIES:
        source_name = f'{name}-5m.csv'
        output_name = f'{name}-15m.csv'
        content = aggregate(inputs[source_name], source_name, start, end)
        outputs[output_name] = content
        output_series[output_name] = {
            'rows': (end - start) // TARGET_STEP,
            'warmup_rows': (trade_start - start) // TARGET_STEP,
            'trade_range_rows': (end - trade_start) // TARGET_STEP,
            'first_open_ms': start,
            'last_open_ms': end - TARGET_STEP,
            'missing': 0,
            'duplicates': 0,
            'invalid_ohlcv': 0,
            'source_file': f'../../5m/data/{source_name}',
            'input_sha256': source_manifest['series'][source_name]['sha256'],
            'sha256': sha256(content).hexdigest(),
        }

    outputs['funding.csv'] = inputs['funding.csv']
    outputs['market-filters.json'] = (source / 'market-filters.json').read_bytes()
    output_series['funding.csv'] = {**source_manifest['series']['funding.csv'],
                                    'source_file': '../../5m/data/funding.csv'}

    manifest = {
        'source': source_manifest['source'],
        'source_manifest': '../../5m/data/coverage.json',
        'source_manifest_sha256': sha256(source_manifest_bytes).hexdigest(),
        'source_downloaded_at': source_manifest['downloaded_at'],
        'aggregation': 'Three consecutive 5m candles per 15m slot. Open first, high max, low min, close last, volume sum.',
        'local_timezone': source_manifest['local_timezone'],
        'interval_ms': TARGET_STEP,
        'warmup_start_ms': start,
        'trade_start_ms': trade_start,
        'end_exclusive_ms': end,
        'series': output_series,
    }
    outputs['coverage.json'] = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    for name, content in outputs.items():
        path = destination / name
        temporary = path.with_suffix(path.suffix + '.tmp')
        temporary.write_bytes(content)
        temporary.replace(path)


if __name__ == '__main__':
    main()
