"""Build the selected sweep cases' paired offline reviews, using the original Gaussian chart."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "report"))
import build_review as template  # noqa: E402

sys.path.insert(0, str(template.SKILL / "scripts"))
import render_review as renderer  # noqa: E402

read = template.read_json
replace = template.replace_once


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def filters(cfg):
    floor, cap = cfg["min_stop_pct"], cfg.get("max_stop_pct", 0)
    distance = f"{floor:g}% ≤ 止损距离" if floor else "止损距离"
    if cap:
        distance += f" < {cap:g}%"
    elif not floor:
        distance += "不限"
    return " · ".join(
        (
            f"{cfg['interval']} 高斯 {cfg['gaussian_period']} / {cfg['gaussian_poles']} 极",
            f"{cfg['reward_risk']:g}R",
            f"顺向 DI ≥ {cfg['di_min']:g}" if cfg["di_min"] else "DI 不限",
            f"ADX > {cfg['adx_min']:g}" if cfg["adx_min"] else "ADX 不限",
            distance,
        )
    )


def verify(result, comparison, cfg):
    summary = result["summary"]
    if not (
        result["meta"]["interval"] == cfg["interval"]
        and result["meta"]["symbol"] == cfg["symbol"]
        and summary["closed_trades"] == comparison["trades"]
        and summary["wins"] == comparison["wins"]
        and abs(summary["closed_net_pnl"] - comparison["net_pnl"]) < 1e-6
        and abs(summary["final_equity"] - comparison["final_equity"]) < 1e-6
    ):
        raise ValueError("Inconsistent comparison, summary or configuration")
    dmi = {
        s["id"]: {v["time"]: v["value"] for v in s["values"]}
        for s in result["indicators"]
        if s["id"] in ("di_plus", "di_minus", "adx")
    }
    for t in result["trades"]:
        when = t["key_time"]
        gap = (dmi["di_plus"][when] - dmi["di_minus"][when]) * t["side"]
        distance = abs(t["reference"] - t["stop"]) / t["reference"] * 100
        if (
            abs(gap - t["di_gap"]) > 1e-6
            or abs(dmi["adx"][when] - t["adx"]) > 1e-6
            or abs(t["stop_pct"] - distance) > 1e-6
            or (cfg["di_min"] and t["di_gap"] < cfg["di_min"])
            or (cfg["adx_min"] and t["adx"] <= cfg["adx_min"])
            or t["stop_pct"] + 1e-9 < cfg["min_stop_pct"]
            or (cfg.get("max_stop_pct") and t["stop_pct"] >= cfg["max_stop_pct"])
        ):
            raise ValueError(f"Indicator mismatch for trade {t['id']}")


def ledger(path, result):
    renderer.write_ledger(path, result)
    template.enrich(path, result)
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    rows[0][3:3] = ["是否加码", "DI 差（按交易方向）", "ADX14", "止损距离（%）"]
    rows[0][rows[0].index("其他成本")] = "净付资金费"
    for row, t in zip(rows[1:], result["trades"]):
        row[3:3] = ["是" if t["stage"] else "否", *[round(t[k], 9) for k in ("di_gap", "adx", "stop_pct")]]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def chart(folder, result, paired, cfg):
    for s in result["indicators"]:
        if s["id"] in ("di_plus", "di_minus", "adx"):
            s.update(group="DMI 与 ADX · 14", levels=[])
            if s["id"] == "adx" and cfg["adx_min"]:
                s["levels"] = [cfg["adx_min"]]
    fragment = folder / "chart-fragment.html"
    template.render_chart(renderer, result, paired, folder / "trade-ledger-base.csv", fragment)
    html = fragment.read_text()
    html = replace(html, "ind.group?'MACD':'副图'", "ind.id==='dif'?'MACD':ind.group?'DMI':'副图'")
    html = replace(
        html,
        '<th id="eth-time-header">',
        '<th>顺向 DI 差</th><th>ADX14</th><th>止损距离</th><th id="eth-time-header">',
    )
    html = replace(
        html,
        "</button></td><td>${esc(fmtDate(t.entry_time))}",
        "</button></td><td>${fmt(t.di_gap,4)}</td><td>${fmt(t.adx,4)}</td><td>${fmt(t.stop_pct,4)}%</td><td>${esc(fmtDate(t.entry_time))}",
    )
    html = replace(html, 'colspan="13">没有符合', 'colspan="16">没有符合')
    html = replace(html, 'colspan="8">全区间', 'colspan="11">全区间')
    html = replace(html, "<th>其他成本</th>", "<th>净付资金费</th>")
    html = replace(
        html,
        "出场时间显示为区间时",
        "顺向 DI 差按多单正 DI 减负 DI、空单负 DI 减正 DI 计算。止损距离按信号收盘价计算。出场时间显示为区间时",
    )
    start = html.index("    q('eth-export-ledger').addEventListener")
    end = html.index("    function theme()", start)
    encoded = base64.b64encode((folder / "trade-ledger.csv").read_bytes()).decode()
    # The download in the page is the very same CSV verified on disk.
    html = (
        html[:start]
        + """    q('eth-export-ledger').addEventListener('click',()=>{
      const download=document.createElement('a');
      download.download='trade-ledger.csv';
      download.href='data:text/csv;charset=utf-8;base64,"""
        + encoded
        + """';
      download.click();
    });
"""
        + html[end:]
    )
    if len(html.encode()) > 16_000_000:
        raise ValueError("Chart exceeds the self-contained review size limit")
    fragment.write_text(html)


def report(folder, result, paired, cfg):
    renderer.write_report(folder, result)
    draft = folder / "candidate.archify.md"
    text = draft.read_text()
    meta = result["meta"]
    amount = paired[0]["final_equity"] - meta["initial_capital"]
    title = f"{meta['symbol']} · 高斯通道顺势突破与加码 · {meta['interval']}"
    text = replace(text, "策略回测与逐笔交易账单", title)
    text = replace(
        text,
        "本次已平仓",
        f"本组期末净额 **{amount:+,.2f} USDT**，最大回撤 **{paired[0]['max_drawdown_pct']:.2f}%**。本次已平仓",
    )
    text = replace(
        text,
        "## 本次使用什么策略和参数？",
        template.comparison_markdown(paired) + template.details(paired) + "## 本次使用什么策略和参数？",
    )
    text = replace(text, "| 策略 | ", f"| 当前组合 | {renderer.inline(filters(cfg))} |\n| 策略 | ")
    text = text.replace("其他成本", "资金费").replace("净盈亏（USDT）", "已平净额（USDT）")
    text = text.partition("## 交付前如何检查？")[0].rstrip() + "\n"
    draft.write_text(text)
    dest = folder / "backtest-report.html"
    args = ["node", str(renderer.resolve_archify()), "finalize", "explainer", str(draft), str(dest), "--json"]
    cp = subprocess.run(args, cwd=folder, text=True, capture_output=True)
    if cp.returncode or not json.loads(cp.stdout)["ok"]:
        raise RuntimeError(cp.stdout[-1600:] + cp.stderr[-400:])
    receipt = read(dest.with_suffix(".finalize.json"))
    if receipt["update"]["noticeRequired"]:
        print(receipt["update"], flush=True)
    evidence = read(dest.with_suffix(".finalize-summary.json"))
    if evidence["diagnostics"]:
        print(folder, evidence["diagnostics"], flush=True)
    if not evidence["ok"] or evidence["artifact"]["sha256"] != digest(dest):
        raise ValueError("Invalid Archify receipt")


def build(case):
    src = case / "results"
    folder = src / "review"
    manifest = folder / "review.manifest.json"
    files = [case / "request.json", src / "result.json", src / "result-base.json", src / "comparison.json"]
    inputs = {f.name: digest(f) for f in [*files, Path(__file__), Path(template.__file__)]}
    if (
        manifest.is_file()
        and (folder / "source-hashes.json").is_file()
        and read(folder / "source-hashes.json") == inputs
    ):
        if read(manifest)["artifact_sha256"] == digest(folder / "review.html"):
            return f"{case.name} cached"
    cfg = read(files[0])
    paired = read(files[3])
    result = renderer.validate_result(read(files[1]))
    verify(result, paired[0], cfg)
    base = renderer.validate_result(read(files[2]))
    verify(base, paired[1], cfg)
    if folder.is_dir() and any(folder.iterdir()):
        raise ValueError(f"{folder} already contains a different or partial review, choose a fresh output")
    folder.mkdir(exist_ok=True)
    ledger(folder / "trade-ledger-base.csv", base)
    del base
    ledger(folder / "trade-ledger.csv", result)
    meta = result["meta"]
    original_name = meta["strategy_name"]
    meta["strategy_name"] = "顺势突破加码 · " + filters(cfg)
    chart(folder, result, paired, cfg)
    meta["strategy_name"] = original_name
    report(folder, result, paired, cfg)
    template.write_json(folder / "summary.json", result["summary"])
    validated = folder / "validated-result.json"
    template.write_json(validated, result)
    title = f"{meta['symbol']} · 高斯突破 · {filters(cfg)}"
    dates = [renderer.local_text(meta[key], meta["timezone"]) for key in ("start_time", "end_time")]
    period = f"{dates[0]} — {dates[1]} · {meta['interval']} · {meta['market']}"
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(renderer.ROOT / "scripts/build_archify_review.py"),
            "--chart-fragment",
            str(folder / "chart-fragment.html"),
            "--report",
            str(folder / "backtest-report.html"),
            "--output",
            str(folder / "review.html"),
            "--title",
            title,
            "--period-label",
            period,
            "--result",
            str(validated),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    proof = read(manifest)
    if (
        proof["artifact_sha256"] != digest(folder / "review.html")
        or not proof["interactive_equity"]["daily_points"]
    ):
        raise ValueError(f"{case} invalid review")
    template.write_json(folder / "source-hashes.json", inputs)
    return f"{case.name} OK {len(result['trades'])} trades"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=ROOT / "results/cases")
    args = parser.parse_args()
    cases = sorted(p.parents[1] for p in args.cases.resolve().glob("*/results/comparison.json"))
    if not cases:
        raise SystemExit("No cases with comparison.json")
    with ProcessPoolExecutor(2) as pool:
        for status in pool.map(build, cases):
            print(status, flush=True)


if __name__ == "__main__":
    main()
