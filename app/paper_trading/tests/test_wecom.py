"""Offline checks for paper and live trading notices."""

import unittest

from app.paper_trading.backend.wecom import entry_message, live_event_message, live_trade_message


class PaperEntryMessageTests(unittest.TestCase):
    def setUp(self):
        self.account = dict(sizing="margin", order_amount=400, leverage=10)
        self.task = dict(name="UNI", symbol="UNIUSDT", interval="1h", config={"account": self.account})
        self.signal = dict(side=-1, entry_reference=4.445, initial_stop=4.636, target=4.254,
                           signal_time_ms=1_797_800_400_000)

    def message(self):
        return entry_message(self.task, {"data": self.signal}, 4.450, self.signal["signal_time_ms"] + 1000,
                             tick_size="0.001", qty_step="1")

    def test_short_uses_reference_and_whole_contracts_despite_fresh_quote(self):
        text = self.message()
        self.assertIn("进场参考价：4.445\n当前价格：4.450", text)
        self.assertEqual([line for line in text.splitlines() if "触发价" in line], [
            "止盈触发价：4.254 距离开仓 4.30% 预计盈利 171.71U",
            "止损触发价：4.636 距离开仓 4.30% 预计亏损 171.71U",
        ])

    def test_notional_does_not_multiply_leverage_again(self):
        self.account.update(sizing="notional", order_amount=4000)
        text = self.message()
        self.assertIn("开仓名义金额：4000 USDT", text)
        self.assertIn("预计盈利 171.71U", text)
        self.assertIn("预计亏损 171.71U", text)

    def test_trailing_activation_is_not_a_fixed_profit(self):
        self.signal.update(target=None, activation_level=4.254)
        text = self.message()
        self.assertIn("追踪启动价：4.254", text)
        self.assertNotIn("止盈触发价", text)
        self.assertNotIn("预计盈利", text)
        self.assertIn("止损触发价：4.636 距离开仓 4.30% 预计亏损 171.71U", text)

    def test_quantity_below_step_keeps_distance_without_claiming_zero_loss(self):
        self.account.update(order_amount=0.1)
        text = self.message()
        self.assertIn("止损触发价：4.636 距离开仓 4.30%", text)
        self.assertIn("下单数量不足", text)
        self.assertNotIn("0.00U", text)


class LiveTradeMessageTests(unittest.TestCase):
    def test_short_distance_and_profit_use_actual_fill_and_quantity(self):
        details = dict(side="short", entry_reference="0.099", entry_fill="0.1",
                       target="0.09755", stop="0.10125", quantity=2000, exact_quantity="1000", leverage=5)
        for event in ("entry_filled", "protection_confirmed"):
            lines = live_trade_message("production", event, {"symbol": "DOGEUSDT"}, details).splitlines()
            self.assertEqual([line for line in lines if "触发价" in line], [
                "止盈触发价：0.09755 距离开仓 2.45% 预计盈利 2.45U",
                "止损触发价：0.10125 距离开仓 1.25% 预计亏损 1.25U",
            ])

    def test_missing_fill_keeps_trigger_prices_without_inventing_pnl(self):
        text = live_trade_message("demo", "entry_filled", {}, {"target": 120, "stop": 80})
        self.assertIn("止盈触发价：120.00\n止损触发价：80.00\n", text)
        self.assertIn("触发依据：止盈止损均按标记价", text)

    def test_pending_funding_labels_subtotal_separately_from_final_net(self):
        for subtotal, expected in ((-6.911476, "-6.91"), (0, "+0.00"), (3.25, "+3.25")):
            with self.subTest(subtotal=subtotal):
                text = live_trade_message("production", "closed", {}, dict(
                    fee_complete=True, pnl_before_funding=subtotal, funding_unallocated=True, net_pnl=None))
                self.assertIn(f"扣费后盈亏（未含资金费）：{expected} USDT\n本单净盈亏：资金费待核算", text)
                self.assertNotIn("无法完整核算", text)

    def test_pending_commission_suppresses_subtotal_and_preserves_funding_warning(self):
        for pending in (False, True):
            text = live_trade_message("demo", "closed", {}, dict(
                fee_complete=False, pnl_before_funding=None, funding_unallocated=pending, net_pnl=None))
            self.assertIn("本单净盈亏：手续费待核算", text)
            self.assertEqual("资金费待核算" in text, pending)
            self.assertNotIn("扣费后盈亏", text)

    def test_rate_calculation_note_only_applies_to_known_rate_based_net(self):
        for source, net, amount, note in (
            ("rate", 0, "+0.00 USDT", True),
            ("ledger", -19.03880307, "-19.04 USDT", False),
            ("rate", None, "无法完整核算", False),
            (None, None, "无法完整核算", False),
        ):
            details = {"net_pnl": net, "funding_source": source} if source else {}
            text = live_trade_message("production", "closed", {}, details)
            self.assertIn(f"本单净盈亏：{amount}", text)
            self.assertEqual("资金费按结算费率核算" in text, note)


class LiveConnectionMessageTests(unittest.TestCase):
    def test_silver_missing_agreement_points_to_the_matching_account(self):
        task = {"name": "白银", "symbol": "XAGUSDT"}
        text = live_event_message("production", "rejected", "币安请求失败（代码 -4411）（HTTP 400）",
                                  90000, task, {"side": "long"})
        self.assertIn("开仓被拒", text)
        self.assertIn("正式子账户", text)
        self.assertIn("TradFi-Perps", text)
        self.assertIn("不会补单", text)
        self.assertNotIn("核对任务设置", text)
        other = live_event_message("production", "rejected", "保证金不足（代码 -2019）", 90000, task, {})
        self.assertNotIn("TradFi", other)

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
