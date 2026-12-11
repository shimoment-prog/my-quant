"""Monitor live executor heartbeats from an independent host."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
import sys
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .wecom import BEIJING, NoRedirect, WeComError, live_environment_name, send_message, validate_webhook


def _health_url(value):
    try:
        url = urlsplit(value)
        if (url.scheme in ("http", "https") and url.hostname and url.path == "/api/live/heartbeat"
                and not (url.username or url.password or url.query or url.fragment)):
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("请输入实盘心跳接口的 HTTP(S) 地址")


def _seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("秒数必须为正数")
    return number


def fetch_heartbeat(url):
    request = Request(url, headers={"Accept": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=5) as response:
        data = response.read(8193)
    if len(data) > 8192:
        raise ValueError("心跳响应过大")
    payload = json.loads(data)
    if not isinstance(payload, dict) or type(payload.get("configured")) is not bool:
        raise ValueError("心跳响应格式错误")
    heartbeat = payload.get("heartbeat_ms")
    if heartbeat is not None and (type(heartbeat) is not int or heartbeat <= 0):
        raise ValueError("心跳时间格式错误")
    if not isinstance(payload.get("environment"), str):
        raise ValueError("心跳环境格式错误")
    return payload


class Watchdog:
    """Emit one alert for each outage and one after the heartbeat recovers."""

    def __init__(self, url, notify, timeout_seconds, *, fetch=fetch_heartbeat):
        self._url = url
        self._notify = notify
        self._timeout_ms = timeout_seconds * 1000
        self._fetch = fetch
        self._first_poll_ms = None
        self._last_response_ms = None
        self._last_heartbeat_ms = None
        self._environment = None
        self._down = False

    def poll(self, now_ms):
        if self._first_poll_ms is None:
            self._first_poll_ms = now_ms
        try:
            payload = self._fetch(self._url)
        except (OSError, ValueError):
            last_response = self._last_response_ms or self._first_poll_ms
            if now_ms - last_response < self._timeout_ms:
                return
            issue = "监控端无法读取实盘心跳"
        else:
            self._last_response_ms = now_ms
            heartbeat = payload["heartbeat_ms"]
            self._environment = payload["environment"]
            if heartbeat is not None and heartbeat <= now_ms + self._timeout_ms:
                self._last_heartbeat_ms = heartbeat
            if not payload["configured"]:
                issue = "实盘执行器未配置"
            elif heartbeat is None:
                issue = "尚未收到实盘执行器心跳"
            elif heartbeat > now_ms + self._timeout_ms:
                issue = "实盘主机时间与监控主机偏差过大"
            elif now_ms - heartbeat >= self._timeout_ms:
                issue = "实盘执行器心跳超时"
            else:
                issue = None
        is_down = issue is not None
        if self._down == is_down:
            return
        stamp = (datetime.fromtimestamp(self._last_heartbeat_ms / 1000, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
                 if self._last_heartbeat_ms else "未收到")
        environment = live_environment_name(self._environment)
        checked_at = datetime.fromtimestamp(now_ms / 1000, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        if is_down:
            message = (
                f"🔴 实盘交易告警 · {issue}\n\n"
                f"环境：{environment}\n"
                f"最后心跳（北京时间）：{stamp}\n"
                "处理建议：到币安核对持仓和止盈止损委托。\n"
                f"告警时间（北京时间）：{checked_at}"
            )
        else:
            message = (
                "✅ 实盘执行器心跳恢复\n\n"
                f"环境：{environment}\n"
                f"最近心跳（北京时间）：{stamp}\n"
                "说明：订单、仓位与开仓状态以平台对账结果为准。\n"
                f"恢复时间（北京时间）：{checked_at}"
            )
        self._notify(message)
        self._down = is_down


def main(argv=None):
    parser = argparse.ArgumentParser(description="监控实盘服务心跳并通过企微通知")
    parser.add_argument("--health-url", type=_health_url, required=True, help="心跳接口 URL")
    parser.add_argument("--interval", type=_seconds, default=10, help="轮询间隔秒数，默认 10")
    parser.add_argument("--timeout", type=_seconds, default=60, help="心跳及连接超时秒数，默认 60")
    args = parser.parse_args(argv)
    try:
        webhook = validate_webhook(os.environ.get("QUANT_LIVE_WATCHDOG_WEBHOOK"))
    except WeComError:
        parser.error("请在监控主机设置 QUANT_LIVE_WATCHDOG_WEBHOOK")
    watchdog = Watchdog(args.health_url, lambda message: send_message(webhook, message), args.timeout)
    try:
        while True:
            try:
                watchdog.poll(int(time.time() * 1000))
            except WeComError:
                print("企微投递失败，下次轮询继续尝试", file=sys.stderr, flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
