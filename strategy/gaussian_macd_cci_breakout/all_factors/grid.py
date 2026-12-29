"""Five-year CCI + DMI/ADX parameter grid with the original Gaussian entry state machine."""

import csv
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path

import numpy as np
from numba import njit

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
sys.path.insert(0, str(HERE.parent))
from no_dmi.grid import (  # noqa: E402
    DATA,
    DATES,
    START,
    END,
    WARM,
    TIMES,
    PERIODS,
    POLES,
    MULT,
    MACDS,
    CCI,
    PARAMS,
    KEYS,
    sa,
    aggregate,
    read_source,
    gaussian,
    dif_line,
    cci_line,
    features,
    replay,
)
from sweep.grid import dmi  # noqa: E402

FILTERS = tuple(product((5, 10, 15), (20, 25, 30)))


@njit(nogil=True)
def apply_filter(x, original, dm, di, adx):
    # Only test DMI on entry bars. Keep trend changes, past exits and CCI arming intact.
    for i in range(len(x)):
        x[i, 2] = (
            original[i] and dm[i, 2] > adx and x[i, 0] * (dm[i, 0] - dm[i, 1]) >= di
        )


def run_grid():
    OUT.mkdir(exist_ok=True)
    t0 = time.monotonic()
    src, marks, minute = read_source()
    output = OUT / "grid.csv"
    total = 0
    writer = None
    with output.with_suffix(".part").open("w", encoding="utf-8-sig", newline="") as f:
        for ti, tf in enumerate(TIMES):
            sec = sa.BAR_SECONDS[tf]
            offset = (START - WARM) // sec
            ends = np.array([(t - START) // sec for t in DATES[1:]], dtype=np.int64)
            bars, mark = [aggregate(v, sec // 900) for v in (src, marks)]
            fees = sa.read_funding(DATA / "funding.csv", START, END, sec)
            assert len(fees) == 5478
            full = np.array(
                [
                    (
                        b.open,
                        b.high,
                        b.low,
                        b.close,
                        m.close,
                        math.prod(fees.get(b.time, (0.0, 0.0))),
                    )
                    for b, m in zip(bars, mark)
                ]
            )
            raw = full[offset:]
            assert len(raw) == ends[-1] and len(raw) * sec == END - START
            dirs = dmi(bars, 14)[offset:]
            difs = {pair: dif_line(full, *pair) for pair in MACDS}
            oscillators = {n: cci_line(full, n) for n in CCI}
            blocks = list(product(PERIODS, POLES))
            inner = list(product(MULT, MACDS, CCI))

            def block(args):
                bi, (period, poles) = args
                g = gaussian(full, period, poles)
                rows = []
                for ii, (mult, (fast, slow), n) in enumerate(inner):
                    x = features(
                        full, g, difs[fast, slow], oscillators[n], mult, offset
                    )
                    entries = x[:, 2].copy()
                    for fi, (di, adx) in enumerate(FILTERS):
                        apply_filter(x, entries, dirs, di, adx)
                        for pi, (rr, limit, stop) in enumerate(PARAMS):
                            base = (
                                ((ti * len(blocks) + bi) * len(inner) + ii)
                                * len(PARAMS)
                                + pi
                                + 1
                            )

                            def calc(start, end, add=3):
                                return replay(
                                    raw,
                                    x,
                                    minute,
                                    sec // 60,
                                    ends,
                                    start,
                                    end,
                                    rr,
                                    limit,
                                    stop,
                                    add,
                                )

                            data, years = calc(0, len(raw))
                            values = dict(zip(KEYS, data))
                            assert abs(sum(years) - values["net"]) < 1e-6
                            assert (
                                abs(
                                    values["settled"]
                                    - values["gross"]
                                    + values["fees"]
                                    + values["funding"]
                                )
                                < 1e-6
                            )
                            row = dict(
                                id=(base - 1) * len(FILTERS) + fi + 1,
                                tf=tf,
                                period=period,
                                poles=poles,
                                mult=mult,
                                fast=fast,
                                slow=slow,
                                cci=n,
                                limit=limit,
                                rr=rr,
                                stop=stop,
                                **values,
                            )
                            row["base_net"] = calc(0, len(raw), 0)[0][3]
                            row.update(
                                {f"y{k + 1}": float(v) for k, v in enumerate(years)}
                            )
                            row["years"] = int((years > 0).sum())
                            for label, lo, hi in [
                                ("train", 0, int(ends[3])),
                                ("test", int(ends[3]), len(raw)),
                            ]:
                                sub = calc(lo, hi)[0]
                                for key in ("net", "wr", "trades"):
                                    row[label + "_" + key] = sub[KEYS.index(key)]
                            row.update(di=di, adx=adx, base_id=base)
                            rows.append(row)
                return sorted(rows, key=lambda r: r["id"])

            with ThreadPoolExecutor(max_workers=3) as pool:
                for rows in pool.map(block, enumerate(blocks)):
                    if writer is None:
                        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
                        writer.writeheader()
                    assert rows[0]["id"] == total + 1
                    writer.writerows(rows)
                    f.flush()
                    total += len(rows)
                    print(
                        tf,
                        rows[0]["period"],
                        rows[0]["poles"],
                        total,
                        round(time.monotonic() - t0, 1),
                        flush=True,
                    )
    assert total == 46656 * len(FILTERS)
    output.with_suffix(".part").replace(output)


if __name__ == "__main__":
    run_grid()
