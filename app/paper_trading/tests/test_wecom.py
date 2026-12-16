"""Offline checks for live connection notices."""

import unittest

from app.paper_trading.backend.wecom import live_event_message


class LiveConnectionMessageTests(unittest.TestCase):
    def test_warning_reports_last_known_risk_without_request_diagnostics(self):
        text = live_event_message("production", "connection", "交易连接异常，检查币安仓位与保护单", 90_000, {}, {
            "severity": "warning", "elapsed_seconds": 90, "detail": "币安请求失败",
            "risk_reason": "持仓的止盈止损已确认", "diagnostics": {"endpoint": "/fapi/v3/account"},
        })
        self.assertEqual(text.splitlines(), [
            "🟠 实盘交易告警 · 交易连接异常",
            "",
            "环境：币安正式子账户",
            "",
            "异常持续时间：90 秒",
            "最近核对情况：持仓的止盈止损已确认",
            "原因：币安请求失败",
            "处理建议：程序正在重试，请关注恢复通知。",
            "告警时间：1970-01-01 08:01:30",
        ])

    def test_critical_covers_immediate_and_sustained_outages(self):
        for duration, reason in ((0, "开仓或平仓结果待确认"), (120, "持仓的止盈止损已确认")):
            with self.subTest(duration=duration):
                text = live_event_message("demo", "connection", "交易连接异常", 0, {}, {
                    "severity": "critical", "elapsed_seconds": duration, "risk_reason": reason,
                })
                self.assertTrue(text.startswith("🔴 实盘交易告警 · 交易连接异常"))
                self.assertIn("环境：币安合约测试环境", text)
                self.assertIn(f"异常持续时间：{duration} 秒", text)
                self.assertIn(f"最近核对情况：{reason}", text)
                self.assertIn("请立即到币安核对成交、持仓和止盈止损委托", text)

    def test_recovery_uses_severity_and_omits_action(self):
        text = live_event_message("production", "connection", "交易连接已恢复并完成本轮对账", 150_000, {}, {
            "severity": "recovered", "elapsed_seconds": 150,
        })
        self.assertEqual(text.splitlines(), [
            "🟢 实盘交易通知 · 交易连接已恢复并完成对账",
            "",
            "环境：币安正式子账户",
            "",
            "异常持续时间：150 秒",
            "通知时间：1970-01-01 08:02:30",
        ])
