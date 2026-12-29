"""Format and send trading notifications to WeCom group robots."""

import json
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .engine import INTERVAL_MS


QUOTE_MAX_OFFSET_MS = 60_000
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


def _price(value, minimum_places=0, *, grouped=False):
    decimal = Decimal(str(value)).normalize()
    places = max(minimum_places, -decimal.as_tuple().exponent)
    grouping = "," if grouped else ""
    return format(decimal, f"{grouping}.{places}f")


def entry_signal_expiry_ms(task, signal_time_ms):
    return signal_time_ms + INTERVAL_MS[task["interval"]]


def _trigger_text(value, entry, side, quantity, places=2):
    if value is None:
        return "—"
    text = _price(value, places, grouped=True)
    if entry is None or Decimal(str(entry)) <= 0:
        return text
    entry = Decimal(str(entry))
    move = Decimal(str(value)) - entry
    text += f" 距离开仓 {abs(move) / entry:.2%}"
    direction = {1: 1, -1: -1, "long": 1, "short": -1}.get(side)
    if direction is None or quantity is None:
        return text
    # Linear USDT contracts. Quantity already reflects leverage.
    pnl = move * direction * abs(Decimal(str(quantity)))
    if not pnl:
        return text + " 预计盈亏 0.00U"
    return text + f" 预计{'盈利' if pnl > 0 else '亏损'} {abs(pnl):,.2f}U"


def _signal_quantity(account, reference, qty_step):
    # Paper alerts precede the fill. Estimate at the signal price, never a later quote.
    amount = Decimal(str(account["order_amount"]))
    if account["sizing"] == "margin":
        amount *= Decimal(str(account["leverage"]))
    quantity = amount / Decimal(str(reference))
    if qty_step:
        step = Decimal(str(qty_step))
        quantity = (quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step
    return quantity


def entry_message(task, event, latest_price=None, latest_quote_ms=None, *, tick_size=None, qty_step=None):
    signal = event["data"]
    stamp = signal["signal_time_ms"]
    confirmed = datetime.fromtimestamp(stamp / 1000, BEIJING)
    expires = datetime.fromtimestamp(entry_signal_expiry_ms(task, stamp) / 1000, BEIJING)
    expiry_format = "%H:%M:%S" if expires.date() == confirmed.date() else "%Y-%m-%d %H:%M:%S"
    side = "🟢 做多" if signal["side"] in (1, "long") else "🔴 做空"
    account = task["config"]["account"]
    sizing = "开仓保证金" if account["sizing"] == "margin" else "开仓名义金额"
    name = " ".join(task["name"].splitlines())
    interval = task["interval"]
    period = interval[:-1] + {"m": "分钟", "h": "小时", "d": "天"}[interval[-1]]
    price_places = -Decimal(str(tick_size)).normalize().as_tuple().exponent if tick_size else 0
    reference = signal["entry_reference"]
    quantity = _signal_quantity(account, reference, qty_step)

    def trigger(key):
        return _trigger_text(signal[key], reference, signal["side"], quantity or None, price_places)

    current_price = "暂不可用"
    if (isinstance(latest_quote_ms, (int, float)) and abs(latest_quote_ms - stamp) <= QUOTE_MAX_OFFSET_MS
            and isinstance(latest_price, (int, float)) and math.isfinite(latest_price) and latest_price > 0):
        current_price = _price(latest_price, price_places, grouped=True)
    lines = [
        "😊模拟交易开仓提醒",
        "",
        f"任务：{name}",
        f"方向：{side}",
        f"品种：{task['symbol']}",
        f"周期：{period}",
        "",
        f"进场参考价：{_price(reference, price_places, grouped=True)}",
        f"当前价格：{current_price}",
    ]
    if signal.get("target") is not None:
        lines.append(f"止盈触发价：{trigger('target')}")
    elif signal.get("activation_level") is not None:
        lines.append(f"追踪启动价：{_price(signal['activation_level'], price_places, grouped=True)}")
    lines.extend((
        f"止损触发价：{trigger('initial_stop')}",
        "盈亏按进场参考价估算，未计手续费和滑点。" if quantity else "按进场参考价估算，下单数量不足一个合约步长。",
        "",
        f"{sizing}：{_price(account['order_amount'])} USDT",
        f"杠杆：{_price(account['leverage'])}倍",
        "",
        f"信号确认：{confirmed:%H:%M:%S}",
        f"有效至：{expires:{expiry_format}}",
    ))
    text = "\n".join(lines)
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise WeComError("模拟开仓信号超过企业微信的消息长度限制")
    return text


def live_environment_name(environment):
    return {"production": "币安正式子账户", "live": "币安正式子账户",
            "demo": "币安合约测试环境"}.get(environment, "未知")


def live_trade_message(environment, event_type, task, details):
    opened = event_type != "closed"
    environment_name = live_environment_name(environment)
    symbol = task.get("symbol", "—")
    asset = symbol.removesuffix("USDT")
    side = {"long": "🟢 做多" if opened else "🟢 多单",
            "short": "🔴 做空" if opened else "🔴 空单"}.get(details.get("side"), "—")

    def price(key):
        value = details.get(key)
        return _price(value, 2, grouped=True) if value is not None else "—"

    def stamp(key):
        value = details.get(key)
        return datetime.fromtimestamp(value / 1000, BEIJING).strftime("%H:%M:%S") if value is not None else "—"

    def usdt(key, unavailable="暂不可用", *, signed=False):
        value = details.get(key)
        spec = "+,.2f" if signed else ",.2f"
        return f"{Decimal(str(value)):{spec}} USDT" if value is not None else unavailable

    quantity = details.get("exact_quantity", details.get("quantity"))
    quantity_text = f"{Decimal(str(quantity)):f} {asset}" if quantity is not None else "—"

    def trigger(key):
        return _trigger_text(details.get(key), details.get("entry_fill"), details.get("side"), quantity)

    name = " ".join(task.get("name", "—").splitlines())
    lines = [
        "😊 实盘交易开仓提醒" if opened else "✅ 实盘交易平仓提醒",
        "",
        f"环境：{environment_name}",
        f"任务：{name}",
        f"方向：{side}",
        f"品种：{symbol}",
    ]
    if opened:
        interval = task.get("interval")
        period = interval[:-1] + {"m": "分钟", "h": "小时", "d": "天"}[interval[-1]] if interval else "—"
        protection_status = "✅ 已确认" if event_type == "protection_confirmed" else "🟡 待确认"
        leverage = details.get("leverage")
        leverage_text = f"{leverage}倍" if leverage is not None else "—"
        if details.get("margin_mode"):
            leverage_text += f" · {details['margin_mode']}"
        lines.extend((
            f"周期：{period}",
            "",
            f"进场参考价：{price('entry_reference')}",
            f"实际成交均价：{price('entry_fill')}",
            f"成交数量：{quantity_text}",
            f"止盈触发价：{trigger('target')}",
            f"止损触发价：{trigger('stop')}",
            ("触发依据：止盈按最新成交价，止损按标记价"
             if details.get("target_working_type") == "CONTRACT_PRICE" else "触发依据：止盈止损均按标记价"),
            f"保护单：{protection_status}",
            "",
            f"开仓保证金设置：{usdt('margin')}",
            f"杠杆：{leverage_text}",
            f"开仓后账户资金总额：{usdt('account_equity')}",
            f"成交时间：{stamp('entry_time_ms')}",
        ))
    else:
        lines.extend((
            "",
            f"开仓均价：{price('entry_fill')}",
            f"平仓均价：{price('exit_fill')}",
            f"平仓数量：{quantity_text}",
        ))
        fees_pending = details.get("fee_complete") is False
        funding_pending = details.get("funding_unallocated")
        if fees_pending:
            pending = "手续费待核算、资金费待核算" if funding_pending else "手续费待核算"
            lines.append(f"本单净盈亏：{pending}")
        elif funding_pending:
            if details.get("pnl_before_funding") is not None:
                lines.append(f"扣费后盈亏（未含资金费）：{usdt('pnl_before_funding', signed=True)}")
            lines.append("本单净盈亏：资金费待核算")
        else:
            lines.append(f"本单净盈亏：{usdt('net_pnl', '无法完整核算', signed=True)}")
            if details.get("net_pnl") is not None and details.get("funding_source") == "rate":
                lines.append("资金费按结算费率核算")
        lines.extend((
            f"平仓后账户资金总额：{usdt('account_equity')}",
            "",
            f"开仓时间：{stamp('entry_time_ms')}",
            f"平仓时间：{stamp('exit_time_ms')}",
        ))
    return "\n".join(lines)


LIVE_ALERTS = {
    "rejected": ("🟡", "开仓被拒", "查看拒单原因，核对任务设置和账户风控。"),
    "order_uncertain": ("🟠", "开仓委托结果待核对", "到币安核对原委托、成交记录和仓位。"),
    "blocked": ("🟠", "任务待核对", "按提示核对任务配置、币安仓位或委托。"),
    "protection_failed": ("🔴", "保护单异常", "到币安核对仓位和止盈止损委托。"),
    "protection_missing": ("🔴", "保护单异常", "到币安核对仓位和止盈止损委托。"),
    "close_uncertain": ("🔴", "平仓委托异常", "到币安核对原平仓委托和当前仓位。"),
    "close_failed": ("🔴", "平仓委托异常", "到币安核对仓位和现有委托，再决定是否重试。"),
    "residual": ("🔴", "平仓后仍有剩余仓位", "到币安核对剩余仓位和止盈止损委托。"),
    "emergency_close": ("🔴", "应急平仓委托异常", "到币安核对剩余仓位和止盈止损委托。"),
    "connection": ("🔴", "交易连接异常", "到币安核对仓位和止盈止损委托。"),
    "connection_recovered": ("✅", "交易连接已恢复并完成对账", None),
    "wecom_test": ("✅", "企微机器人已连通", None),
}

CONNECTION_ALERTS = {
    "warning": ("🟠", "交易连接异常", "程序正在重试，请关注恢复通知。"),
    "critical": ("🔴", "交易连接异常", "请立即到币安核对成交、持仓和止盈止损委托。"),
    "recovered": ("🟢", "交易连接已恢复并完成对账", None),
}


def live_event_message(environment, event_type, message, time_ms, task, details):
    severity = details.get("severity") if event_type == "connection" else None
    connection_alert = CONNECTION_ALERTS.get(severity)
    if event_type == "connection" and not connection_alert and message.startswith("交易连接已恢复"):
        event_type = "connection_recovered"
    elif event_type == "residual" and message.startswith("应急平仓委托异常"):
        event_type = "emergency_close"
    icon, title, action = connection_alert or LIVE_ALERTS.get(event_type, ("🟠", "执行事件待核对", None))
    if event_type == "rejected" and "（代码 -4411）" in message:
        action = "请在对应币安账户核对 TradFi-Perps 协议。本轮信号已结束，不会补单。"
    is_notice = icon in ("✅", "🟢")
    category = "通知" if is_notice else "告警"
    lines = [f"{icon} 实盘交易{category} · {title}", "", f"环境：{live_environment_name(environment)}"]
    symbol = task.get("symbol")
    if task:
        name = " ".join(task["name"].splitlines())
        lines.extend((f"任务：{name}", f"品种：{symbol}"))
    side = {"long": "🟢 多单", "short": "🔴 空单"}.get(details.get("side"))
    if side:
        lines.append(f"方向：{side}")
    lines.append("")
    if event_type == "residual" and details.get("quantity") is not None:
        quantity = _price(details["quantity"], grouped=True)
        asset = f" {symbol.removesuffix('USDT')}" if symbol else ""
        lines.append(f"剩余仓位：{quantity}{asset}")
    if connection_alert:
        seconds = details.get("elapsed_seconds")
        if type(seconds) is int and seconds >= 0:
            lines.append(f"异常持续时间：{seconds} 秒")
        if details.get("risk_reason"):
            label = "异常期间" if is_notice else "最近核对情况"
            risk = " ".join(str(details["risk_reason"]).splitlines())[:120]
            lines.append(f"{label}：{risk}")
    elif message and message != title and not message.startswith(title + "，请"):
        summary = " ".join(message.splitlines())[:140]
        label = "原因" if event_type == "rejected" else "情况"
        lines.append(f"{label}：{summary}")
    if details.get("detail"):
        reason = " ".join(str(details["detail"]).splitlines())[:180]
        lines.append(f"原因：{reason}")
    if action:
        lines.append(f"处理建议：{action}")
    stamp = datetime.fromtimestamp(time_ms / 1000, BEIJING)
    lines.append(f"{category}时间：{stamp:%Y-%m-%d %H:%M:%S}")
    return "\n".join(lines)
