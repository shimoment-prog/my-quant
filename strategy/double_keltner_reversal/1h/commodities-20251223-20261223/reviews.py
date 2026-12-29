"""Prepare strategy review pages using the existing chart and Archify renderer."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from markets import HERE, BJ
from run import read


def one(case):
    import build_review as br

    # The current skill already renders both timestamps and 13 columns.
    base_replace = br.replace_once

    def adapt(content, before, after):
        if 'id="eth-exit-time-header"' in content and before.startswith(
            (
                'id="eth-time-header"',
                "${esc(fmtDate(t.entry_time))}</td><td>${price",
                'colspan="12">没有符合',
                'colspan="7">全区间合计',
            )
        ):
            assert "formatExitTime(t)" in content and 'colspan="8">全区间合计' in content
            return content
        return base_replace(content, before, after)

    br.replace_once = adapt
    original = br.write_explainer

    def write(output, result, audit):
        original(output, result, audit)
        p = output / "candidate.archify.md"
        meta = result["meta"]
        start, end = [
            datetime.fromtimestamp(meta[k], BJ).strftime("%Y-%m-%d %H:%M") for k in ("start_time", "end_time")
        ]
        raw = p.read_text()
        scope = next(line for line in raw.splitlines() if line.startswith("@answer scope="))
        raw = raw.replace(scope, f'@answer scope="{meta["symbol"]} · 1 小时 · {start} 至 {end} 北京时间"')
        raw = raw.replace(
            "行情来自币安官方归档。年度区间结束时间排他，另取",
            "行情来自币安官方归档和公开接口。结束时间不计入，另取",
        )
        raw = raw.replace("区间首月从", "按 UTC 统计，区间首月从").replace("预热K线", "预热 K 线")
        raw = raw.replace("止盈止损的 1:1 使用扣费前距离。", "止盈止损按扣费前的 1∶1 距离设定。")
        if audit["stops_at_or_beyond_initial_margin_distance"]:
            raw += f"\n其中 {audit['stops_at_or_beyond_initial_margin_distance']} 笔的计划止损距离达到或超过 10%。使用 10 倍逐仓杠杆时，实际可能先触发强平。\n"
        p.write_text(raw)

    br.write_explainer = write
    sys.argv = [str(__file__), "--run-dir", str(case)]
    br.main()


def render(case):
    out = case / "results"
    dest = out / "review/review.html"
    log = out / "review.log"
    if dest.exists() and dest.stat().st_mtime > max(
        (out / "result.json").stat().st_mtime, HERE.joinpath("reviews.py").stat().st_mtime
    ):
        return
    with log.open("w") as f:
        ret = subprocess.run(
            [sys.executable, "-B", __file__, "one", str(case)], stdout=f, stderr=subprocess.STDOUT
        )
    if ret.returncode or not dest.exists() or not (out / "review/review.manifest.json").exists():
        raise RuntimeError(str(case) + " " + log.read_text()[-1300:])
    if (out / "trade-ledger.csv").read_bytes() != (out / "review/trade-ledger.csv").read_bytes():
        raise ValueError(str(case))
    print("OK", case.parents[1].name, case.name, flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["one"]:
        from pathlib import Path

        one(Path(sys.argv[2]))
    else:
        mapping = read(HERE / "mapping.json")
        jobs = {}
        for mode in sys.argv[1:] or ["available"]:
            for name in mapping[mode].values():
                run = HERE / "symbols" / name
                jobs.update({run / "cases" / r["case"]: None for r in read(run / "ranking.json")})
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(render, jobs))
