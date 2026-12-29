"""Bind DMI columns to the chart template which now includes an exit time column."""

from concurrent.futures import ThreadPoolExecutor
import sys
import subprocess
from pathlib import Path
from backtest import ROOT, read, digest
import reviews
import build_review


def one(case):
    previous = build_review.replace_once

    def adjust(doc, before, after):
        if before == ">进场时间</th><th>平仓时间或区间" and 'id="eth-exit-time-header"' in doc:
            header = '<th id="eth-exit-time-header">'
            return previous(doc, header, "<th>DI 差（按交易方向）</th><th>ADX14</th>" + header)
        return previous(doc, before, after)

    build_review.replace_once = adjust
    reviews.one(case)


def check(row):
    f = ROOT / row["review"]
    out = f.parents[1]
    with (out / "build.log").open("w") as log:
        ret = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(out.parent)],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    if ret.returncode:
        raise RuntimeError((out / "build.log").read_text()[-1400:])
    assert read(f.parent / "review.manifest.json")["artifact_sha256"] == digest(f)
    assert read(f.parent / "backtest-report.finalize-summary.json")["ok"]
    print(f.parent.parent.parent.name, "OK", flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        one(Path(sys.argv[1]))
    else:
        with ThreadPoolExecutor(2) as pool:
            list(
                pool.map(
                    check,
                    [
                        row
                        for row in read(ROOT / "scores.json") + read(ROOT / "sensitivity.json")
                        if row["limit"] is not None
                    ],
                )
            )
