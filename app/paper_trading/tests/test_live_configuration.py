"""Offline demo setup and account-level position-mode checks."""
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import Mock, patch
from app.paper_trading.backend.binance_execution import BinanceExecution, ExchangeError
from app.paper_trading.backend.live_configuration import ConfigurationBlocked, sync_demo_contract
from app.paper_trading.tests import test_live_schedule as fixture
from app.paper_trading.tests.test_binance_execution import OfflineExchange, read_params, response


def config(margin="CROSSED", leverage=20):
    return dict(symbol="ETHUSDT", marginType=margin, leverage=leverage, isAutoAddMargin=False)


class DemoContractTests(TestCase):
    def setUp(self):
        self.pool = ThreadPoolExecutor(3)
        self.addCleanup(self.pool.shutdown)
        self.client = Mock(environment="demo")
        self.client.positions.return_value = {}
        self.client.open_orders.return_value = []
        self.client.open_algos.return_value = []
        self.client.symbol_config.side_effect = [config(), config("ISOLATED"), config("ISOLATED", 5)]

    def sync(self, allowed=lambda: True):
        return sync_demo_contract(self.client, self.pool, "ETHUSDT", "ISOLATED", 5, False, allowed)

    def test_only_changes_mismatches_and_rechecks_before_both_writes(self):
        row, changed = self.sync()
        self.assertEqual(row, config("ISOLATED", 5))
        self.assertEqual(changed, ["margin_mode", "leverage"])
        self.assertEqual(self.client.positions.call_count, 2)
        self.assertEqual(self.client.change_demo_margin.call_args.args, ("ETHUSDT", "ISOLATED"))
        self.assertEqual(self.client.change_leverage.call_args.args, ("ETHUSDT", 5))

    def test_only_writes_leverage_when_margin_matches(self):
        self.client.symbol_config.side_effect = [config("ISOLATED"), config("ISOLATED", 5)]
        self.assertEqual(self.sync()[1], ["leverage"])
        self.client.change_demo_margin.assert_not_called()

    def test_no_change_when_already_aligned(self):
        self.client.symbol_config.side_effect = [config("ISOLATED", 5)]
        self.assertFalse(self.sync()[1])
        self.client.change_demo_margin.assert_not_called()
        self.client.change_leverage.assert_not_called()

    def test_live_credential_or_local_control_change_cannot_write(self):
        self.client.environment = "production"
        with self.assertRaises(ConfigurationBlocked):
            self.sync()
        self.client.environment = "demo"
        with self.assertRaises(ConfigurationBlocked):
            self.sync(lambda: False)
        self.client.change_demo_margin.assert_not_called()
        self.client.change_leverage.assert_not_called()

    def test_exposure_on_either_side_or_pending_order_prevents_change(self):
        for method, rows in (("positions", {"SHORT": {"positionAmt": "-2"}}),
                             ("positions", {"LONG": {"positionAmt": "2"}}),
                             ("positions", {"BOTH": {"positionAmt": "NaN"}}),
                             ("open_orders", [{}]), ("open_algos", [{}])):
            with self.subTest(method=method), patch.object(self.client, method, return_value=rows):
                self.client.symbol_config.side_effect = [config()]
                with self.assertRaises(ConfigurationBlocked):
                    self.sync()
        self.client.change_demo_margin.assert_not_called()

    def test_order_between_writes_prevents_leverage_change(self):
        self.client.open_algos.side_effect = [[], [{}]]
        with self.assertRaises(ConfigurationBlocked):
            self.sync()
        self.client.change_demo_margin.assert_called_once()
        self.client.change_leverage.assert_not_called()

    def test_unknown_post_result_readback_never_replays(self):
        self.client.change_demo_margin.side_effect = ExchangeError("timed out", uncertain=True)
        self.sync()
        self.client.change_demo_margin.assert_called_once()

    def test_mismatch_blocks_even_when_post_acknowledged(self):
        self.client.symbol_config.side_effect = [config(), config()]
        with self.assertRaises(ConfigurationBlocked):
            self.sync()
        self.client.change_demo_margin.assert_called_once()
        self.client.change_leverage.assert_not_called()

    def test_only_demo_routes_allow_margin_and_mode_writes(self):
        wire = OfflineExchange(response({}), response({}), response({}))
        for env in ("production", "demo"):
            client = BinanceExecution("test", "secret", env, opener=wire)
            if env == "production":
                with self.assertRaises(ExchangeError):
                    client.change_demo_margin("ETHUSDT", "ISOLATED", before_send=lambda: True)
                with self.assertRaises(ExchangeError):
                    client.change_demo_position_mode(True, before_send=lambda: True)
                self.assertFalse(wire.requests)
                continue
            client.change_demo_margin("ETHUSDT", "ISOLATED", before_send=lambda: True)
            for hedge in (True, False):
                client.change_demo_position_mode(hedge, before_send=lambda: True)
        self.assertEqual([r.selector for r in wire.requests], ["/fapi/v1/marginType"] + ["/fapi/v1/positionSide/dual"] * 2)
        self.assertTrue(all(r.get_method() == "POST" for r in wire.requests))
        self.assertEqual(read_params(wire.requests[0])["marginType"], "ISOLATED")
        self.assertEqual([read_params(r)["dualSidePosition"] for r in wire.requests[1:]], ["true", "false"])


class ModeControlTests(TestCase):
    def setUp(self):
        case = self.case = fixture.ScheduleTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.live, self.market = case.service, case.exchange
        self.market.environment = "demo"
        for name in ("account_position_risk", "account_open_orders", "account_open_algos"):
            getattr(self.market, name).return_value = []
        self.form = dict(environment="demo", position_mode="one_way", confirm_mode_change=True,
                         daily_loss=100, max_notional=2000)

    def test_demo_start_sync_is_once_after_explicit_resume(self):
        self.live.task_action(self.case.identifier, "pause")
        self.live.task_action(self.case.identifier, "resume")
        self.market.symbol_config.side_effect = [config(), config("ISOLATED"), config("ISOLATED", 5)]
        self.case.task["validated"] = False
        with patch.object(self.live._preparation, "schedule"):
            self.live.tick()
        self.assertTrue(self.case.task["validated"])
        self.market.change_leverage.assert_called_once()
        self.market.change_demo_margin.assert_called_once()
        self.market.ioc.assert_not_called()
        self.assertIn("contract_synced", [e["type"] for e in self.live.detail(self.case.identifier)["events"]])

    def test_mode_change_requires_confirmation_and_correct_environment(self):
        for bad in (dict(environment="production"), dict(confirm_mode_change=False), dict(position_mode="both")):
            with self.assertRaises(ValueError):
                self.live.set_limits({**self.form, **bad})
        self.market.change_demo_position_mode.assert_not_called()

    def test_mode_change_requires_no_account_positions_orders_or_algos(self):
        for method, rows in (("account_position_risk", [{"positionAmt": "-0.01"}]),
                             ("account_open_orders", [{}]), ("account_open_algos", [{}])):
            with self.subTest(method=method), patch.object(self.market, method, return_value=rows):
                with self.assertRaises(ValueError):
                    self.live.set_limits(self.form)
        self.market.change_demo_position_mode.assert_not_called()

    def test_pending_signal_and_conflicting_tasks_cannot_switch(self):
        self.case.task["signal"] = {"side": "long"}
        with self.assertRaises(ValueError):
            self.live.set_limits(self.form)
        del self.case.task["signal"]
        self.live.tasks["another"] = dict(self.case.task, id="another")
        with self.assertRaises(ValueError):
            self.live.set_limits(self.form)
        self.market.change_demo_position_mode.assert_not_called()

    def test_verified_change_refreshes_and_preserves_risk_when_edited(self):
        self.market.position_mode.side_effect = [True, False]
        result = self.live.set_limits(self.form)
        self.assertEqual(result["position_mode"], "one_way")
        self.assertFalse(self.live.hedge_mode)
        self.assertTrue(self.live._startup_reconciliation)
        self.market.change_demo_position_mode.assert_called_once()
        self.live.set_limits(dict(max_notional=800, daily_loss=35))
        self.assertEqual(self.live.snapshot()["limits"]["position_mode"], "one_way")
        self.market.change_demo_position_mode.assert_called_once()
        self.assertEqual(self.market.position_mode.call_count, 2)

    def test_lost_confirmation_does_not_save_limit_changes(self):
        previous = self.live.settings["limits"].copy()
        self.market.position_mode.side_effect = [True, ExchangeError("timeout")]
        with self.assertRaises(ValueError):
            self.live.set_limits(self.form)
        self.assertEqual(self.live.settings["limits"], previous)
        self.assertIsNone(self.live.hedge_mode)
        self.market.change_demo_position_mode.assert_called_once()

    def test_formal_only_verifies_actual_and_rejects_mismatch(self):
        with patch.object(self.live, "environment", "production"):
            with self.assertRaisesRegex(ValueError, "手动"):
                self.live.set_limits(dict(self.form, environment="production"))
            self.live.set_limits(dict(self.form, environment="production", position_mode="hedge"))
        self.market.change_demo_position_mode.assert_not_called()

    def test_account_default_keeps_current_mode(self):
        self.live.set_limits(dict(self.form, position_mode="follow", confirm_mode_change=False))
        self.market.position_mode.assert_not_called()
        self.market.change_demo_position_mode.assert_not_called()
