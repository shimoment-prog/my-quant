#!/usr/bin/env python3
"""Build offline trade-review pages for the five-year XRP run."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path


RUN = Path(__file__).resolve().parent
STRATEGY = RUN.parents[1]
sys.path.insert(0, str(STRATEGY))
import build_review


def import_script(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


renderer = import_script(
    "strategy_backtest_renderer", build_review.SKILL / "scripts/render_review.py"
)
shell_util = import_script(
    "strategy_backtest_shell", build_review.SKILL / "scripts/build_archify_review.py"
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compact_chart_data(result):
    # The underlying audited records retain all fields. The chart needs only
    # OHLC and indicator values, and arrays prevent repeating keys on each bar.
    return {
        "meta": result["meta"],
        "summary": result["summary"],
        "trades": result["trades"],
        "candles": [
            [bar[key] for key in ("time", "open", "high", "low", "close")]
            for bar in result["candles"]
        ],
        "indicators": [
            {
                **indicator,
                "values": [[point["time"], point["value"]] for point in indicator["values"]],
            }
            for indicator in result["indicators"]
        ],
    }


def make_chart(result, fragment_path):
    renderer.render_fragment(compact_chart_data(result), fragment_path)
    build_review.augment_chart(fragment_path)
    fragment = fragment_path.read_text(encoding="utf-8")
    fragment = build_review.replace_once(
        fragment,
        "    const LC=window.LightweightCharts,meta=data.meta,summary=data.summary,bars=data.candles,trades=data.trades,indicators=data.indicators||[];",
        """    const LC = window.LightweightCharts;
    const {meta, summary, trades} = data;
    const bars = data.candles.map(([time, open, high, low, close]) => ({time, open, high, low, close}));
    const indicators = data.indicators.map(indicator => ({
      ...indicator,
      values: indicator.values.map(([time, value]) => ({time, value}))
    }));""",
    )
    fragment = build_review.replace_once(
        fragment, 'href="trade-ledger.csv" download', 'href="../trade-ledger.csv" download'
    )
    title = escape(f"{result['meta']['strategy_name']} · {result['meta']['symbol']}")
    return (
        '<!doctype html><html lang="zh-CN" data-theme="dark"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title><style>{shell_util.CHART_STYLE}</style>"
        f"</head><body>{fragment}</body></html>"
    )


def with_interactive_equity(report, result):
    months = [
        {key: row[key] for key in ("month", "equity", "pnl")}
        for row in result["engine_summary"]["monthly"]
    ]
    meta = result["meta"]
    payload = {"currency": meta["currency"], "initial": meta["initial_capital"], "months": months}
    template = (RUN / "monthly_equity.template.html").read_text(encoding="utf-8")
    panel = build_review.replace_once(template, "__EQUITY_DATA_JSON__", renderer.json_script(payload))
    # The validated Archify file keeps its print-ready chart. Replace that block
    # only in the HTML document embedded by the interactive review shell.
    image = re.compile(
        r'(<section\b[^>]*\bid="account-equity"[^>]*>[^<]*(?:(?!</section>).)*?'
        r'<div class="panel-body">)\s*<div class="block block-image"[^>]*>'
        r'\s*<figure\b[^>]*>.*?</figure>\s*</div>',
        re.DOTALL,
    )
    embedded, replacements = image.subn(lambda match: match[1] + panel, report)
    if replacements != 1:
        raise ValueError("找不到唯一的 Archify 账户资金变化图")
    return embedded


def review_case(case):
    results = case / "results"
    source = results / "result.json"
    ledger = results / "trade-ledger.csv"
    audit = json.loads((results / "audit.json").read_text())
    raw_result = source.read_bytes()
    source_hash = hashlib.sha256(raw_result).hexdigest()
    if audit["status"] != "pass" or audit["result_sha256"] != source_hash:
        raise ValueError(f"{case.name} 的回测结果与审计记录不一致")

    output = results / "review"
    output.mkdir(exist_ok=True)
    result = renderer.validate_result(json.loads(raw_result))
    del raw_result
    with tempfile.TemporaryDirectory() as directory:
        temporary = Path(directory)
        ledger_check = temporary / "trade-ledger.csv"
        renderer.write_ledger(ledger_check, result)
        ledger_hash = digest(ledger)
        if digest(ledger_check) != ledger_hash:
            raise ValueError(f"{case.name} 的交易账单与回测结果不一致")
        chart = make_chart(result, temporary / "chart-fragment.html")

    build_review.write_explainer(output, result, audit)
    candidate = output / "candidate.archify.md"
    candidate.write_text(
        build_review.replace_once(candidate.read_text(encoding="utf-8"), "年度区间结束时间排他", "回测区间结束时间排他"),
        encoding="utf-8",
    )
    report = output / "backtest-report.html"
    delivery = subprocess.run(
        [
            shutil.which("node") or "node",
            str(renderer.resolve_archify()),
            "finalize",
            "explainer",
            str(candidate),
            str(report),
            "--json",
        ],
        cwd=output,
        capture_output=True,
        text=True,
    )
    if delivery.returncode:
        raise ValueError(
            f"{case.name} 的 Archify 报告生成失败\n{delivery.stdout}\n{delivery.stderr}"
        )
    receipt = report.with_suffix(".delivery.json")
    report_hash = digest(report)
    if json.loads(receipt.read_text())["artifact"]["sha256"] != report_hash:
        raise ValueError(f"{case.name} 的 Archify 报告与凭据不一致")

    meta = result["meta"]
    title = f"{meta['strategy_name']} · {meta['symbol']}"
    start = renderer.local_text(meta["start_time"], meta["timezone"])
    end = renderer.local_text(meta["end_time"], meta["timezone"])
    period = f"{start} — {end} · {meta['interval']} · {meta['market']}"
    shell = (build_review.SKILL / "assets/archify_review_shell.template.html").read_text(encoding="utf-8")
    if shell.count("__REVIEW_TITLE_HTML__") != 2:
        raise ValueError("回看模板标题位置发生变化")
    shell = shell.replace("__REVIEW_TITLE_HTML__", escape(title))
    shell = build_review.replace_once(shell, "__REVIEW_PERIOD_HTML__", escape(period))
    shell = build_review.replace_once(shell, "__CHART_DOCUMENT_JSON__", shell_util.script_json(chart))
    embedded_report = with_interactive_equity(report.read_text(encoding="utf-8"), result)
    shell = build_review.replace_once(
        shell, "__EXPLAINER_DOCUMENT_JSON__", shell_util.script_json(embedded_report)
    )
    shell = build_review.replace_once(
        shell, "selectView('chart');", "selectView(location.hash === '#account-equity' ? 'report' : 'chart');"
    )
    encoded_review = shell.encode("utf-8")
    staged = output / "review.html.tmp"
    staged.write_bytes(encoded_review)
    page = output / "review.html"
    staged.replace(page)
    manifest = {
        "artifact": str(page),
        "artifact_sha256": hashlib.sha256(encoded_review).hexdigest(),
        "title": title,
        "period_label": period,
        "source_result_sha256": source_hash,
        "ledger_sha256": ledger_hash,
        "archify_report": str(report),
        "archify_report_sha256": report_hash,
        "archify_delivery_receipt": str(receipt),
        "chart_bars": len(result["candles"]),
        "trade_count": len(result["trades"]),
        "interactive_equity_months": len(result["engine_summary"]["monthly"]),
    }
    (output / "review.manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"{case.name}: {len(encoded_review):,} bytes, {len(result['candles']):,} chart bars", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", type=Path)
    args = parser.parse_args()
    cases = [path.resolve() for path in args.cases] or sorted((RUN / "cases").glob("*"))
    if not cases:
        parser.error("找不到已完成的回测")
    for case in cases:
        review_case(case)


if __name__ == "__main__":
    main()
