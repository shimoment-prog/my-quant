"""Watchdog behavior using an in-memory heartbeat and notification sink."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from paper_trading.backend.live_watchdog import Watchdog
from paper_trading.backend.wecom import WeComError


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.health = {"heartbeat_ms": 1000, "configured": True, "environment": "demo"}
        self.reachable = True
        self.messages = []
        self.watchdog = Watchdog("http://localhost/api/live/heartbeat", self.messages.append, 10, fetch=self.fetch)

    def fetch(self, _url):
        if not self.reachable:
            raise OSError("offline")
        return dict(self.health)

    def test_sends_each_outage_and_recovery_only_once(self):
        self.watchdog.poll(1000)
        self.watchdog.poll(11000)
        self.watchdog.poll(12000)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.messages[0].splitlines(), [
            "🔴 实盘交易告警 · 实盘执行器心跳超时",
            "",
            "环境：币安合约测试环境",
            "最后心跳（北京时间）：1970-01-01 08:00:01",
            "处理建议：到币安核对持仓和止盈止损委托。",
            "告警时间（北京时间）：1970-01-01 08:00:11",
        ])
        self.health["heartbeat_ms"] = 13000
        self.watchdog.poll(13000)
        self.watchdog.poll(14000)
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.messages[1].splitlines(), [
            "✅ 实盘执行器心跳恢复",
            "",
            "环境：币安合约测试环境",
            "最近心跳（北京时间）：1970-01-01 08:00:13",
            "说明：订单、仓位与开仓状态以平台对账结果为准。",
            "恢复时间（北京时间）：1970-01-01 08:00:13",
        ])

    def test_host_outage_waits_for_timeout_and_retries_failed_delivery(self):
        attempts = []

        def notify(message):
            attempts.append(message)
            if len(attempts) == 1:
                raise WeComError("offline")

        watchdog = Watchdog("http://localhost/api/live/heartbeat", notify, 10, fetch=self.fetch)
        watchdog.poll(1000)
        self.reachable = False
        watchdog.poll(10000)
        self.assertFalse(attempts)
        with self.assertRaises(WeComError):
            watchdog.poll(11000)
        watchdog.poll(12000)
        watchdog.poll(13000)
        self.assertEqual(len(attempts), 2)
        self.assertIn("无法读取", attempts[1])


if __name__ == "__main__":
    unittest.main()
