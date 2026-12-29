"""Audit the frozen ETH 15m CCI/DIF run independently of the order simulator."""

import csv
import hashlib
from itertools import groupby
import json
import math
import unittest

from verify import BASE, engine, reference


RESULTS = BASE / "first_only_cci250_dif" / "results"


def market(price, direction):
    """Round a buy up or a sell down after the 2 bp market impact."""
    cents = price * (1 + direction * 0.0002) * 100
    return direction * math.ceil(round(direction * cents, 8)) / 100


def expected_entries(bars, first, mid, width, dif, cci):
    """Find the first eligible signal in each trend, taking account of an open order."""
    trend = 0
    occupied_until = first
    for i in range(first, len(bars) - 1):
        k = bars[i]
        d = int(mid[i] > mid[i - 1]) - int(mid[i] < mid[i - 1])
        if not d:
            continue
        if d != trend:
            trend, start, used = d, k.time, False
        if used or i < occupied_until:
            continue
        if not (
            d * (k.close - k.open) > 0
            and d * (k.close - mid[i]) > 1.414 * width[i]
            and max(0, d * dif[i - 1]) < d * dif[i]
            and max(0, d * cci[i - 1]) < d * cci[i] <= 200
        ):
            continue
        used = True
        stop = d * math.floor(d * mid[i] * 100) / 100
        for j in range(i + 1, len(bars)):
            bar = bars[j]
            if (d == 1 and bar.low <= stop) or (d == -1 and bar.high >= stop):
                kind = "止损"
                price = min(bar.open, stop) if d == 1 else max(bar.open, stop)
                break
            if d * cci[j] > 250:
                kind, price = "CCI", bar.close
                break
            if abs(dif[j - 2]) < abs(dif[j - 1]) > abs(dif[j]):
                kind, price = "DIF", bar.close
                break
        else:
            raise AssertionError("Unexpected open trade in the frozen run")
        occupied_until = j
        yield i, start, d, stop, j, kind, market(price, -d)


class SignalBoundaries(unittest.TestCase):
    def test_thresholds_and_priority(self):
        for d in (-1, 1):

            def signal(cci, values):
                ind = [engine.Indicators(100, 101, 99, d * v, d * cci) for v in values]
                return engine.close_signal(ind, 2, d, 250)

            self.assertIsNone(signal(250, [1, 2, 3]))
            self.assertIsNone(signal(-251, [1, 2, 3]))
            self.assertEqual(signal(251, [1, 2, 3]), "CCI")
            self.assertEqual(signal(251, [1, 2, 1]), "CCI")
            self.assertEqual(signal(250, [1, 2, 1]), "DIF")
            self.assertIsNone(signal(120, [1, 2, 2]))
            self.assertIsNone(signal(120, [2, 2, 1]))
            self.assertIsNone(signal(120, [3, 2, 1]))
            self.assertIsNone(signal(120, [1, 2, -3]))


class FirstOnlyAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg, cls.bars, cls.marks, _, cls.funding = engine.inputs(BASE)
        cls.first = (engine.epoch(cfg["start"]) - cls.bars[0].time) // 900
        cls.series = reference(cls.bars)
        cls.expected = list(expected_entries(cls.bars, cls.first, *cls.series))
        cls.result = json.loads((RESULTS / "result.json").read_text())

    def test_trades(self):
        _, _, dif, cci = self.series
        trades = self.result["trades"]
        self.assertEqual(len(trades), len(self.expected))
        balance = 10000
        for n, (t, spec) in enumerate(zip(trades, self.expected), 1):
            i, trend_start, d, stop, j, kind, price = spec
            key, end = self.bars[i], self.bars[j]
            with self.subTest(trade=n):
                self.assertEqual((t["id"], t["side"], t["stage"], t["status"]), (n, d, 0, "closed"))
                self.assertEqual(t["trend_time"], trend_start)
                self.assertEqual((t["key_time"], t["entry_time"]), (key.time, key.time + 900))
                self.assertEqual((t["reference"], t["stop"], t["target"]), (key.close, stop, None))
                self.assertAlmostEqual(t["key_dif"], dif[i], places=6)
                self.assertAlmostEqual(t["key_cci"], cci[i], places=6)
                entry = market(key.close, d)
                qty = math.floor(4_000_000 / entry) / 1000
                self.assertEqual((t["entry_price"], t["quantity"]), (entry, qty))
                self.assertLessEqual(qty * entry * 0.1005, balance)
                self.assertEqual((t["exit_bar_start"], t["exit_bar_end"]), (end.time, end.time + 900))
                self.assertEqual((t["exit_kind"], t["exit_price"]), (kind, price))
                self.assertIn(kind, t["exit_reason"])
                if kind == "止损":
                    self.assertEqual(t["exit_time"], end.time if d * (end.open - stop) <= 0 else None)
                    self.assertIsNone(t.get("exit_cci"))
                    self.assertFalse(t.get("exit_abs_dif"))
                    through = end.time
                else:
                    through = end.time + 900
                    self.assertEqual(t["exit_time"], through)
                    self.assertAlmostEqual(t["exit_cci"], cci[j], places=6)
                    self.assertEqual(len(t["exit_abs_dif"]), 3)
                    for v, raw in zip(t["exit_abs_dif"], dif[j - 2 : j + 1]):
                        self.assertAlmostEqual(v, abs(raw), places=6)
                times = sorted(tm for tm in self.funding if t["entry_time"] < tm <= through)
                self.assertEqual([x["time"] for x in t["funding_events"]], times)
                funding = d * qty * sum(math.prod(self.funding[tm]) for tm in times)
                fees = (entry + price) * qty * 0.0005
                gross = d * qty * (price - entry)
                net = gross - fees - funding
                balance += net
                for name, value in [
                    ("other_costs", funding),
                    ("fees", fees),
                    ("gross_pnl", gross),
                    ("net_pnl", net),
                    ("balance_after", balance),
                ]:
                    self.assertAlmostEqual(t[name], value)

    def test_mark_equity(self):
        points = self.result["equity"]
        self.assertEqual(len(points), len(self.bars) - self.first + 1)
        it = iter(self.result["trades"])
        t = next(it, None)
        peak = balance = 10000
        drawdown = 0
        for offset, point in enumerate(points):
            tm = point["time"]
            self.assertEqual(tm, self.bars[self.first].time + 900 * offset)
            if t and t["exit_bar_end"] <= tm:
                balance, t = t["balance_after"], next(it, None)
            value = balance
            if t and t["entry_time"] <= tm:
                mark = self.marks[self.first + offset - 1].close
                held = sum(r * p for s, (r, p) in self.funding.items() if t["entry_time"] < s < tm)
                value += t["quantity"] * (
                    t["side"] * (mark - t["entry_price"] - held) - t["entry_price"] * 0.0005
                )
            self.assertAlmostEqual(point["equity"], value)
            peak = max(peak, value)
            drawdown = max(drawdown, 100 * (1 - value / peak))
        s = self.result["meta"]["simulation"]
        self.assertAlmostEqual(s["final_equity"], balance)
        self.assertAlmostEqual(s["max_drawdown_pct"], drawdown)

    def test_summary_and_baseline(self):
        baseline = json.loads((BASE / "results/result-base.json").read_text())
        for data in (baseline, self.result):
            s = data["meta"]["simulation"]
            pnl = [t["net_pnl"] for t in data["trades"]]
            wins = sum(p > 0 for p in pnl)
            self.assertEqual((s["trades"], s["wins"], s["losses"]), (len(pnl), wins, len(pnl) - wins))
            self.assertAlmostEqual(s["net_pnl"], sum(pnl))
            self.assertAlmostEqual(s["win_rate_pct"], 100 * wins / len(pnl))
            runs = [(sign, len(list(g))) for sign, g in groupby(pnl, key=lambda x: x > 0)]
            self.assertEqual(s["win_streak"], max(n for won, n in runs if won))
            self.assertEqual(s["loss_streak"], max(n for won, n in runs if not won))

    def test_review_and_ledger(self):
        folder = RESULTS / "review"
        manifest = json.loads((folder / "review.manifest.json").read_text())
        for key in ("artifact", "chart_fragment", "chart_document", "archify_report"):
            path = folder / manifest[key].rsplit("/", 1)[-1]
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), manifest[key + "_sha256"])
        fragment = (folder / "chart-fragment.html").read_text()
        chart = json.JSONDecoder().raw_decode(fragment.split("q=id=>root.querySelector('#'+id),data=", 1)[1])[
            0
        ]
        series = {s["id"]: s for s in chart["indicators"]}
        self.assertEqual(series["cci"]["levels"], [-250, -200, 0, 200, 250])
        for key in ("macd_dif", "macd_dea", "macd_hist", "dif", "cci"):
            self.assertEqual(len(series[key]["values"]), len(self.bars) - self.first)
        with (folder / "trade-ledger.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        trades = self.result["trades"]
        self.assertEqual((len(rows), len(chart["trades"])), (len(trades), len(trades)))
        for t, row, shown in zip(trades, rows, chart["trades"]):
            self.assertEqual(row["出场原因"], t["exit_reason"])
            self.assertEqual(int(row["交易"]), t["id"])
            for k in ("key_time", "exit_bar_start", "exit_time", "exit_kind", "target", "stop"):
                self.assertEqual(t[k], shown[k])
            for col, key in (
                ("平仓参考价", "exit_reference"),
                ("平仓价", "exit_price"),
                ("净盈亏 USDT", "net_pnl"),
                ("交易后金额", "balance_after"),
            ):
                self.assertAlmostEqual(float(row[col]), t[key], places=7)
            dif_cols = ("DIF 绝对值 t-2", "DIF 绝对值 t-1", "DIF 绝对值 t")
            if t["exit_kind"] == "止损":
                self.assertTrue(all(not row[k] for k in ("离场 CCI", *dif_cols)))
            else:
                index = (t["exit_bar_start"] - chart["firstTime"]) // 900
                self.assertAlmostEqual(float(row["离场 CCI"]), series["cci"]["values"][index], places=7)
                for j, col in enumerate(dif_cols):
                    self.assertAlmostEqual(
                        float(row[col]), abs(series["dif"]["values"][index - 2 + j]), places=7
                    )


if __name__ == "__main__":
    unittest.main()
