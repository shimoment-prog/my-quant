"""Serial, offline Archify reviews of the locked Gaussian parameter sets."""

from __future__ import annotations

import argparse
import base64
import csv
import gc
import hashlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from sweep import reviews as annual  # noqa: E402

template, renderer = annual.template, annual.renderer
read, replace = annual.read, annual.replace


class Series(list):
    """Share immutable candle, indicator and equity arrays during the validator's deep copy."""

    def __deepcopy__(self, memo):
        return self


def load_result(path, row, cfg):
    raw = read(path)
    for key in ("candles", "equity"):
        raw[key] = Series(raw[key])
    for ind in raw["indicators"]:
        ind["values"] = Series(ind["values"])
    result = renderer.validate_result(raw)
    del raw
    annual.verify(result, row, cfg)
    meta, summary = result["meta"], result["summary"]
    if (
        meta["start_time"] != datetime.fromisoformat(cfg["start"]).timestamp()
        or meta["end_time"] != datetime.fromisoformat(cfg["end_exclusive"]).timestamp()
        or meta["timezone"] != cfg["timezone"]
        or summary["losses"] != row["losses"]
        or summary["open_trades"] != row["open_trades"]
        or abs(result["equity"][-1]["equity"] - row["final_equity"]) > 1e-6
    ):
        raise ValueError(f"Period, count or final equity mismatch in {path}")
    return result


def column(values, scale):
    """Signed delta varints, zero reserved for a missing value. Preserve all chart digits."""
    data = bytearray()
    previous = 0
    for value in values:
        if value is None:
            data.append(0)
            continue
        point = round(value * scale)
        if point / scale != value:
            raise ValueError(f"Price or chart point lost precision: {value}")
        delta = point - previous
        previous = point
        n = (delta * 2 + 1) if delta >= 0 else -2 * delta
        while n >= 128:
            data.append(128 | (n & 127))
            n >>= 7
        data.append(n)
    return base64.b64encode(data).decode("ascii")


def packed_json(payload):
    """Use all rows of the regular chart, including the original eight-decimal indicators."""
    bars = payload.pop("candles")
    payload["count"] = len(bars)
    payload["prices"] = [column((b[i] for b in bars), 100) for i in range(4)]
    for indicator in payload["indicators"]:
        indicator["values"] = column(indicator["values"], 100_000_000)
    return renderer.json_script(payload)


# Decode without a network request or a third-party codec. Index the shared uniform time grid
# directly, avoiding millions of extra per-point objects and map entries in the browser.
PACKED_DECLARATION = """
    const LC = window.LightweightCharts;
    const {meta, summary, trades, firstTime, intervalSeconds, count} = data;
    const indexAt = time => (time-firstTime)/intervalSeconds;
    const unpack = (encoded,scale) => {
      const bytes = atob(encoded), result = new Float64Array(count);
      let previous=0, offset=0;
      for(let i=0;i<count;i++){
        let n=0, factor=1, byte;
        do {
          byte = bytes.charCodeAt(offset++);
          if(!Number.isFinite(byte) || factor>2**49)throw new Error('图表数据不完整');
          n += (byte & 127)*factor;
          factor *= 128;
        } while(byte & 128);
        if(n===0){ result[i]=NaN; continue; }
        previous += n%2 ? (n-1)/2 : -n/2;
        result[i]=previous/scale;
      }
      if (offset !== bytes.length)throw new Error('图表数据行数不符');
      return result;
    };
    const [opens,highs,lows,closes] = data.prices.map(c=>unpack(c,100));
    const bars = Array.from({length:count},(_,i)=>({
      time:firstTime+i*intervalSeconds,open:opens[i],high:highs[i],low:lows[i],close:closes[i]
    }));
    const indicators = data.indicators.map(({values,...ind})=>({...ind,values:unpack(values,100000000)}));
    delete data.prices;
    delete data.indicators;"""


def render_chart(folder, result, paired, cfg):
    # The legacy helper's JSON hook is used only inside this serial chart build.
    proxy = SimpleNamespace(ROOT=renderer.ROOT, json_script=packed_json)
    with patch.object(annual, "renderer", proxy):
        annual.chart(folder, result, paired, cfg)
    fragment = folder / "chart-fragment.html"
    html = replace(
        fragment.read_text(), template.COMPACT_DECLARATION, PACKED_DECLARATION
    )
    html = replace(
        html,
        "const candleByTime=new Map(bars.map((b,i)=>[b.time,{...b,index:i}]));",
        "const candleByTime={get:t=>bars[indexAt(t)]};",
    )
    html = replace(
        html,
        "const valueMaps=new Map(indicators.map(ind=>[ind.id,new Map(ind.values.map(v=>[v.time,v.value]))]));",
        "const valueMaps=new Map(indicators.map(ind=>[ind.id,{get:t=>ind.values[indexAt(t)]}]));",
    )
    html = replace(html, "minBarSpacing:.01", "minBarSpacing:.001")
    html = html.replace("其他成本", "净付资金费")
    if len(html.encode()) >= 16_000_000:
        raise ValueError("Chart exceeds the offline fragment limit")
    fragment.write_text(html)


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(2**20), b""):
            result.update(block)
    return result.hexdigest()


def ledger(folder, result, row, name):
    path = folder / name
    annual.ledger(path, result)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        trades = list(csv.DictReader(stream))
    codes = [t["Win/Loss（净）"] for t in trades]
    net = sum(float(t["净盈亏 USDT"]) for t in trades if t["Win/Loss（净）"] != "Open")
    if (
        len(trades) != row["trades"] + row["open_trades"]
        or codes.count("Win") != row["wins"]
        or codes.count("Loss") != row["losses"]
        or abs(net - row["net_pnl"]) > 1e-5
    ):
        raise ValueError(f"Ledger does not match the independent comparison in {path}")


def build(case):
    src = case / "results"
    folder = src / "review"
    manifest = folder / "review.manifest.json"
    files = [
        case / "request.json",
        src / "result.json",
        src / "result-base.json",
        src / "comparison.json",
    ]
    inputs = {
        f.name: digest(f) for f in [*files, Path(__file__), Path(template.__file__)]
    }
    inputs["sweep/reviews.py"] = digest(Path(annual.__file__))
    if (
        manifest.is_file()
        and (folder / "source-hashes.json").is_file()
        and read(folder / "source-hashes.json") == inputs
        and digest(folder / "review.html") == read(manifest)["artifact_sha256"]
    ):
        return f"{case.name} cached"
    if folder.is_dir() and any(folder.iterdir()):
        raise ValueError(f"Preserving existing or partial review in {folder}")
    cfg, paired = read(files[0]), read(files[3])
    folder.mkdir(exist_ok=True)
    base = load_result(files[2], paired[1], cfg)
    ledger(folder, base, paired[1], "trade-ledger-base.csv")
    del base
    gc.collect()
    result = load_result(files[1], paired[0], cfg)
    ledger(folder, result, paired[0], "trade-ledger.csv")
    meta = result["meta"]
    meta["limitations"].append(
        "期末净额为期末权益减初始本金。参数按最后一年表现筛选，五年统计包含该筛选期。"
    )
    name = meta["strategy_name"]
    meta["strategy_name"] = f"第 {case.name} 组 · 顺势突破加码 · {annual.filters(cfg)}"
    render_chart(folder, result, paired, cfg)
    meta["strategy_name"] = name
    # The original results already contain all candles and indicators. The equity widget
    # reads only these two fields, so its packaging process need not reload those large arrays.
    equity = folder / "equity-input.json"
    template.write_json(equity, {"meta": meta, "equity": result["equity"]})
    expected = renderer.equity_chart_data(result)
    template.write_json(folder / "summary.json", result["summary"])
    del result["candles"]
    for ind in result["indicators"]:
        del ind["values"]
    gc.collect()
    annual.report(folder, result, paired, cfg)
    title = f"第 {case.name} 组 · {meta['symbol']} · {annual.filters(cfg)}"
    dates = [
        renderer.local_text(meta[key], meta["timezone"])
        for key in ("start_time", "end_time")
    ]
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
            str(equity),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    proof = read(manifest)
    coverage = proof["interactive_equity"]
    if (
        proof["artifact_sha256"] != digest(folder / "review.html")
        or coverage["daily_points"] != len(expected["days"])
        or coverage["monthly_points"] != len(expected["months"])
        or not coverage["daily_points"]
    ):
        raise ValueError(f"{case} invalid report")
    template.write_json(folder / "source-hashes.json", inputs)
    return f"{case.name} OK {len(result['trades'])} transactions, {coverage['daily_points']} UTC days"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=ROOT / "results/cases")
    parser.add_argument("ids", nargs="*", default=["01", "02", "03", "04", "05"])
    args = parser.parse_args()
    for name in args.ids:
        print(build(args.cases.resolve() / name), flush=True)
        gc.collect()


if __name__ == "__main__":
    main()
