"""Recompute the two-pole filter directly and audit the frozen 15-minute run."""

import csv
import hashlib
import json
import math
from pathlib import Path
import unittest

import strategy_adapter as engine

BASE = Path(__file__).resolve().parent / "15m"


def reference(bars):
    # Direct 2-pole recursion instead of two cascaded smoothers.
    beta = (1 - math.cos(math.tau / 144)) / (1.414 - 1)
    a = math.sqrt(beta * beta + 2 * beta) - beta

    def smooth(values):
        out = [0.0, 0.0]
        for v in values:
            out.append(a * a * v + 2 * (1 - a) * out[-1] - (1 - a) ** 2 * out[-2])
        return out[2:]

    def ema(n):
        result = [bars[0].close]
        for b in bars[1:]:
            result.append((2 * b.close + (n - 1) * result[-1]) / (n + 1))
        return result

    typ = [(b.high + b.low + b.close) / 3 for b in bars]
    mid = smooth(typ)
    width = smooth(
        [
            max(b.high, bars[i - 1].close if i else b.close) - min(b.low, bars[i - 1].close if i else b.close)
            for i, b in enumerate(bars)
        ]
    )
    dif = [u - v for u, v in zip(ema(12), ema(26))]
    cci = [None] * 19
    for k in range(19, len(typ)):
        w = typ[k - 19 : k + 1]
        mean = math.fsum(w) / 20
        mad = math.fsum(abs(v - mean) for v in w) / 20
        cci.append((w[-1] - mean) / (0.015 * mad) if mad else None)
    return mid, width, dif, cci


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg, cls.bars, cls.marks, cls.ind, cls.funding = engine.inputs(BASE)
        cls.ref = reference(cls.bars)

    def test_data(self):
        coverage = json.loads((BASE / "data/coverage.json").read_text())
        for name, item in coverage["series"].items():
            self.assertEqual(item["sha256"], hashlib.sha256((BASE / "data" / name).read_bytes()).hexdigest())
            self.assertEqual(item["missing"] + item["duplicates"], 0)
            self.assertEqual(item["trade_range_rows"], 1095 if name == "funding.csv" else 35040)
        for i in range(1344, len(self.bars)):
            mid, width, dif, cci = [series[i] for series in self.ref]
            x = self.ind[i]
            for a, b in (
                (mid, x.mid),
                (mid + 1.414 * width, x.upper),
                (mid - 1.414 * width, x.lower),
                (dif, x.dif),
                (cci, x.cci),
            ):
                self.assertAlmostEqual(a, b, places=6)

    def test_macd_review(self):
        review = BASE / "results/review"
        manifest = json.loads((review / "review.manifest.json").read_text())
        for name in ("artifact", "chart_fragment", "chart_document", "archify_report"):
            contents = (review / Path(manifest[name]).name).read_bytes()
            self.assertEqual(hashlib.sha256(contents).hexdigest(), manifest[name + "_sha256"])
        fragment = (review / "chart-fragment.html").read_text()
        chart = json.JSONDecoder().raw_decode(fragment.split("q=id=>root.querySelector('#'+id),data=", 1)[1])[0]
        dif = self.ref[2]
        signal = [dif[0]]
        for v in dif[1:]:
            signal.append((v + 4 * signal[-1]) / 5)
        hist = [a-b for a,b in zip(dif, signal)]
        series = {v["id"]: v["values"] for v in chart["indicators"]}
        index = {bar.time:i for i, bar in enumerate(self.bars)}
        offset = index[chart["firstTime"]]
        for key, ref in (("macd_dif", dif), ("macd_dea", signal), ("macd_hist", hist), ("dif", dif)):
            self.assertEqual(len(series[key]), len(self.bars)-offset)
            for x, y in zip(series[key], ref[offset:]):
                self.assertAlmostEqual(x, y, places=7)
        for suffix in ("", "-base"):
            result = json.loads((BASE / f"results/result{suffix}.json").read_text())
            with (review / f"trade-ledger{suffix}.csv").open(encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), len(result["trades"]))
            for t, row in zip(result["trades"], rows):
                i = index[t["key_time"]]
                for header, ref in (("DIF",dif),("DEA",signal),("MACD柱",hist)):
                    self.assertAlmostEqual(float(row[header]), ref[i], places=7)
                    self.assertAlmostEqual(float(row["前一根"+header]), ref[i-1], places=7)
                cross = "金叉" if hist[i-1] <= 0 < hist[i] else "死叉" if hist[i-1] >= 0 > hist[i] else "—"
                self.assertEqual(row["交叉"], cross)
                if not suffix:
                    displayed = chart["trades"][int(t["id"])-1]
                    self.assertEqual(displayed["macd_cross"], cross)
                    self.assertAlmostEqual(displayed["key_dea"], signal[i], places=7)
                    self.assertAlmostEqual(displayed["key_hist"], hist[i], places=7)

    def test_signal_boundaries(self):
        x = engine.Indicators(100, 101, 99, 2, 200)
        prev = engine.Indicators(99, 100, 98, 1, 120)
        # Lower wick touching the band is allowed, a close on it is not.
        self.assertTrue(engine.eligible(engine.Bar(0, 101, 103, 101, 102), x, prev, 1, 200))
        self.assertFalse(engine.eligible(engine.Bar(0, 100, 102, 99, 101), x, prev, 1, 200))
        self.assertFalse(engine.eligible(engine.Bar(0, 103, 104, 101, 102), x, prev, 1, 200))
        self.assertFalse(engine.eligible(engine.Bar(0, 101, 103, 101, 102), x, x, 1, 200))
        self.assertTrue(
            engine.eligible(
                engine.Bar(0, 99, 100, 96, 97),
                engine.Indicators(100, 101, 99, -2, -150),
                engine.Indicators(101, 102, 100, -1, -120),
                -1,
                200,
            )
        )
        self.assertFalse(
            engine.eligible(
                engine.Bar(0, 99, 100, 96, 97),
                engine.Indicators(100, 101, 99, -2, -210),
                engine.Indicators(101, 102, 100, -1, -120),
                -1,
                200,
            )
        )

    def test_reentry(self):
        bars = [engine.Bar(i * 900, 102, 104, 101, 103) for i in range(6)]
        ind = [
            engine.Indicators(99 + i * 0.1, 101, 98, 1 + i, c)
            for i, c in enumerate([0, 140, 210, 160, 175, 186])
        ]
        trend = engine.Trend()

        def check(i, closed=None):
            return trend.can_enter(i, bars, ind, self.cfg, None, closed)

        self.assertTrue(check(1))
        trend.entries = 1
        self.assertFalse(check(2, {"exit_reason": "止损"}))
        self.assertFalse(check(3))
        self.assertTrue(check(4))
        trend.entries = 2
        self.assertFalse(check(5, {"exit_reason": "止损"}))
        self.assertTrue(trend.finished)

    def test_both_ledgers(self):
        for primary in (True, False):
            filename = "result.json" if primary else "result-base.json"
            record = json.loads((BASE / "results" / filename).read_text())
            trades = record["trades"]
            s = record["meta"]["simulation"]
            minute, _ = engine.resolve_minutes(BASE, self.bars, set(s["dual_touch_bars"]))
            balance = 10000
            prev = None
            mid, width, dif, cci = self.ref
            for t in trades:
                d = t["side"]
                i = (t["key_time"] - self.bars[0].time) // 900
                k = self.bars[i]
                self.assertEqual(k.time + 900, t["entry_time"])
                self.assertEqual(k.close, t["reference"])
                self.assertTrue(d * (k.close - k.open) > 0 and d * (mid[i] - mid[i - 1]) > 0)
                self.assertTrue(d * (k.close - mid[i]) > width[i] * 1.414)
                self.assertTrue(d * dif[i] > 0 and d * (dif[i] - dif[i - 1]) > 0)
                self.assertTrue(0 < d * cci[i] <= 200 and d * (cci[i] - cci[i - 1]) > 0)
                self.assertAlmostEqual(t["key_cci"], cci[i], places=6)
                self.assertAlmostEqual(t["key_dif"], dif[i], places=6)
                sl = mid[i] + (1.414 * width[i] * d if t["stage"] else 0)
                self.assertTrue(-1e-8 <= d * (sl - t["stop"]) <= 0.01000001)
                self.assertAlmostEqual(t["target"] + t["stop"], 2 * k.close)
                self.assertLessEqual(t["stage"], 3 if primary else 0)
                if prev:
                    self.assertLessEqual(prev["exit_bar_end"], t["entry_time"])
                    if prev["trend_time"] == t["trend_time"]:
                        self.assertEqual(t["stage"], prev["stage"] + 1)
                if t["stage"]:
                    self.assertEqual(t["trend_time"], prev["trend_time"])
                    self.assertTrue(prev["stage"] == 0 or prev["exit_reason"].startswith("止盈"))
                    self.assertLess(t["extreme_time"], k.time)
                    self.assertGreaterEqual(t["extreme_time"], prev["exit_bar_start"] // 900 * 900)
                    self.assertTrue(d * cci[(t["extreme_time"] - self.bars[0].time) // 900] > 200)
                self.assertTrue(0 <= 4000 - t["entry_notional"] < t["entry_price"] * 0.001 + 1e-7)
                self.assertTrue(0 <= d * (t["entry_price"] - k.close * (1 + d * 0.0002)) <= 0.0100001)
                hit = None
                for parent in self.bars[i + 1 :]:
                    for bar in minute.get(parent.time, [parent]):
                        down, up = (bar.low, bar.high) if d > 0 else (bar.high, bar.low)
                        stop = d * (down - t["stop"]) <= 0
                        tp = d * (up - t["target"]) >= 0
                        if stop or tp:
                            self.assertFalse(stop and tp)
                            hit = bar.time, stop
                            break
                    if hit:
                        break
                self.assertEqual(t["status"] == "open", hit is None)
                end = hit[0] if hit else record["meta"]["end_time"] - 1
                funded = sum(
                    d * t["quantity"] * v * p
                    for tm, (v, p) in self.funding.items()
                    if t["entry_time"] < tm <= end
                )
                self.assertAlmostEqual(funded, t["other_costs"])
                if hit:
                    exit_time, stop = hit
                    self.assertEqual(t["exit_bar_start"], exit_time)
                    self.assertEqual(t["exit_reason"].startswith("止损"), stop)
                    if stop:
                        self.assertTrue(
                            -1e-7 <= d * (t["stop"] * (1 - d * 0.0002) - t["exit_price"]) <= 0.0100001
                        )
                    else:
                        self.assertEqual(t["target"], t["exit_price"])
                    fees = (t["entry_price"] + t["exit_price"]) * 0.0005 * t["quantity"]
                    pnl = d * t["quantity"] * (t["exit_price"] - t["entry_price"]) - fees - funded
                    balance += pnl
                    self.assertAlmostEqual(pnl, t["net_pnl"])
                    self.assertAlmostEqual(balance, t["balance_after"])
                else:
                    balance += (
                        d * t["quantity"] * (self.marks[-1].close - t["entry_price"]) - t["fees"] - funded
                    )
                prev = t
            self.assertAlmostEqual(s["final_equity"], balance)
            peak = 10000
            dd = 0
            for point in record["equity"]:
                peak = max(peak, point["equity"])
                dd = max(dd, 1 - point["equity"] / peak)
            self.assertAlmostEqual(dd * 100, s["max_drawdown_pct"])
            file = "trade-ledger.csv" if primary else "trade-ledger-base.csv"
            with (BASE / "results/review" / file).open(encoding="utf-8-sig") as fh:
                ledger = list(csv.reader(fh))
            self.assertEqual(len(ledger), len(trades) + 1)
            for t, r in zip(trades, ledger[1:]):
                self.assertEqual(r[2], t["phase"])
                if t["status"] == "closed":
                    self.assertAlmostEqual(float(r[10]), t["net_pnl"], places=6)


if __name__ == "__main__":
    unittest.main()
