"""Rate limits, recovery and protection admission, without network access."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from app.paper_trading.backend import request_limits as limits
from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError, ExchangeRequestCancelled
from app.paper_trading.backend.live_schedule import RefreshSchedule
from app.paper_trading.tests.test_binance_execution import OfflineExchange, response
from app.paper_trading.tests import test_live as fixture


class LimitTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.demo = self.make()
        self.real = self.make(180)
        for key, value in (("DEMO", self.demo), ("PRODUCTION", self.real)):
            patched = patch.object(limits, key, value)
            patched.start()
            self.addCleanup(patched.stop)

    def make(self, reserve=0):
        return limits.RequestWeightBudget(clock=lambda: self.now, wall=lambda: self.now, reserve=reserve)

    def test_demo_418_does_not_block_production_or_keep_waiting(self):
        blocked = HTTPError("", 418, "", {"retry-after": "120", "x-mbx-used-weight-1m": "5831"}, io.BytesIO(b"{}"))
        source = OfflineExchange(ConnectionResetError(), blocked)
        demo = BinanceExecution("key", "secret", opener=source)
        demo.enable_demo_failover()
        with self.assertRaises(ExchangeError) as error:
            demo.open_orders("XRPUSDT")
        self.assertEqual(error.exception.diagnostics["used_weight_1m"], 5831)
        self.assertEqual(error.exception.diagnostics["cooldown_until_ms"], (self.now + 120) * 1000)
        other = BinanceExecution("other", "secret", opener=source)
        with self.assertRaises(ExchangeError):
            other.account()
        with self.assertRaises(ExchangeRequestCancelled):
            demo.ioc("XRPUSDT", "BUY", 1, 3, "id")
        self.assertEqual(len(source.requests), 2)
        production = BinanceExecution("key", "secret", "production", opener=OfflineExchange(response([])))
        self.assertEqual(production.open_orders("XRPUSDT"), [])
        self.assertIsNone(self.real.snapshot()["cooldown_until_ms"])
        self.now += 120
        self.assertIsNone(self.demo.snapshot()["cooldown_until_ms"])

    def test_reserve_available_only_for_protection_and_never_during_ban(self):
        self.real.acquire(1620)
        client = BinanceExecution("key", "secret", "production", opener=OfflineExchange(response([])))
        with self.assertRaises(ExchangeError):
            client.open_algos("XRPUSDT")
        self.assertEqual(client.protection_read(client.open_algos, "XRPUSDT"), [])
        self.assertEqual(self.real.snapshot()["remaining"], 179)
        self.real.observe({}, 429)
        with self.assertRaises(ExchangeError):
            client.protection_read(client.open_algos, "XRPUSDT")
        self.assertEqual(len(client._opener.requests), 1)

    def test_headers_do_not_invent_quota_and_expire_at_minute_change(self):
        self.real.observe({"X-MBX-USED-WEIGHT-1M": "1620"})
        self.assertIsNone(self.real.snapshot()["exchange_remaining"])
        self.real.exchange_info({"rateLimits": [{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE",
                                                 "intervalNum": 1, "limit": 2400}]})
        self.assertEqual(self.real.snapshot()["factor"], 2)
        self.real.observe({"X-MBX-USED-WEIGHT-1M": "2300"})
        self.real.observe({"X-MBX-USED-WEIGHT-1M": "2"})
        self.assertEqual(self.real.snapshot()["exchange_remaining"], 100)
        self.assertEqual(self.real.snapshot()["factor"], 4)
        with self.assertRaises(limits.BudgetUnavailable):
            self.real.acquire(1, wait=False)
        self.now += 61
        self.assertEqual(self.real.snapshot()["factor"], 1)
        self.assertIsNone(self.real.snapshot()["exchange_remaining"])

    def test_paper_backfill_yields_to_execution_and_expires(self):
        self.real.acquire(900, paper=True)
        with self.assertRaises(limits.BudgetUnavailable):
            self.real.acquire(1, paper=True, wait=False)
        self.real.acquire(720)
        self.assertEqual(self.real.snapshot()["paper_used"], 900)
        self.assertEqual(self.real.snapshot()["regular_available"], 0)
        self.real.acquire(180, priority=True)
        self.now += 60
        self.assertEqual(self.real.snapshot()["paper_used"], 0)
        self.assertEqual(self.real.snapshot()["regular_available"], 1620)

    def test_parallel_admissions_do_not_reuse_last_reported_allowance(self):
        self.real.exchange_info({"rateLimits": [{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE",
                                                 "intervalNum": 1, "limit": 2400}]})
        self.real.observe({"X-MBX-USED-WEIGHT-1M": "2215"})
        self.real.acquire(5)
        self.real.observe({"X-MBX-USED-WEIGHT-1M": "2214"})
        with self.assertRaises(limits.BudgetUnavailable):
            self.real.acquire(1, wait=False)
        self.assertEqual(self.real.snapshot()["regular_available"], 0)
        self.real.acquire(180, priority=True)
        with self.assertRaises(limits.BudgetUnavailable):
            self.real.acquire(1, priority=True, wait=False)

    def test_cooldown_restart_and_non_shortening(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "limit.json"
            self.demo.bind(path)
            self.demo.observe({"Retry-After": str((self.now + 300) * 1000)}, 418)
            self.demo.observe({"Retry-After": "7"}, 429)
            self.now += 50
            new = self.make()
            new.bind(path)
            self.assertEqual(new.snapshot()["status"], 418)
            self.assertEqual(new.snapshot()["cooldown_until_ms"], (self.now + 250) * 1000)
            self.assertEqual(limits.retry_seconds("NaN", 429, self.now), 60)
            self.assertEqual(limits.retry_seconds(None, 418, self.now), 120)
            self.assertEqual(limits.retry_seconds("12.4", 429, self.now), 13)

    def test_exchange_ban_timestamp_extends_short_header(self):
        self.demo.observe({"Retry-After": "5"}, 418)
        self.demo.ban_notice(418, {"msg": "IP banned until 1800000300500. Please use websocket."})
        self.assertEqual(self.demo.snapshot()["cooldown_until_ms"], (self.now + 301) * 1000)
        self.assertIsNone(self.real.snapshot()["cooldown_until_ms"])

    def test_adaptive_frequency_keeps_protected_and_urgent_audits(self):
        schedule = RefreshSchedule()
        schedule.factor = 4
        schedule.streaming = True
        schedule.audited["t"] = 0
        t = {"id": "t", "control": "running"}
        self.assertFalse(schedule.audit_due(t, 239999))
        self.assertTrue(schedule.audit_due(t, 240000))
        t["trade"] = {"protection_pair_active": True}
        self.assertTrue(schedule.audit_due(t, 10000))
        t["trade"]["protection_pair_active"] = False
        self.assertTrue(schedule.audit_due(t, 1000))

    def test_skip_until_cooldown_ends_then_full_check_before_order(self):
        case = fixture.LiveExecutionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        service = case.service
        service.connected = True
        self.demo.observe({"Retry-After": "60"}, 418)
        for _ in range(3):
            case.tick()
        self.assertFalse(service.connected)
        case.market.account.assert_not_called()
        self.assertEqual(service.snapshot()["request_weight"]["status"], 418)
        self.now += 61
        case.now += 61000
        case.tick()
        self.assertTrue(service.connected)
        case.market.account.assert_called_once()
        case.market.position.assert_called_once()
        case.market.ioc.assert_not_called()
        case.tick()
        case.market.ioc.assert_called_once()

    def test_scheduled_backoff_caps_and_resets(self):
        case = fixture.LiveExecutionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        svc = case.service
        task = svc.tasks[case.task_id]
        task["signal"] = None
        case.market.account.side_effect = ExchangeError("offline")
        with patch.object(svc, "_load_signals", return_value=True):
            for n, delay in enumerate((3, 6, 12, 24, 30), 1):
                svc.tick(scheduled=True)
                self.assertEqual(svc.snapshot()["request_weight"]["retry_at_ms"], case.now + delay * 1000)
                case.now += delay * 1000 - 1
                svc.tick(scheduled=True)
                self.assertEqual(case.market.account.call_count, n)
                case.now += 1
            case.market.account.side_effect = None
            svc.tick(scheduled=True)
            self.assertTrue(svc.connected)
            self.assertIsNone(svc.snapshot()["request_weight"]["retry_at_ms"])
