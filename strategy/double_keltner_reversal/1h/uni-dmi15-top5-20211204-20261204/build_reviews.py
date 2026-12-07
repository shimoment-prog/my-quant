#!/usr/bin/env python3
"""Build offline hourly DMI and DMI with ADX trade reviews."""
from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

RUN = Path(__file__).resolve().parent
STRATEGY = RUN.parents[1]
SKILL = STRATEGY.parents[2] / "my-work-skill" / "strategy-backtest"
sys.path.insert(0, str(STRATEGY))
sys.path.insert(0, str(SKILL / "scripts"))

import build_review
import render_review as renderer
from directional_movement import wilder_indicators

STEP_SECONDS = 3600
CASE_KEYS = (
    "80-2.5-3.5", "30-3-4", "100-2.5-3.5", "80-2.75-3.75", "100-2.75-3.75",
)


def entry_indicator_length(result, *, infer_missing=False):
    length = result["meta"]["parameters"].get("dmi_length")
    if length is not None and build_review.attach_entry_indicators(result):
        return length
    ids = ("dmi_plus", "dmi_minus", "adx")
    series = {line["id"]: line["values"] for line in result["indicators"] if line["id"] in ids}
    if len(series) == len(ids):
        plus, minus, adx = (
            {point["time"]: Decimal(str(point["value"])) for point in series[key]} for key in ids
        )
        values = {time: (plus[time], minus[time], value) for time, value in adx.items()}
    elif not infer_missing:
        return None
    else:
        candles = result["candles"]
        prices = [{key: Decimal(str(bar[key])) for key in ("high", "low", "close")} for bar in candles]
        dmi = wilder_indicators(prices, length or 14, include_directional=True)
        values = {bar["time"]: (plus, minus, adx)
                  for bar, (_, adx, _, plus, minus) in zip(candles, dmi) if adx is not None}
    build_review.attach_entry_indicators(result, values)
    return length or 14


def render_chart(result, fragment, *, entry_dmi_length=None):
    has_dmi_chart = "dmi_length" in result["meta"]["parameters"]
    chart_fields = ("meta", "summary", "trades", "candles", "indicators")
    payload = build_review.compact_chart(result) if has_dmi_chart else {key: result[key] for key in chart_fields}
    renderer.render_fragment(payload, fragment)
    build_review.augment_chart(fragment, entry_dmi_length=entry_dmi_length, dmi_pane=has_dmi_chart,
                               compact=has_dmi_chart)
    markup = fragment.read_text(encoding="utf-8")
    replace_once = build_review.replace_once
    markup = replace_once(markup, 'href="trade-ledger.csv" download', 'href="../trade-ledger.csv" download')
    fragment.write_text(markup, encoding="utf-8")


def run_command(arguments, *, cwd=None):
    command = subprocess.run(arguments, cwd=cwd, text=True, capture_output=True)
    if command.returncode:
        raise ValueError(f"{arguments[0]} 执行失败\n{command.stdout}\n{command.stderr}")
    return json.loads(command.stdout)


def build_case(case, *, infer_missing=False):
    results = case / "results"
    source = results / "result.json"
    ledger = results / "trade-ledger.csv"
    raw = source.read_bytes()
    result_hash = hashlib.sha256(raw).hexdigest()
    result = renderer.validate_result(json.loads(raw))
    del raw
    output = results / "review"
    output.mkdir(exist_ok=True)
    page = output / "review.html"
    manifest_path = page.with_suffix(".manifest.json")
    previous_manifest = {}
    if manifest_path.is_file():
        previous_manifest = json.loads(manifest_path.read_bytes())
    infer_missing = infer_missing or previous_manifest.get("entry_indicator_columns", False)
    dmi_length = entry_indicator_length(result, infer_missing=infer_missing)
    with tempfile.TemporaryDirectory() as tmp:
        temporary = Path(tmp)
        ledger_check = temporary / "trade-ledger.csv"
        renderer.write_ledger(ledger_check, result)
        expected_ledger = ledger_check
        if dmi_length is not None:
            expected_ledger = temporary / "trade-ledger-with-indicators.csv"
            build_review.write_indicator_ledger(ledger_check, expected_ledger, result["trades"], dmi_length)
        existing_ledger = ledger.read_bytes()
        if existing_ledger not in (ledger_check.read_bytes(), expected_ledger.read_bytes()):
            raise ValueError(f"{case.name} 的交易账单与回测结果不一致")

        fragment = output / "chart-fragment.html"
        render_chart(result, fragment, entry_dmi_length=dmi_length)
        report = output / "backtest-report.html"
        if not report.is_file() or previous_manifest.get("source_result_sha256") != result_hash:
            renderer.write_report(output, result)
            archify = run_command([
                shutil.which("node") or "node", str(renderer.resolve_archify()),
                "finalize", "explainer", str(output / "candidate.archify.md"), str(report), "--json",
            ], cwd=output)
            if archify["status"] != "pass":
                raise ValueError(f"{case.name} 的 Archify 报告未通过")

        shell_template = SKILL / "assets/archify_review_shell.template.html"
        shell = temporary / "review-shell.html"
        shell.write_text(build_review.replace_once(
            shell_template.read_text(encoding="utf-8"),
            "selectView('chart');",
            "selectView(location.hash === '#account-equity' ? 'report' : 'chart');",
        ), encoding="utf-8")
        meta = result["meta"]
        start = renderer.local_text(meta["start_time"], meta["timezone"])
        end = renderer.local_text(meta["end_time"], meta["timezone"])
        manifest = run_command([
            sys.executable, str(SKILL / "scripts/build_archify_review.py"),
            "--chart-fragment", str(fragment), "--report", str(report), "--result", str(source),
            "--output", str(page), "--title", f"{meta['strategy_name']} · {meta['symbol']}",
            "--period-label", f"{start} — {end} · {meta['interval']} · {meta['market']}",
            "--shell", str(shell),
        ])
        if existing_ledger != expected_ledger.read_bytes():
            staged_ledger = ledger.with_suffix(".tmp")
            shutil.copyfile(expected_ledger, staged_ledger)
            staged_ledger.replace(ledger)
    manifest["source_result_sha256"] = result_hash
    manifest["ledger_sha256"] = hashlib.sha256(ledger.read_bytes()).hexdigest()
    manifest["chart_bars"] = ((meta["end_time"] - meta["start_time"]) // STEP_SECONDS
                              if "dmi_length" in meta["parameters"] else len(result["candles"]))
    manifest["trade_count"] = len(result["trades"])
    if dmi_length is not None:
        manifest["entry_indicator_columns"] = True
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print(f"{case.name}  {manifest['chart_bars']:,} K 线  {manifest['trade_count']:,} 笔  {page.stat().st_size:,} 字节",
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", metavar="CASE")
    parser.add_argument("--run-dir", type=Path, default=RUN)
    parser.add_argument("--entry-indicators", action="store_true",
                        help="Show DMI14 trade values even when the strategy did not use them")
    args = parser.parse_args()
    if not args.cases and args.run_dir.resolve() != RUN:
        parser.error("Specify the cases to render from the selected run")
    run = args.run_dir.resolve()
    if any(Path(key).name != key or key in (".", "..") or
           not (run / "cases" / key / "results" / "result.json").is_file() for key in args.cases):
        parser.error("案例须对应 cases 目录内已完成的回测")
    for key in args.cases or CASE_KEYS:
        build_case(run / "cases" / key, infer_missing=args.entry_indicators)


if __name__ == "__main__":
    main()
