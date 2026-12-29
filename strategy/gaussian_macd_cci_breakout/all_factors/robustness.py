"""Check how the three leaders behave around the lower edge of the search grid."""

from pathlib import Path
import csv
import json
import math

import numpy as np
from grid import (
    DATA,
    DATES,
    START,
    END,
    WARM,
    KEYS,
    sa,
    aggregate,
    apply_filter,
    cci_line,
    dif_line,
    dmi,
    features,
    gaussian,
    read_source,
    replay,
)

OUT = Path(__file__).resolve().parent / "results"


def main():
    rows = []
    selected = json.loads((OUT / "selected.json").read_text())[:3]
    candles, marks, minute = read_source()
    sec = 3600
    offset = (START - WARM) // sec
    bars, m = [aggregate(v, 4) for v in (candles, marks)]
    rates = sa.read_funding(DATA / "funding.csv", START, END, sec)
    full = np.array(
        [
            (
                b.open,
                b.high,
                b.low,
                b.close,
                k.close,
                math.prod(rates.get(b.time, (0.0, 0.0))),
            )
            for b, k in zip(bars, m)
        ]
    )
    raw = full[offset:]
    dm = dmi(bars, 14)[offset:]
    ends = np.array([(t - START) // sec for t in DATES[1:]], dtype=np.int64)
    for r in selected:
        assert r["tf"] == "1h" and r["period"] == 100
        dif = dif_line(full, r["fast"], r["slow"])

        def evaluate(period, cci, di, adx, kind):
            x = features(
                full,
                gaussian(full, period, r["poles"]),
                dif,
                cci_line(full, cci),
                r["mult"],
                offset,
            )
            if di or adx:
                apply_filter(
                    x,
                    x[:, 2].copy(),
                    dm,
                    di if di else -np.inf,
                    adx if adx else -np.inf,
                )
            vals, annual = replay(
                raw, x, minute, 60, ends, 0, len(raw), r["rr"], r["limit"], r["stop"], 3
            )
            row = dict(
                parent_id=r["id"],
                changed=kind,
                period=period,
                cci=cci,
                di=di,
                adx=adx,
                **dict(zip(KEYS, vals)),
                years=int(sum(annual > 0)),
            )
            rows.append(row)
            if kind == "reference":
                assert all(math.isclose(r[k], row[k], abs_tol=1e-7) for k in KEYS)
            return row

        evaluate(100, r["cci"], r["di"], r["adx"], "reference")
        for period in [80, 90, 95, 105, 110, 120]:
            evaluate(period, r["cci"], r["di"], r["adx"], "period")
        for delta in [-2, -1, 1, 2]:
            evaluate(100, r["cci"] + delta, r["di"], r["adx"], "cci")
        for d, a in ((0, 0), (r["di"], 0), (0, r["adx"])):
            evaluate(100, r["cci"], d, a, "filters")
    with (OUT / "robustness.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    for x in rows:
        print(
            x["parent_id"],
            x["period"],
            x["cci"],
            x["di"],
            x["adx"],
            round(x["net"], 2),
            round(x["wr"], 2),
            round(x["dd"], 2),
            x["years"],
        )


if __name__ == "__main__":
    main()
