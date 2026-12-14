"""Read checksum-verified Binance USD-M daily aggregate-trade files."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from datetime import datetime, timezone
from itertools import chain
from tempfile import TemporaryFile

from .market import MarketDataError, _decimal, _integer, _symbol


DAY_MS = 86_400_000
_ARCHIVE_URL = "https://data.binance.vision/data/futures/um/daily/aggTrades"
_HEADER = ["agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id",
           "transact_time", "is_buyer_maker"]


class TradeArchiveUnavailable(MarketDataError):
    """The requested Binance daily file or its checksum is absent."""


def _check_cancelled(stop_event):
    if stop_event is not None and stop_event.is_set():
        raise MarketDataError("historical market request cancelled")


def _download_archive(url, output, timeout, stop_event):
    headers = {"User-Agent": "my-quant-paper/1.0"}
    _check_cancelled(stop_event)
    request = urllib.request.Request(url + ".CHECKSUM", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        parts = response.read(1024).split()
    if not parts or re.fullmatch(rb"[a-fA-F0-9]{64}", parts[0]) is None:
        raise MarketDataError("Binance daily trade archive has an invalid SHA-256 file")

    _check_cancelled(stop_event)
    digest = hashlib.sha256()
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
        while chunk := response.read(1024 * 1024):
            _check_cancelled(stop_event)
            digest.update(chunk)
            output.write(chunk)
    _check_cancelled(stop_event)
    if digest.hexdigest().encode("ascii") != parts[0].lower():
        raise MarketDataError("Binance daily trade archive SHA-256 mismatch")
    output.seek(0)


def iter_daily_agg_trades(symbol, day_start_ms, *, timeout, stop_event=None):
    """Yield one UTC day's normalized quotes from an ephemeral verified ZIP.

    The caller owns any replay state and decides when complete data can be saved.
    """
    symbol = _symbol(symbol)
    day_start_ms = _integer(day_start_ms, "day_start_ms")
    if day_start_ms % DAY_MS:
        raise MarketDataError("Binance daily trade archive date must begin at UTC midnight")
    day = datetime.fromtimestamp(day_start_ms // 1000, timezone.utc).date().isoformat()
    encoded = urllib.parse.quote(symbol, safe="")
    url = f"{_ARCHIVE_URL}/{encoded}/{encoded}-aggTrades-{day}.zip"
    try:
        with TemporaryFile() as downloaded:
            _download_archive(url, downloaded, timeout, stop_event)
            received_ms = int(time.time() * 1000)
            with zipfile.ZipFile(downloaded) as archive:
                files = [file for file in archive.infolist() if not file.is_dir()]
                if len(files) != 1 or not files[0].filename.endswith(".csv") or files[0].flag_bits & 1:
                    raise MarketDataError(f"Binance daily trade archive has an unexpected ZIP structure for {symbol} {day}")
                with archive.open(files[0]) as source, io.TextIOWrapper(source, encoding="utf-8-sig", newline="") as stream:
                    rows = csv.reader(stream, strict=True)
                    first = next(rows, None)
                    if first != _HEADER:
                        if not first or not first[0].isdigit():
                            raise MarketDataError(f"Binance daily trade archive has an invalid CSV header for {symbol} {day}")
                        rows = chain((first,), rows)
                    previous_id, previous_time = None, day_start_ms
                    for row in rows:
                        _check_cancelled(stop_event)
                        if len(row) != len(_HEADER) or row[-1].lower() not in ("true", "false"):
                            raise MarketDataError(f"Binance daily trade archive has an invalid trade row for {symbol} {day}")
                        trade_id = _integer(row[0], "trade_id")
                        timestamp_ms = _integer(row[5], "timestamp_ms")
                        if previous_id is not None and trade_id != previous_id + 1:
                            raise MarketDataError(f"Binance daily trade archive ID gap or duplicate for {symbol} {day}: "
                                                  f"expected {previous_id + 1}, received {trade_id}")
                        if not previous_time <= timestamp_ms < day_start_ms + DAY_MS:
                            raise MarketDataError(f"Binance daily trade archive has an invalid trade time for {symbol} {day}")
                        if _integer(row[3], "first_trade_id") > _integer(row[4], "last_trade_id"):
                            raise MarketDataError(f"Binance daily trade archive has unordered trade IDs for {symbol} {day}")
                        yield {"price": _decimal(row[1], "price"), "quantity": _decimal(row[2], "quantity"),
                               "timestamp_ms": timestamp_ms, "event_time_ms": timestamp_ms,
                               "trade_id": trade_id, "received_ms": received_ms, "source": "binance_daily_agg_trades"}
                        previous_id, previous_time = trade_id, timestamp_ms
    except urllib.error.HTTPError as exc:
        status = exc.code
        if exc.fp is not None:
            exc.close()
        if status == 404:
            raise TradeArchiveUnavailable(f"币安 {symbol} {day} UTC 日归档尚不可用") from exc
        raise MarketDataError(f"Binance daily trade archive HTTP {status} for {symbol} {day}") from exc
    except (OSError, EOFError, zipfile.BadZipFile, csv.Error, UnicodeError, zlib.error, NotImplementedError) as exc:
        raise MarketDataError(f"Binance daily trade archive request or decoding failed for {symbol} {day}: {exc}") from exc
