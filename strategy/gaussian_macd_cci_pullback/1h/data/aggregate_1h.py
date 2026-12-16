"""Build aligned hourly candles from the verified annual Binance 30m inputs."""

import csv
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path


HALF_HOUR = 1_800_000
HOUR = 2 * HALF_HOUR
FIELDS = ('open_time', 'open', 'high', 'low', 'close', 'volume')


def aggregate(source, name, start, end):
    reader = csv.DictReader(StringIO(source.decode('utf-8')))
    if reader.fieldnames != list(FIELDS):
        raise ValueError(f'Unexpected columns in {name}')
    output = StringIO()
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(FIELDS)
    for stamp in range(start, end, HOUR):
        pair = []
        for expected in (stamp, stamp + HALF_HOUR):
            row = next(reader, None)
            if row is None or int(row['open_time']) != expected:
                raise ValueError(f'Missing, duplicate or misaligned candle at {expected} in {name}')
            opening, high, low, close, volume = (Decimal(row[field]) for field in FIELDS[1:])
            if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
                raise ValueError(f'Invalid OHLCV at {expected} in {name}')
            pair.append((opening, high, low, close, volume))
        first, second = pair
        writer.writerow((stamp, first[0], max(first[1], second[1]), min(first[2], second[2]),
                         second[3], first[4] + second[4]))
    if next(reader, None) is not None:
        raise ValueError(f'Unexpected trailing candles in {name}')
    return output.getvalue().encode('utf-8')


def main():
    destination = Path(__file__).resolve().parent
    source = destination.parents[1] / '30m' / 'data'
    manifest_bytes = (source / 'coverage.json').read_bytes()
    manifest = json.loads(manifest_bytes)
    start, trade_start, end = (manifest[key] for key in ('warmup_start_ms', 'trade_start_ms', 'end_exclusive_ms'))
    if manifest['interval_ms'] != HALF_HOUR or not start < trade_start < end or any(
            boundary % HOUR for boundary in (start, trade_start, end)):
        raise ValueError('Source coverage does not align with the hourly grid')

    outputs = {}
    provenance = {}
    for source_name, output_name in (('candles-30m.csv', 'candles-1h.csv'),
                                     ('mark-price-30m.csv', 'mark-price-1h.csv'),
                                     ('funding.csv', 'funding.csv')):
        source_bytes = (source / source_name).read_bytes()
        source_hash = sha256(source_bytes).hexdigest()
        if source_hash != manifest['series'][source_name]['sha256']:
            raise ValueError(f'Source checksum mismatch for {source_name}')
        if source_name == 'funding.csv':
            content = source_bytes
            counts = {key: manifest['series'][source_name][key] for key in ('rows', 'trade_range_rows')}
        else:
            content = aggregate(source_bytes, source_name, start, end)
            counts = {'rows': (end - start) // HOUR, 'warmup_rows': (trade_start - start) // HOUR,
                      'trade_range_rows': (end - trade_start) // HOUR}
        outputs[output_name] = content
        provenance[output_name] = {**counts, 'input': f'../../30m/data/{source_name}',
                                   'input_sha256': source_hash, 'sha256': sha256(content).hexdigest()}

    coverage = {key: manifest[key] for key in ('source', 'local_timezone', 'warmup_start_ms', 'trade_start_ms',
                                               'end_exclusive_ms')}
    coverage.update(interval_ms=HOUR, source_manifest='../../30m/data/coverage.json',
                    source_manifest_sha256=sha256(manifest_bytes).hexdigest(),
                    aggregation='Two consecutive 30m candles per hour. Open first, high max, low min, close last, volume sum.',
                    series=provenance)
    outputs['coverage.json'] = (json.dumps(coverage, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    for name, content in outputs.items():
        path = destination / name
        temporary = path.with_suffix(path.suffix + '.tmp')
        temporary.write_bytes(content)
        temporary.replace(path)


if __name__ == '__main__':
    main()
