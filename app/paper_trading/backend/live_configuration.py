"""Read, guard, apply and verify user-requested Binance demo settings."""
from decimal import Decimal, InvalidOperation
from time import monotonic

from .binance_execution import ExchangeError, ExchangeRequestCancelled
from .live_reads import wait_reads


class ConfigurationBlocked(ValueError):
    """No new entry until a user resolves the conflict or requests another sync."""


def _flat(rows, orders, algos):
    if not all(isinstance(data, list) for data in (rows, orders, algos)):
        raise ConfigurationBlocked("仓位或挂单数据不完整，未修改配置")
    if orders or algos:
        raise ConfigurationBlocked("存在普通挂单或条件单，未修改配置")
    try:
        amounts = [Decimal(str(row["positionAmt"])) for row in rows]
    except (KeyError, TypeError, InvalidOperation):
        raise ConfigurationBlocked("币安仓位数据不完整，未修改配置") from None
    if any(not amount.is_finite() or amount for amount in amounts):
        raise ConfigurationBlocked("存在持仓或数量无效，未修改配置")


def _guard(client, pool, symbol, allowed):
    if client.environment != "demo":
        raise ConfigurationBlocked("只允许同步合约测试账户")
    started = monotonic()
    if symbol:
        futures = [pool.submit(fn, symbol) for fn in (client.positions, client.open_orders, client.open_algos)]
    else:
        futures = [pool.submit(fn) for fn in (client.account_position_risk, client.account_open_orders,
                                               client.account_open_algos)]
    wait_reads(futures, timeout=5)
    positions, orders, algos = [f.result() for f in futures]
    if symbol:
        if not isinstance(positions, dict):
            raise ConfigurationBlocked("无法核验该合约双向仓位")
        positions = list(positions.values())
    _flat(positions, orders, algos)

    def admit():
        return monotonic() - started < 5 and allowed()

    if not admit():
        raise ConfigurationBlocked("核验数据已过期或任务已更改，未发送设置请求")
    return admit


def _apply(write, read, matches, label):
    # A timed-out POST can have succeeded. Never repeat it on a second host.
    error = None
    try:
        write()
    except ExchangeRequestCancelled:
        raise ConfigurationBlocked(label + "修改已取消，需重新核对") from None
    except ExchangeError as exc:
        error = exc
    try:
        actual = read()
    except ExchangeError:
        raise ConfigurationBlocked(label + "修改结果尚未确认，请重新核对，未重复提交") from None
    if not matches(actual):
        reason = " · " + str(error) if error else ""
        raise ConfigurationBlocked(label + "回读与目标不符，请核对币安测试账户" + reason)
    return actual


def sync_demo_contract(client, pool, symbol, margin, leverage, auto_add, allowed):
    if client.environment != "demo" or margin not in ("ISOLATED", "CROSSED"):
        raise ConfigurationBlocked("仅允许同步测试合约的有效保证金模式")
    if type(leverage) is not int or not 1 <= leverage <= 5:
        raise ConfigurationBlocked("测试任务杠杆须为 1 到 5 倍")
    if type(auto_add) is not bool or (auto_add and margin != "ISOLATED"):
        raise ConfigurationBlocked("自动追加保证金配置无效")

    def read():
        row = client.symbol_config(symbol)
        if (row.get("symbol") != symbol or row.get("marginType") not in ("ISOLATED", "CROSSED")
                or not str(row.get("leverage", "")).isdigit()):
            raise ConfigurationBlocked("合约配置响应无效，暂停同步")
        return row

    config = read()
    changes = []
    if config["marginType"] != margin:
        admit = _guard(client, pool, symbol, allowed)
        config = _apply(lambda: client.change_demo_margin(symbol, margin, before_send=admit), read,
                        lambda row: row["marginType"] == margin, "保证金模式")
        changes.append("margin_mode")
    if margin == "ISOLATED" and str(config.get("isAutoAddMargin")).lower() != str(auto_add).lower():
        raise ConfigurationBlocked("请在币安测试账户" + ("开启" if auto_add else "关闭") + "自动追加保证金后恢复")
    if int(config["leverage"]) != leverage:
        admit = _guard(client, pool, symbol, allowed)
        config = _apply(lambda: client.change_leverage(symbol, leverage, before_send=admit), read,
                        lambda row: int(row["leverage"]) == leverage and row["marginType"] == margin, "杠杆")
        changes.append("leverage")
    if margin == "ISOLATED" and str(config.get("isAutoAddMargin")).lower() != str(auto_add).lower():
        raise ConfigurationBlocked("逐仓自动追加保证金回读不一致，请核对")
    return config, changes


def sync_demo_mode(client, pool, hedge, allowed):
    if type(hedge) is not bool or client.environment != "demo":
        raise ConfigurationBlocked("持仓模式修改仅适用于合约测试账户")
    admit = _guard(client, pool, None, allowed)
    return _apply(lambda: client.change_demo_position_mode(hedge, before_send=admit),
                  client.position_mode, lambda mode: mode is hedge, "账户持仓模式")
