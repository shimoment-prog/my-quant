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


def _price(value, minimum_places=0):
    decimal = Decimal(str(value)).normalize()
    places = max(minimum_places, -decimal.as_tuple().exponent)
    return format(decimal, f".{places}f")


def _format_beijing(stamp):
    return datetime.fromtimestamp(stamp / 1000, BEIJING).strftime("%H:%M:%S")


def entry_message(task, event, latest_price=None, latest_quote_ms=None, *, tick_size=None):
    signal = event["data"]
    stamp = signal["signal_time_ms"]
    side = "🟢 做多" if signal["side"] in (1, "long") else "🔴 做空"
    account = task["config"]["account"]
    sizing = "开仓保证金" if account["sizing"] == "margin" else "开仓名义金额"
    name = " ".join(task["name"].splitlines())
    interval = task["interval"]
    period = interval[:-1] + {"m": "分钟", "h": "小时", "d": "天"}[interval[-1]]
    price_places = -Decimal(str(tick_size)).normalize().as_tuple().exponent if tick_size else 0
    current_price = "暂不可用"
    if (isinstance(latest_quote_ms, (int, float)) and abs(latest_quote_ms - stamp) <= SIGNAL_TTL_MS
            and isinstance(latest_price, (int, float)) and math.isfinite(latest_price) and latest_price > 0):
        current_price = _price(latest_price, price_places)
    lines = [
        "😊模拟交易开仓提醒",
        "",
        f"任务：{name}",
        f"方向：{side}",
        f"品种：{task['symbol']}",
        f"周期：{period}",
        "",
        f"进场参考价：{_price(signal['entry_reference'], price_places)}",
        f"当前价格：{current_price}",
        f"止损价格：{_price(signal['initial_stop'], price_places)}",
    ]
    if signal.get("target") is not None:
        lines.append(f"止盈价格：{_price(signal['target'], price_places)}")
    elif signal.get("activation_level") is not None:
        lines.append(f"追踪启动价：{_price(signal['activation_level'], price_places)}")
    lines.extend((
        "",
        f"{sizing}：{_price(account['order_amount'])} USDT",
        f"杠杆：{_price(account['leverage'])}倍",
        "",
        f"信号确认：{_format_beijing(stamp)}",
        f"有效至：{_format_beijing(stamp + SIGNAL_TTL_MS)}",
    ))
    text = "\n".join(lines)
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WeComError("模拟开仓信号超过企业微信的消息长度限制")
    return text
