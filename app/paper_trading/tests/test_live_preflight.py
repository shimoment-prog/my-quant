import unittest
from unittest.mock import Mock

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live_preflight import check_account


class LivePreflightTests(unittest.TestCase):
    def setUp(self):
        self.exchange = Mock()
        self.exchange.filters.return_value = {
            "status": "TRADING", "marginAsset": "USDT", "contractType": "PERPETUAL",
        }
        self.exchange.account.return_value = {
            "positions": [], "assets": [{"asset": "USDT", "availableBalance": "1000"}],
        }
        self.exchange.symbol_config.return_value = {
            "marginType": "ISOLATED", "isAutoAddMargin": False, "leverage": "5",
        }
        self.exchange.open_orders.return_value = []
        self.exchange.open_algos.return_value = []

    def test_single_direction_remains_supported(self):
        self.exchange.position_mode.return_value = False

        checks, leverage = check_account(self.exchange, "ETHUSDT")

        self.assertTrue(all(checks.values()))
        self.assertIn("持仓模式（单向持仓）", checks)
        self.assertEqual(leverage, 5)
        with self.assertRaisesRegex(ValueError, "账户须使用双向持仓"):
            check_account(self.exchange, "ETHUSDT", side="short")

    def test_commodity_requires_silver_and_supported_execution_and_protection(self):
        self.exchange.position_mode.return_value = False
        silver = {"symbol": "XAGUSDT", "baseAsset": "XAG", "status": "TRADING", "quoteAsset": "USDT",
                  "marginAsset": "USDT", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "COMMODITY",
                  "timeInForce": ["GTC", "IOC"],
                  "orderTypes": ["LIMIT", "MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"]}
        self.exchange.filters.return_value = silver
        checks, leverage = check_account(self.exchange, "XAGUSDT")
        self.assertTrue(all(checks.values()))
        self.assertEqual(leverage, 5)
        self.exchange.account.reset_mock()
        for change in ({"symbol": "CLUSDT", "baseAsset": "CL"}, {"underlyingType": "EQUITY"},
                       {"quoteAsset": "USDC"}, {"marginAsset": "USDC"}, {"timeInForce": ["GTC"]},
                       {"status": "PENDING_TRADING"}, {"orderTypes": ["LIMIT", "MARKET", "STOP_MARKET"]},
                       {"orderTypes": ["LIMIT", "MARKET", "TAKE_PROFIT_MARKET"]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.exchange.filters.return_value = dict(silver, **change)
                check_account(self.exchange, change.get("symbol", "XAGUSDT"))
        self.exchange.account.assert_not_called()

    def test_isolated_preflight_matches_requested_auto_add_margin(self):
        self.exchange.position_mode.return_value = False
        for actual in (False, True, "true"):
            with self.subTest(actual=actual):
                self.exchange.symbol_config.return_value["isAutoAddMargin"] = actual
                default_checks, _ = check_account(self.exchange, "ETHUSDT")
                enabled_checks, _ = check_account(self.exchange, "ETHUSDT", auto_add_margin=True)
                self.assertEqual(default_checks["关闭自动追加保证金"], actual is False)
                self.assertEqual(enabled_checks["开启自动追加保证金"], actual is not False)

    def test_auto_add_margin_requires_isolated_mode(self):
        with self.assertRaisesRegex(ValueError, "自动追加保证金只适用于逐仓"):
            check_account(self.exchange, "ETHUSDT", margin_mode="cross", auto_add_margin=True)
        self.exchange.filters.assert_not_called()

    def test_hedge_checks_only_selected_direction_when_provided(self):
        self.exchange.position_mode.return_value = True
        self.exchange.account.return_value["positions"] = [
            {"symbol": "ETHUSDT", "positionSide": "LONG", "positionAmt": "1"},
        ]
        self.exchange.open_algos.return_value = [{"positionSide": "LONG"}]

        checks, _ = check_account(self.exchange, "ETHUSDT")
        self.assertFalse(checks["多头方向无持仓"])
        self.assertFalse(checks["多头方向无挂单（含条件单）"])
        self.assertTrue(checks["空头方向无持仓"])
        self.assertTrue(checks["空头方向无挂单（含条件单）"])

        short_checks, leverage = check_account(self.exchange, "ETHUSDT", side="short")
        self.assertTrue(all(short_checks.values()))
        self.assertNotIn("多头方向无持仓", short_checks)
        self.assertEqual(leverage, 5)

    def test_hedge_fails_if_an_order_lacks_a_recognized_direction(self):
        self.exchange.position_mode.return_value = True
        self.exchange.open_orders.return_value = [{"positionSide": "BOTH"}]

        with self.assertRaisesRegex(ExchangeError, "币安未返回有效的多空持仓方向"):
            check_account(self.exchange, "ETHUSDT", side="short")

    def test_cross_uses_aggregate_equity_fields_and_available_margin(self):
        self.exchange.position_mode.return_value = False
        self.exchange.account.return_value.update({
            "assets": [{"asset": "USDT", "availableBalance": "0"}],
            "availableBalance": "1000",
            "totalCrossWalletBalance": "1000",
            "totalCrossUnPnl": "0",
            "totalMaintMargin": "0",
        })
        self.exchange.symbol_config.return_value = {"marginType": "CROSSED", "leverage": "5"}

        checks, leverage = check_account(self.exchange, "ETHUSDT", margin_mode="cross")
        self.assertTrue(all(checks.values()))
        self.assertIn("全仓", checks)
        self.assertNotIn("关闭自动追加保证金", checks)
        self.assertEqual(leverage, 5)

        self.exchange.account.return_value.pop("totalCrossUnPnl")
        checks, _ = check_account(self.exchange, "ETHUSDT", margin_mode="cross")
        self.assertFalse(checks["全仓账户保证金数据可核对"])
