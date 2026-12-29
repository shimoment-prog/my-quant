"""Audit ETH 15m first-entry fixed targets and optional early CCI exits using independent fills."""

import csv
from datetime import datetime, timezone
import hashlib
from itertools import groupby
import json
import math
import unittest

from verify import BASE, engine, reference
from verify_first_only import market

RESULTS = BASE / "first_only_cci250_rr" / "results"
RATIOS = (1, 1.5, 2)


def minute_data(bars, times):
    # Verify cached files exist before letting the shared archive loader read them.
    for tm in times:
        date = datetime.fromtimestamp(tm, timezone.utc).date().isoformat()
        source = BASE / "data/raw/1m" / f"ETHUSDT-1m-{date}.zip"
        if not source.is_file():
            source = BASE / "data/raw/optimization-minutes" / f"ETHUSDT-1m-{date[:7]}.zip"
        if not source.is_file() or not source.with_suffix(".zip.CHECKSUM").is_file():
            raise FileNotFoundError(source)
    return engine.resolve_minutes(BASE, bars, set(times))[0]


def touch(bar, d, stop, target):
    if d * (bar.open - stop) <= 0:
        return "止损", bar.open, bar.time
    if d * (bar.open - target) >= 0:
        return "止盈", target, bar.time
    sl = bar.low <= stop if d > 0 else bar.high >= stop
    tp = bar.high >= target if d > 0 else bar.low <= target
    if sl and tp:
        return "双触发", stop, None
    if sl:
        return "止损", stop, None
    if tp:
        return "止盈", target, None
    return None


def replay(bars, first, series, rates, ratio, minutes):
    mid, width, dif, cci = series
    trend = 0
    occupied_until = first
    balance = 10000
    trades = []
    dual, unresolved = [], []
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
        stop_cents = d * math.floor(d * mid[i] * 100)
        ref_cents = round(k.close * 100)
        stop = stop_cents / 100
        target = (ref_cents + d * math.ceil(abs(ref_cents - stop_cents) * ratio)) / 100
        entry = market(k.close, d)
        if d * (target - entry) <= 0:
            continue
        qty = math.floor(4_000_000 / entry) / 1000
        if qty * entry * 0.1005 > balance:
            continue
        used = True
        for j in range(i + 1, len(bars)):
            bar = bars[j]
            exit_start, exit_end = bar.time, bar.time + 900
            hit = touch(bar, d, stop, target)
            if hit and hit[0] == "双触发":
                dual.append(bar.time)
                for sub in minutes.get(bar.time, []):
                    hit = touch(sub, d, stop, target)
                    if hit:
                        exit_start, exit_end = sub.time, sub.time + 60
                        break
                if hit[0] == "双触发":
                    unresolved.append(bar.time)
                    hit = "止损", stop, None
            if hit:
                kind, ref, exact = hit
                break
            if d * cci[j] > 250:
                kind, ref, exact = "CCI", bar.close, exit_end
                break
        else:
            raise AssertionError(f"Open trade in {ratio}R, {i=}")
        occupied_until = j
        price = ref if kind == "止盈" else market(ref, -d)
        through = exact if exact is not None else exit_start
        times = [tm for tm in sorted(rates) if k.time + 900 < tm <= through]
        funding = d * qty * sum(math.prod(rates[tm]) for tm in times)
        fees = (entry + price) * qty * 0.0005
        gross = d * qty * (price - entry)
        net = gross - fees - funding
        balance += net
        trades.append(
            dict(
                id=len(trades) + 1,
                side=d,
                stage=0,
                status="closed",
                trend_time=start,
                key_time=k.time,
                entry_time=k.time + 900,
                reference=k.close,
                stop=stop,
                target=target,
                key_cci=cci[i],
                key_dif=dif[i],
                entry_price=entry,
                quantity=qty,
                exit_kind=kind,
                exit_price=price,
                exit_time=exact,
                exit_bar_start=exit_start,
                exit_bar_end=exit_end,
                exit_cci=cci[j] if kind == "CCI" else None,
                fees=fees,
                other_costs=funding,
                gross_pnl=gross,
                net_pnl=net,
                balance_after=balance,
                funding_times=times,
            )
        )
    return trades, dual, unresolved


def equity_points(start, marks, trades, rates):
    balance = 10000
    it = iter(trades)
    trade = next(it, None)
    yield start, balance
    for mark in marks:
        tm = mark.time + 900
        if trade and trade["exit_bar_end"] <= tm:
            balance = trade["balance_after"]
            trade = next(it, None)
        value = balance
        if trade and trade["entry_time"] <= tm:
            funding = sum(r * p for s, (r, p) in rates.items() if trade["entry_time"] < s < tm)
            entry = trade["entry_price"]
            value += trade["quantity"] * (trade["side"] * (mark.close - entry - funding) - entry * 0.0005)
        yield tm, value


class CCIRewardRiskAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg, cls.bars, cls.marks, _, cls.funding = engine.inputs(BASE)
        cls.first = (engine.epoch(cfg["start"]) - cls.bars[0].time) // 900
        series = reference(cls.bars)
        args = cls.bars, cls.first, series, cls.funding
        needed = {time for ratio in RATIOS for time in replay(*args, ratio, {})[1]}
        minutes = minute_data(cls.bars, needed)
        cls.expected = {r: replay(*args, r, minutes) for r in RATIOS}
        cls.runs = {r: json.loads((RESULTS / f"{r}r/result.json").read_text()) for r in RATIOS}

    def test_trades(self):
        for r, (expected, dual, unresolved) in self.expected.items():
            result = self.runs[r]
            trades = result["trades"]
            s = result["meta"]["simulation"]
            self.assertEqual(len(trades), len(expected))
            self.assertEqual(s["dual_touch_bars"], dual)
            self.assertEqual(s["unresolved"], unresolved)
            self.assertFalse(unresolved)
            for t, row in zip(trades, expected):
                with self.subTest(reward_risk=r, trade=row["id"]):
                    self.assertEqual([e["time"] for e in t["funding_events"]], row["funding_times"])
                    self.assertFalse(t.get("exit_abs_dif"))
                    for field, v in row.items():
                        if field == "funding_times":
                            continue
                        if isinstance(v, float):
                            self.assertAlmostEqual(t[field], v, places=6, msg=field)
                        else:
                            self.assertEqual(t.get(field), v, field)

    def test_equity_and_summary(self):
        for r, (expected, _, _) in self.expected.items():
            with self.subTest(reward_risk=r):
                result = self.runs[r]
                prices = self.marks[self.first :]
                self.assertEqual(len(result["equity"]), len(prices) + 1)
                peak, dd = 10000, 0
                for point, (tm, value) in zip(
                    result["equity"], equity_points(prices[0].time, prices, expected, self.funding)
                ):
                    self.assertEqual(point["time"], tm)
                    self.assertAlmostEqual(point["equity"], value)
                    peak = max(peak, value)
                    dd = max(dd, 100 * (1 - value / peak))
                s = result["meta"]["simulation"]
                self.assertAlmostEqual(s["max_drawdown_pct"], dd)
                self.assertAlmostEqual(s["final_equity"], expected[-1]["balance_after"])
                pnl = [t["net_pnl"] for t in expected]
                wins = sum(p > 0 for p in pnl)
                self.assertEqual((s["trades"], s["wins"], s["losses"]), (len(pnl), wins, len(pnl) - wins))
                self.assertAlmostEqual(s["net_pnl"], sum(pnl))
                self.assertAlmostEqual(s["win_rate_pct"], 100 * wins / len(pnl))
                runs = [(won, len(list(g))) for won, g in groupby(pnl, key=lambda x: x > 0)]
                self.assertEqual(s["win_streak"], max(n for won, n in runs if won))
                self.assertEqual(s["loss_streak"], max(n for won, n in runs if not won))

    def test_no_dif_exit_and_strict_cci_threshold(self):
        for d in (-1, 1):
            for cci in (-251, 250, 250.0001):
                ind = [engine.Indicators(100, 101, 99, d * v, d * cci) for v in (1, 2, 1)]
                outcome = engine.close_signal(ind, 2, d, 250, use_dif=False)
                self.assertEqual(outcome, "CCI" if cci > 250 else None)

    def test_reviews(self):
        for ratio, data in self.runs.items():
            folder = RESULTS / f"{ratio}r/review"
            manifest = json.loads((folder / "review.manifest.json").read_text())
            page = (folder / "review.html").read_text()
            self.assertEqual(hashlib.sha256(page.encode()).hexdigest(), manifest["artifact_sha256"])
            for r in RATIOS:
                path = f"../../{r}r/review/review.html"
                self.assertIn(f'href="{path}"', page)
                self.assertTrue((folder / path).resolve().is_file())
            with (folder / "trade-ledger.csv").open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), len(data["trades"]))
            for row, t in zip(rows, data["trades"]):
                self.assertEqual(int(row["交易"]), t["id"])
                self.assertEqual(row["出场原因"], t["exit_reason"])
                self.assertEqual(float(row["目标 R"]), ratio)
                self.assertEqual(float(row["止盈点"]), t["target"])
                self.assertEqual(float(row["止损点"]), t["stop"])
                self.assertAlmostEqual(float(row["净盈亏 USDT"]), t["net_pnl"])
                self.assertAlmostEqual(float(row["交易后金额"]), t["balance_after"])
                if t["exit_kind"] == "CCI":
                    self.assertAlmostEqual(float(row["离场 CCI"]), t["exit_cci"])
                else:
                    self.assertEqual(row["离场 CCI"], "")


if __name__ == "__main__":
    unittest.main()
