#!/usr/bin/env python3
"""Run the local trading web application."""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__:
    from .backend.engine import INTERVAL_MS
    from .backend.service import DEFAULT_ACCOUNT, Manager
    from .backend.storage import Store
    from .backend.request_limits import bind_cooldowns
else:
    from backend.engine import INTERVAL_MS
    from backend.service import DEFAULT_ACCOUNT, Manager
    from backend.storage import Store
    from backend.request_limits import bind_cooldowns

ROOT = Path(__file__).resolve().parent
REPOSITORY = ROOT.parents[1]
VERSION = "0.2.0"


def handler_for(manager, port, live_service=None, *, alternate_live_service=None):
    live_services = {service.environment: service for service in (live_service, alternate_live_service)
                     if service is not None}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Avoid per-second API polling noise; keep actual failures visible.
            if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
                super().log_message(fmt, *args)

        def _send(self, data, status=200, mime="application/json; charset=utf-8", headers=None):
            if isinstance(data, (dict, list)):
                data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            elif isinstance(data, str):
                data = data.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _check_origin(self):
            actual_port = self.server.server_address[1]
            host = self.headers.get("Host", "")
            if host not in {"localhost:%d" % actual_port, "127.0.0.1:%d" % actual_port, "[::1]:%d" % actual_port}:
                raise PermissionError("仅允许从本机地址访问")
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + host:
                raise PermissionError("不接受跨站点请求")
            if self.command not in {"GET", "HEAD"} and self.headers.get("Sec-Fetch-Site") == "cross-site":
                raise PermissionError("不接受跨站点修改")

        def _body(self):
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("请使用JSON格式提交")
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                raise ValueError("无效请求长度")
            if not 0 < length <= 262144:
                raise ValueError("请求为空或超过256KB")
            def reject_constant(value):
                raise ValueError("JSON不能包含非有限数值")
            try:
                body = json.loads(self.rfile.read(length), parse_constant=reject_constant)
            except (json.JSONDecodeError, UnicodeError):
                raise ValueError("JSON格式错误")
            if not isinstance(body, dict):
                raise ValueError("请求内容需要是对象")
            return body

        def _dispatch(self):
            self._check_origin()
            url = urllib.parse.urlsplit(self.path)
            path = url.path
            parts = path.strip("/").split("/")
            if parts[:2] == ["api", "live"]:
                query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                return self._dispatch_live(parts[2:], query)
            if self.command == "GET":
                if path == "/api/bootstrap":
                    return self._send({"app": {"name": "模拟交易", "version": VERSION,
                        "execution_note": "公开成交价驱动模拟；收盘信号后等待后续价格成交；断线或暂停后回放历史成交补算账户；未计资金费、标记价及强平。"},
                        "intervals": list(INTERVAL_MS), "strategies": manager.strategies(),
                        **manager.task_sidebar(), "market": manager.market,
                        "notifications": manager.notification_settings(),
                        "defaults": {"account": DEFAULT_ACCOUNT}})
                if path == "/api/tasks":
                    return self._send(manager.task_sidebar())
                if path == "/api/market":
                    return self._send(manager.market)
                if path == "/api/health":
                    return self._send({"status": "ok", "version": VERSION, "market": manager.market["status"]})
                if len(parts) >= 3 and parts[:2] == ["api", "tasks"]:
                    if len(parts) == 4 and parts[3] == "chart":
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                        options = {key: int(query[key][0]) for key in ("before", "around", "limit") if key in query}
                        if any(v < 0 for v in options.values()):
                            raise ValueError("图表时间和数量须为非负整数")
                        return self._send(manager.chart(parts[2], **options))
                    detail = manager.detail(parts[2])
                    if len(parts) == 3:
                        return self._send(detail)
                    if len(parts) == 4 and parts[3] == "trades.csv":
                        columns = ["id", "side", "status", "signal_time_ms", "entry_time_ms", "entry_reference", "entry_fill",
                                   "quantity", "entry_notional", "margin_used", "initial_stop", "stop", "target", "activation_level",
                                   "exit_time_ms", "exit_fill", "exit_reason", "entry_fee", "exit_fee", "gross_pnl", "net_pnl", "balance_after",
                                   "entry_origin", "exit_origin"]
                        stream = io.StringIO()
                        stream.write("\ufeff")
                        writer = csv.DictWriter(stream, columns, extrasaction="ignore")
                        writer.writeheader()
                        for trade in detail["trades"]:
                            writer.writerow({**trade, **{key: json.dumps(trade[key], ensure_ascii=False) if trade.get(key) else ""
                                                          for key in ("entry_origin", "exit_origin")}})
                        return self._send(stream.getvalue(), mime="text/csv; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="trades-%s.csv"' % parts[2]})
                files = {"/": ROOT / "frontend/index.html", "/assets/app.js": ROOT / "frontend/app.js",
                         "/assets/styles.css": ROOT / "frontend/styles.css",
                         "/vendor/lightweight-charts.js": REPOSITORY / "vendor/lightweight-charts/lightweight-charts-4.2.3.js"}
                if path in files and files[path].is_file():
                    mime = "text/html; charset=utf-8" if path == "/" else "text/css; charset=utf-8" if path.endswith("css") else "text/javascript; charset=utf-8"
                    return self._send(files[path].read_bytes(), mime=mime)
            elif self.command == "POST":
                body = self._body()
                if path == "/api/tasks":
                    return self._send(manager.create(body), 201)
                if path == "/api/task-folders":
                    return self._send(manager.save_task_folder(body.get("name")), 201)
                if path == "/api/strategies":
                    return self._send(manager.save_strategy(body), 201)
                if path == "/api/notifications/wecom":
                    return self._send(manager.configure_wecom(body.get("webhook")))
                if path == "/api/notifications/wecom/test":
                    return self._send(manager.test_wecom())
                if path == "/api/market/refresh":
                    threading.Thread(target=manager.refresh_market, daemon=True).start()
                    return self._send({"status": "refreshing"})
                if len(parts) == 4 and parts[:2] == ["api", "tasks"]:
                    if parts[3] == "action":
                        return self._send(manager.action(parts[2], body.get("action")))
                    if parts[3] == "rename":
                        return self._send(manager.rename(parts[2], body.get("name")))
                    if parts[3] == "folder":
                        if "folder_id" not in body:
                            raise ValueError("请选择文件夹或移至未分组")
                        return self._send(manager.move_task_to_folder(parts[2], body["folder_id"]))
                    if parts[3] == "notifications":
                        return self._send(manager.set_task_notifications(parts[2], body.get("enabled")))
                    if parts[3] == "copy":
                        return self._send(manager.copy_task(parts[2], body), 201)
                if len(parts) == 3 and parts[:2] == ["api", "strategies"]:
                    return self._send(manager.save_strategy(body, parts[2]), 201)
            elif self.command == "PUT":
                if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
                    return self._send(manager.update(parts[2], self._body()))
                if len(parts) == 3 and parts[:2] == ["api", "task-folders"]:
                    return self._send(manager.save_task_folder(self._body().get("name"), parts[2]))
            elif self.command == "DELETE":
                if len(parts) == 3 and parts[:2] == ["api", "task-folders"]:
                    return self._send(manager.delete_task_folder(parts[2]))
                if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
                    manager.delete(parts[2])
                    return self._send({"deleted": True})
            self._send({"error": "接口或资源不存在"}, 404)

        def _live_snapshot(self, snapshot):
            if alternate_live_service is None:
                return snapshot
            environment = snapshot["environment"]
            snapshot["api_connections"] = {
                name: snapshot["api_connection"] if name == environment else service.connection_status()
                for name, service in live_services.items()
            }
            return snapshot

        def _dispatch_live(self, parts, query):
            if live_service is None:
                return self._send({"error": "实盘服务不可用"}, 503)
            requested = query.get("environment")
            if requested is not None and (len(requested) != 1 or requested[0] not in ("demo", "production")):
                raise ValueError("请选择合约测试或正式子账户")
            environment = requested[0] if requested else live_service.environment
            connection = self.command == "POST" and parts in (["connection"], ["connection", "check"])
            transport = self.command == "POST" and parts == ["entry-transport"]
            if transport:
                if self.headers.get("Origin") != "http://" + self.headers["Host"]:
                    raise PermissionError("请在本机交易工作台切换开仓通道")
                if not requested:
                    raise ValueError("请明确指定交易环境")
            if connection:
                if self.headers.get("Origin") != "http://" + self.headers["Host"]:
                    raise PermissionError("请在本机实盘交易页面配置 API")
                body = self._body()
                if "environment" in body:
                    chosen = body["environment"]
                    if chosen not in ("demo", "production"):
                        raise ValueError("请选择合约测试或正式子账户")
                    if requested and chosen != environment:
                        raise ValueError("URL 与请求内容指定的交易环境不一致")
                    environment = chosen
            service = live_services.get(environment)
            if service is None and connection and requested is None and alternate_live_service is None:
                # Standalone handlers have always supported read-only checks for the alternate environment.
                service = live_service
            if service is None:
                return self._send({"error": "此交易环境的服务不可用"}, 503)
            if self.command != "GET" and service.draining.is_set():
                return self._send({"error": "交易工作台正在关闭"}, 503)
            if connection:
                return self._send(service.api_connection(body, save=len(parts) == 1))
            if transport:
                return self._send(service.set_entry_transport(self._body()))
            if self.command == "GET":
                if not parts:
                    return self._send(self._live_snapshot(service.snapshot()))
                if parts == ["heartbeat"]:
                    return self._send(service.heartbeat())
                if len(parts) == 2 and parts[0] == "tasks":
                    return self._send(service.detail(parts[1]))
            elif self.command == "POST":
                if parts in (["notifications", "wecom"], ["notifications", "wecom", "test"]):
                    body = self._body()
                    if "channel" in body and not isinstance(body["channel"], str):
                        raise ValueError("无效的企微通知类型")
                    channel = body.get("channel")
                    if len(parts) == 3:
                        return self._send(service.test_wecom(channel))
                    return self._send(service.configure_wecom(body.get("webhook"), channel))
                if parts == ["tasks"]:
                    return self._send(service.create(self._body()), 201)
                if parts == ["task-folders"]:
                    return self._send(service.save_task_folder(self._body().get("name")), 201)
                if parts == ["limits"]:
                    body = self._body()
                    if "position_mode" in body or "confirm_mode_change" in body:
                        if not requested or body.get("environment") != environment:
                            raise ValueError("请明确指定同一个交易环境")
                        if self.headers.get("Origin") != "http://" + self.headers["Host"]:
                            raise PermissionError("请在本机交易工作台设置持仓模式")
                    return self._send(service.set_limits(body))
                if len(parts) == 1 and parts[0] in {"pause", "resume"}:
                    if self.headers.get("Content-Length", "0") != "0":
                        self._body()
                    return self._send(self._live_snapshot(service.account_action(parts[0])))
                if len(parts) == 3 and parts[0] == "tasks":
                    if parts[2] == "folder":
                        body = self._body()
                        if "folder_id" not in body:
                            raise ValueError("请选择文件夹或移至未分组")
                        return self._send(service.move_task_to_folder(parts[1], body["folder_id"]))
                    if parts[2] in {"start", "pause", "takeover", "resume", "stop", "close", "archive", "restore"}:
                        if self.headers.get("Content-Length", "0") != "0":
                            self._body()
                        return self._send(service.task_action(parts[1], parts[2]))
            elif self.command == "PATCH" and len(parts) == 2 and parts[0] == "tasks":
                return self._send(service.configure(parts[1], self._body()))
            elif self.command == "PUT" and len(parts) == 2 and parts[0] == "task-folders":
                return self._send(service.save_task_folder(self._body().get("name"), parts[1]))
            elif self.command == "DELETE" and len(parts) == 2:
                if parts[0] == "task-folders":
                    return self._send(service.delete_task_folder(parts[1]))
                if parts[0] == "tasks":
                    return self._send(service.delete_task(parts[1]))
            self._send({"error": "接口或资源不存在"}, 404)

        def do_GET(self):
            self._run()

        def do_POST(self):
            self._run()

        def do_PUT(self):
            self._run()

        def do_PATCH(self):
            self._run()

        def do_DELETE(self):
            self._run()

        def _run(self):
            try:
                self._dispatch()
            except PermissionError as exc:
                self._send({"error": str(exc)}, 403)
            except KeyError as exc:
                self._send({"error": str(exc.args[0])}, 404)
            except (ValueError, TypeError) as exc:
                self._send({"error": str(exc)}, 400)
            except Exception as exc:
                self.log_error("request failed: %s", exc)
                self._send({"error": "后台处理失败，请查看运行终端"}, 500)
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--runtime", type=Path, default=ROOT / "runtime")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    args.runtime.mkdir(parents=True, exist_ok=True)
    # Prevent multiple workers from using the same runtime.
    import fcntl

    if __package__:
        from .backend.live import LiveService, SHUTDOWN_TIMEOUT_SECONDS
        from .backend.production_market import ProductionMarket, SharedFeed
    else:
        from backend.live import LiveService, SHUTDOWN_TIMEOUT_SECONDS
        from backend.production_market import ProductionMarket, SharedFeed

    with ExitStack() as resources:
        lock_file = resources.enter_context((args.runtime / "server.lock").open("a+"))
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("此runtime目录已有后台运行，请使用原服务或指定另一runtime目录")
        bind_cooldowns(args.runtime)
        store = Store(args.runtime / "paper.sqlite3")
        resources.callback(store.close)
        production_market = ProductionMarket()
        resources.callback(production_market.close)
        manager = Manager(store, client=production_market, feed_factory=SharedFeed, online=False)
        resources.callback(manager.shutdown)
        live_services = []
        shutdown_deadline = None

        def close_live_services():
            deadline = shutdown_deadline or time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS
            for service in live_services:
                service.begin_shutdown()
            stopped = [service.close(deadline=deadline) for service in live_services]
            if not all(stopped):
                # Keep the runtime lock until process exit. An in-flight request
                # can still return, so do not close its DB or yield execution to
                # another process while this process remains alive.
                print("实盘退出等待超过时限，重启后将核对已保存的委托", file=sys.stderr, flush=True)
                os._exit(0)

        resources.callback(close_live_services)
        live_service = LiveService(args.runtime, manager, production_market=production_market)
        live_services.append(live_service)
        alternate_environment = "production" if live_service.environment == "demo" else "demo"
        alternate_service = LiveService(args.runtime, manager, environment=alternate_environment,
                                        production_market=production_market)
        live_services.append(alternate_service)
        httpd = resources.enter_context(
            ThreadingHTTPServer(("127.0.0.1", args.port),
                                handler_for(manager, args.port, live_service, alternate_live_service=alternate_service))
        )
        httpd.daemon_threads = True

        def stop(_signal, _frame):
            nonlocal shutdown_deadline
            if shutdown_deadline is not None:
                return
            shutdown_deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS

            def stop_accepting():
                for service in live_services:
                    service.begin_shutdown()
                manager.closed.set()
                httpd.shutdown()

            threading.Thread(target=stop_accepting, daemon=True).start()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        live_service.start()
        alternate_service.start()
        manager.start()
        print("交易工作台：http://127.0.0.1:%d" % args.port, flush=True)
        print("数据目录：%s" % args.runtime.resolve(), flush=True)
        httpd.serve_forever(poll_interval=.5)


if __name__ == "__main__":
    main()
