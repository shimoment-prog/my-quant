"""Exercise local HTTP routing with isolated services and exchange doubles."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.paper_trading.backend.engine import KELTNER_STRATEGY_ID
from app.paper_trading.backend.live import LiveService
from app.paper_trading.backend.storage import Store
from app.paper_trading.server import handler_for


WEBHOOK_PREFIX = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key="
PAPER_WEBHOOK = WEBHOOK_PREFIX + "11111111-1111-1111-1111-111111111111"
DEMO_WEBHOOK = WEBHOOK_PREFIX + "22222222-2222-2222-2222-222222222222"
PRODUCTION_WEBHOOK = WEBHOOK_PREFIX + "33333333-3333-3333-3333-333333333333"
RISK = {"margin": 100, "leverage": 5, "slippage_bps": 20, "max_loss": 100, "signal_ttl_seconds": 360}


class LiveEnvironmentTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        temporary = resources.enter_context(tempfile.TemporaryDirectory())
        self.runtime = Path(temporary)
        resources.enter_context(patch.dict(os.environ, {
            "QUANT_LIVE_ENV": "demo", "QUANT_LIVE_ENABLE": "1",
            "QUANT_LIVE_API_KEY": "", "QUANT_LIVE_API_SECRET": "",
        }))
        self.paper_store = Store(self.runtime / "paper.sqlite3")
        self.addCleanup(self.paper_store.close)
        self.paper_store.write_wecom_webhook(PAPER_WEBHOOK)
        self.paper = Mock(store=self.paper_store)
        self.paper._get.return_value = SimpleNamespace(
            lock=threading.RLock(),
            task={"name": "ETH", "symbol": "ETHUSDT", "interval": "1h", "status": "running",
                  "config": {"strategy": {"id": KELTNER_STRATEGY_ID}}},
        )
        self.saved_credentials = {}
        self.vault = Mock(supported=True)
        self.vault.load.side_effect = self.saved_credentials.get
        self.vault.store.side_effect = lambda env, key, secret: self.saved_credentials.update({env: (key, secret)})
        self.demo = self.service("demo")
        self.production = self.service("production")
        self.exchange_factory = resources.enter_context(patch("app.paper_trading.backend.live.BinanceExecution"))
        self.exchange_factory.return_value.account.return_value = {"assets": [], "positions": []}

    def service(self, environment, *, runtime=None, exchange=None):
        service = LiveService(runtime or self.runtime, self.paper, vault=self.vault,
                              environment=environment, exchange=exchange, clock=lambda: 42)
        self.addCleanup(service.close)
        return service

    def set_handler(self, primary=None):
        primary = primary or self.demo
        alternate = self.production if primary is self.demo else self.demo
        self.handler = handler_for(self.paper, 8088, primary, alternate_live_service=alternate)

    def request(self, path="", *, method="GET", body=None, origin=None, status=200):
        host, port = "127.0.0.1", 8088
        headers = [f"{method} /api/live{path} HTTP/1.1", f"Host: {host}:{port}", "Connection: close"]
        payload = b""
        if body is not None:
            payload = json.dumps(body).encode()
            headers += ["Content-Type: application/json", f"Content-Length: {len(payload)}"]
        if origin is not None:
            headers.append(f"Origin: http://{host}:{port}" if origin == "local" else f"Origin: {origin}")
        request_wire = BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + payload)
        response_wire = BytesIO()
        socket = SimpleNamespace(makefile=lambda *_: request_wire, sendall=response_wire.write)
        self.handler(socket, (host, 12345), SimpleNamespace(server_address=(host, port)))
        response_wire.seek(0)
        response = HTTPResponse(SimpleNamespace(makefile=lambda *_: response_wire))
        response.begin()
        data = json.loads(response.read())
        self.assertEqual(response.status, status, data)
        return data

    def test_environment_scopes_every_task_and_account_route(self):
        self.set_handler(primary=self.production)
        self.assertEqual(self.request()["environment"], "production")
        self.assertEqual(self.request("/heartbeat?environment=demo")["environment"], "demo")
        for environment, limit in (("demo", 4000), ("production", 9000)):
            query = f"?environment={environment}"
            self.request("/limits" + query, method="POST", body={"max_notional": limit, "daily_loss": 100})
            task = self.request("/tasks" + query, method="POST", status=201,
                                body={"source_task_id": "paper-eth", **RISK})
            path = "/tasks/" + task["id"]
            altered = self.request(path + query, method="PATCH", body={"margin": limit / 100})
            self.assertEqual(altered["config"]["margin"], limit / 100)
            self.assertEqual(self.request(path + query)["task"]["id"], task["id"])
        production_task = next(iter(self.production.tasks))
        self.request(f"/tasks/{production_task}?environment=demo", status=404)
        self.request(f"/tasks/{production_task}/start?environment=production", method="POST", status=400)
        self.request("/pause?environment=demo", method="POST")
        self.assertTrue(self.request("?environment=demo")["paused"])
        production = self.request("?environment=production")
        self.assertFalse(production["paused"])
        self.assertEqual(production["limits"]["max_notional"], 9000)
        self.assertEqual(self.request("?environment=demo")["limits"]["max_notional"], 4000)

    def test_live_lifecycle_routes_use_the_selected_environment(self):
        self.set_handler()
        draft = self.request("/tasks?environment=production", method="POST", status=201,
                             body={"source_task_id": "paper-eth", **RISK})
        path = "/tasks/" + draft["id"]
        for action in ("stop", "close", "archive", "restore"):
            with self.subTest(action=action):
                self.request(f"{path}/{action}?environment=demo", method="POST", status=404)
                self.request(f"{path}/{action}?environment=production", method="POST", body={},
                             origin="https://example.com", status=403)
                self.request(f"{path}/{action}?environment=production", method="POST", body={}, status=400)
        self.request(path + "?environment=demo", method="DELETE", status=404)
        deleted = self.request(path + "?environment=production", method="DELETE")
        self.assertEqual(deleted, {"deleted": True})
        self.request(path + "?environment=production", status=404)

    def test_signal_lifetime_can_be_extended_on_create_and_edit(self):
        self.set_handler()
        for environment in ("demo", "production"):
            with self.subTest(environment=environment):
                query = f"?environment={environment}"
                task = self.request("/tasks" + query, method="POST", status=201, body={
                    "source_task_id": "paper-eth", **RISK, "signal_ttl_seconds": 7200,
                })
                self.assertEqual(task["config"]["signal_ttl_seconds"], 7200)
                path = f"/tasks/{task['id']}{query}"
                self.request(path, method="PATCH", body={"signal_ttl_seconds": 86_400})
                self.request(path, method="PATCH", body={"signal_ttl_seconds": 86_401}, status=400)
                self.assertEqual(self.request(path)["task"]["config"]["signal_ttl_seconds"], 86_400)

    def test_environment_query_validation_and_current_aggregate_connection(self):
        self.set_handler()
        for query in ("environment=", "environment=other", "environment=demo&environment=demo",
                      "environment=production&environment="):
            with self.subTest(query=query):
                self.request(f"/heartbeat?{query}", status=400)
        credentials = {"api_key": "mock-key", "api_secret": "mock-secret"}
        path = "/connection?environment=production"
        self.request(path, method="POST", body=credentials, status=403)
        self.request(path, method="POST", body={**credentials, "environment": "demo"}, origin="local", status=400)
        self.exchange_factory.assert_not_called()
        saved = self.request(path, method="POST", body=credentials, origin="local")
        self.assertEqual((saved["environment"], saved["status"]), ("production", "available"))
        checked = self.request("/connection/check", method="POST", body={"environment": "production"}, origin="local")
        self.assertEqual((checked["environment"], checked["status"]), ("production", "available"))
        default = self.request()
        self.assertEqual(default["api_connection"]["status"], "unconfigured")
        self.assertEqual(default["api_connections"]["production"]["status"], "available")
        self.assertEqual(self.request("?environment=production")["enabled"], False)
        self.assertIsNone(self.production.worker)
        self.assertEqual(set(self.saved_credentials), {"production"})

    def test_task_folders_are_isolated_and_do_not_change_trading_state(self):
        self.set_handler()
        demo = "?environment=demo"
        production = "?environment=production"
        task_data = {"source_task_id": "paper-eth", **RISK}
        task = self.request("/tasks" + demo, method="POST", body=task_data, status=201)
        other_task = self.request("/tasks" + production, method="POST", body=task_data, status=201)
        before = self.request("/tasks/" + task["id"] + demo)
        self.assertIsNone(before["task"]["folder_id"])
        self.assertFalse(self.request(demo)["enabled"])
        self.assertFalse(self.request(production)["enabled"])

        folders = "/task-folders"
        folder = self.request(folders + demo, method="POST", body={"name": "  Favorites  "}, status=201)["folder"]
        other_folder = self.request(folders + production, method="POST", body={"name": "Favorites"},
                                    status=201)["folder"]
        self.assertEqual(folder["name"], "Favorites")
        self.request(folders + demo, method="POST", body={"name": "favorites"}, status=400)
        self.request(folders + demo, method="POST", body={"name": "Bad\x00name"}, status=400)

        task_path = "/tasks/" + task["id"]
        other_path = "/tasks/" + other_task["id"]
        self.request(task_path + "/folder" + demo, method="POST", body={}, status=400)
        self.request(task_path + "/folder" + demo, method="POST", body={"folder_id": 0}, status=400)
        self.request(other_path + "/folder" + demo, method="POST", body={"folder_id": folder["id"]}, status=404)
        self.request(task_path + "/folder" + demo, method="POST", body={"folder_id": other_folder["id"]}, status=404)
        moved = self.request(task_path + "/folder" + demo, method="POST", body={"folder_id": folder["id"]})
        self.assertEqual(moved, {"id": task["id"], "folder_id": folder["id"]})
        grouped = self.request(task_path + demo)
        self.assertEqual(grouped, {**before, "task": {**before["task"], "folder_id": folder["id"]}})

        folder_path = folders + "/" + folder["id"]
        self.request(folder_path + production, method="DELETE", status=404)
        renamed = self.request(folder_path + demo, method="PUT", body={"name": "精选"})["folder"]
        self.assertEqual(renamed, {**folder, "name": "精选"})
        self.assertEqual(self.request(demo)["folders"], [renamed])
        self.assertEqual(self.request(production)["folders"], [other_folder])
        self.assertEqual(self.paper_store.task_folders(), ([], {}))

        updated = self.request(task_path + demo, method="PATCH", body={"margin": 125})
        self.assertEqual(updated["folder_id"], folder["id"])
        reopened = self.service("demo")
        self.assertEqual(reopened.snapshot()["folders"], [renamed])
        self.assertEqual(reopened.detail(task["id"])["task"], updated)
        self.request(task_path + "/folder" + demo, method="POST", body={"folder_id": None})
        self.assertIsNone(self.request(task_path + demo)["task"]["folder_id"])
        self.request(task_path + "/folder" + demo, method="POST", body={"folder_id": folder["id"]})

        before_delete = self.request(task_path + demo)
        self.assertEqual(self.request(folder_path + demo, method="DELETE"), {"deleted": True})
        self.assertEqual(self.request(demo)["folders"], [])
        self.assertEqual(self.request(task_path + demo),
                         {**before_delete, "task": {**before_delete["task"], "folder_id": None}})
        self.assertEqual(self.request(production)["folders"], [other_folder])

    def test_task_from_legacy_database_starts_ungrouped(self):
        runtime = self.runtime / "legacy"
        runtime.mkdir()
        with sqlite3.connect(runtime / "execution-demo.sqlite3") as db:
            db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("INSERT INTO jobs VALUES (?, ?)", ("old-task", json.dumps({"id": "old-task", "name": "旧任务"})))
        db.close()
        service = self.service("demo", runtime=runtime)
        self.assertEqual(service.snapshot()["folders"], [])
        self.assertIsNone(service.snapshot()["tasks"][0]["folder_id"])
        folder = service.save_task_folder("旧任务分组")["folder"]
        service.move_task_to_folder("old-task", folder["id"])
        self.assertEqual(service.snapshot()["tasks"][0]["folder_id"], folder["id"])

    def test_robot_is_private_persisted_and_selected_by_environment(self):
        self.set_handler()
        path = "/notifications/wecom"
        test_path = path + "/test"
        self.assertFalse(self.request()["notifications"]["wecom_configured"])
        self.request(test_path + "?environment=demo", method="POST", body={}, status=400)
        self.request(path + "?environment=demo", method="POST", body={"webhook": "https://example.org"}, status=400)
        self.assertEqual(self.request(path + "?environment=demo", method="POST", body={"webhook": DEMO_WEBHOOK}),
                         {"wecom_configured": True})
        self.assertFalse(self.request("?environment=production")["notifications"]["wecom_configured"])
        self.request(path + "?environment=production", method="POST", body={"webhook": PRODUCTION_WEBHOOK})
        with patch("app.paper_trading.backend.live.send_message") as send:
            self.request(test_path + "?environment=demo", method="POST", body={})
            self.request(test_path + "?environment=production", method="POST", body={})
        self.assertEqual([call.args[0] for call in send.call_args_list], [DEMO_WEBHOOK, PRODUCTION_WEBHOOK])
        for call, label in zip(send.call_args_list, ("币安合约测试环境", "币安正式子账户")):
            self.assertEqual(call.args[1].splitlines()[:3], [
                "✅ 实盘交易通知 · 企微机器人已连通", "", f"环境：{label}",
            ])
        self.assertEqual(self.paper_store.read_wecom_webhook(), PAPER_WEBHOOK)
        for environment, webhook, service in (("demo", DEMO_WEBHOOK, self.demo),
                                              ("production", PRODUCTION_WEBHOOK, self.production)):
            self.assertNotIn(WEBHOOK_PREFIX, json.dumps(self.request(f"?environment={environment}")))
            reopened = self.service(environment)
            self.assertEqual(reopened.wecom_webhook, webhook)
            self.assertEqual(reopened.wecom_webhook_path.stat().st_mode & 0o777, 0o600)
            restored = environment == "production"
            message = "交易连接已恢复并完成本轮对账" if restored else "交易连接异常，检查币安仓位与保护单"
            details = {} if restored else {"detail": "币安请求失败"}
            with service.lock, service.db:
                service._journal(None, "connection", message, details, notify=True)
            with patch.object(service.draining, "wait", side_effect=lambda _: service.draining.set()), \
                 patch("app.paper_trading.backend.live.send_message") as send:
                service._deliver()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], webhook)
            if restored:
                self.assertIn("✅ 实盘交易通知 · 交易连接已恢复并完成对账", send.call_args.args[1])
            else:
                self.assertIn("🔴 实盘交易告警 · 交易连接异常", send.call_args.args[1])
                self.assertIn("原因：币安请求失败", send.call_args.args[1])

    def test_startup_credentials_and_production_gate(self):
        self.production.start()
        self.assertFalse(self.production.enabled)
        self.assertIsNone(self.production.worker)
        environment_only = {"QUANT_LIVE_API_KEY": "mock-key", "QUANT_LIVE_API_SECRET": "mock-secret"}
        demo_runtime = self.runtime / "startup-demo"
        demo_runtime.mkdir()
        with patch.dict(os.environ, environment_only):
            demo = self.service("demo", runtime=demo_runtime)
            self.assertTrue(demo.enabled)
            self.assertFalse(self.service("production", runtime=demo_runtime, exchange=Mock()).enabled)
        self.exchange_factory.assert_called_once_with(
            "mock-key", "mock-secret", "demo", stop_event=demo.closed, entry_stop_event=demo.draining)
        self.exchange_factory.reset_mock()
        for flag in ("0", "1"):
            production_runtime = self.runtime / f"startup-production-{flag}"
            production_runtime.mkdir()
            config = {**environment_only, "QUANT_LIVE_ENV": "production", "QUANT_LIVE_ENABLE": flag}
            with patch.dict(os.environ, config):
                self.assertFalse(self.service("demo", runtime=production_runtime).enabled)
                service = self.service("production", runtime=production_runtime)
                self.assertEqual(service.enabled, flag == "1")
        self.assertEqual([call.args[-1] for call in self.exchange_factory.call_args_list], ["production", "production"])


if __name__ == "__main__":
    unittest.main()
