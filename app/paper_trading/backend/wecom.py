"""Send paper-trading signals to the configured WeCom group robot."""

import json
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


SIGNAL_TTL_MS = 60_000
MAX_TEXT_BYTES = 2048
BEIJING = timezone(timedelta(hours=8))
WEBHOOK = re.compile(
    r'https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key='
    r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
)


class WeComError(ValueError):
    """An error safe to expose without leaking Webhook credentials."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_webhook(value: str) -> str:
    if not isinstance(value, str) or not WEBHOOK.fullmatch(value):
        raise WeComError("请输入企业微信官方机器人 Webhook，并检查 key 格式")
    return value


def send_message(webhook: str, text: str) -> None:
    webhook = validate_webhook(webhook)
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WeComError("企业微信消息须为 1 至 2048 字节的文本")
    payload = json.dumps({"msgtype": "text", "text": {"content": text}}, ensure_ascii=False).encode("utf-8")
    request = Request(webhook, data=payload, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            result = json.loads(response.read(8192))
    except HTTPError as exc:
        exc.close()
        raise WeComError(f"企业微信请求返回 HTTP {exc.code}") from None
    except (OSError, URLError):
        raise WeComError("连接企业微信失败，请检查网络") from None
    except (ValueError, RecursionError):
        raise WeComError("企业微信返回无法解析的响应") from None
    code = result.get("errcode") if isinstance(result, dict) else None
    if type(code) is not int or abs(code) > 999_999_999:
        raise WeComError("企业微信响应缺少有效错误码")
    if code != 0:
        raise WeComError(f"企业微信拒绝消息，错误码 {code}")


def _price(value):
    return format(Decimal(str(value)).normalize(), "f")


def _format_beijing(stamp):
    return datetime.fromtimestamp(stamp / 1000, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def entry_message(task, event, latest_price=None, latest_quote_ms=None):
    signal = event["data"]
    stamp = signal["signal_time_ms"]
    side = "做多" if signal["side"] in (1, "long") else "做空"
    account = task["config"]["account"]
    sizing = "保证金" if account["sizing"] == "margin" else "名义仓位"
    name = " ".join(task["name"].splitlines())
    lines = [
        "模拟开仓信号",
        f"任务 {name}",
        f"{task['symbol']} · {task['interval']} · {side}",
        f"参考价 {_price(signal['entry_reference'])}",
        f"初始止损 {_price(signal['initial_stop'])}",
    ]
    if signal.get("target") is not None:
        lines.append(f"止盈 {_price(signal['target'])}")
    elif signal.get("activation_level") is not None:
        lines.append(f"追踪启动价 {_price(signal['activation_level'])}")
    lines.extend((
        f"{sizing} {_price(account['order_amount'])} USDT · {account['leverage']} 倍杠杆",
        f"信号时间 {_format_beijing(stamp)} 北京时间",
        f"信号有效 60 秒，至 {_format_beijing(stamp + SIGNAL_TTL_MS)}",
    ))
    if (isinstance(latest_quote_ms, (int, float)) and abs(latest_quote_ms - stamp) <= SIGNAL_TTL_MS
            and isinstance(latest_price, (int, float)) and math.isfinite(latest_price) and latest_price > 0):
        lines.append(f"最新价 {_price(latest_price)}（{_format_beijing(latest_quote_ms)}）")
    text = "\n".join(lines)
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WeComError("模拟开仓信号超过企业微信的消息长度限制")
    return text
