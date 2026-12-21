import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, call, patch

from app.paper_trading.backend.binance_execution import ExchangeError
from app.paper_trading.backend.live import LiveService


class LiveConnectionTests(unittest.TestCase):
    def setUp(self):
        runtime = tempfile.TemporaryDirectory()
        self.addCleanup(runtime.cleanup)
        environment = patch.dict(os.environ, {
            "QUANT_LIVE_ENV": "demo", "QUANT_LIVE_ENABLE": "",
            "QUANT_LIVE_API_KEY": "", "QUANT_LIVE_API_SECRET": "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.vault = Mock(supported=True)
        self.saved = {}
        self.vault.load.side_effect = self.saved.get
        self.vault.store.side_effect = lambda env, key, secret: self.saved.update({env: (key, secret)})
        self.service = LiveService(Path(runtime.name), Mock(), vault=self.vault, clock=lambda: 42)
        self.addCleanup(self.service.close)
        exchange_class = patch("app.paper_trading.backend.live.BinanceExecution")
        self.exchange = exchange_class.start().return_value
        self.addCleanup(exchange_class.stop)
        self.exchange.account.return_value = {"assets": [], "positions": []}

    def test_production_can_be_linked_with_demo_execution_inactive(self):
        credentials = {"environment": "production", "api_key": "example-key", "api_secret": "example-secret"}
        result = self.service.api_connection(credentials, save=True)
        self.assertEqual((result["status"], result["checked_ms"]), ("available", 42))
        self.assertEqual(self.saved, {"production": ("example-key", "example-secret")})
        self.assertEqual(self.service.api_connection({"environment": "production"})["status"], "available")
        state = self.service.snapshot()
        self.assertEqual(state["api_connection"]["status"], "unconfigured")
        self.assertFalse(state["enabled"])
        self.assertFalse(state["configured"])
        self.assertNotIn("example-", json.dumps(state))
        self.assertEqual(self.exchange.method_calls, [call.account(), call.close_transport(ANY)] * 2)

    def test_failed_probe_preserves_saved_credentials_and_status(self):
        self.service.api_connection({"api_key": "example-key", "api_secret": "example-secret"}, save=True)
        self.exchange.account.side_effect = ExchangeError("币安拒绝签名读取", code=-2015)
        result = self.service.api_connection({"api_key": "example-key", "api_secret": "wrong-secret"}, save=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.saved, {"demo": ("example-key", "example-secret")})
        self.assertEqual(self.service.snapshot()["api_connection"]["status"], "available")

    def test_saving_cannot_resume_preexisting_tasks_without_client(self):
        self.service.tasks["existing"] = {"control": "running"}
        result = self.service.api_connection({"api_key": "example-key", "api_secret": "example-secret"}, save=True)
        self.assertEqual(result["status"], "available")
        self.assertFalse(self.service.enabled)
        self.assertIsNone(self.service.worker)

    def test_inactive_api_key_cannot_silently_replace_saved_key(self):
        self.saved["production"] = ("original-key", "original-secret")
        with self.assertRaisesRegex(ValueError, "已绑定 API Key"):
            self.service.api_connection(
                {"environment": "production", "api_key": "new-key", "api_secret": "new-secret"}, save=True)
        self.exchange.account.assert_not_called()


if __name__ == "__main__":
    unittest.main()
