"""Check the Binance account using signed read-only requests."""

import argparse
from decimal import Decimal, DecimalException
from getpass import getpass, GetPassWarning
import sys
import warnings

from .binance_execution import BinanceExecution, ExchangeError


def check_account(exchange, symbol):
    contract = exchange.filters(symbol)
    if (contract["status"], contract["marginAsset"], contract["contractType"]) != ("TRADING", "USDT", "PERPETUAL"):
        raise ValueError("请选择正在交易的 USDT 永续合约")

    account = exchange.account()
    dual = exchange.position_mode()
    config = exchange.symbol_config(symbol)
    orders = exchange.open_orders(symbol)
    conditions = exchange.open_algos(symbol)
    position_open = any(row["symbol"] == symbol and Decimal(row["positionAmt"]) != 0
                        for row in account["positions"])
    assets = {row["asset"]: row for row in account["assets"]}
    has_margin = Decimal(assets.get("USDT", {}).get("availableBalance", "0")) > 0

    checks = {
        "单向持仓": not dual,
        "逐仓": config["marginType"] == "ISOLATED",
        "关闭自动追加保证金": str(config["isAutoAddMargin"]).lower() == "false",
        "合约无持仓": not position_open,
        "合约无挂单（含条件单）": not orders and not conditions,
        "有可用 USDT 保证金": has_margin,
    }
    return checks, int(config["leverage"])


def main():
    parser = argparse.ArgumentParser(description="只读核对币安 U 本位账户和指定合约配置")
    parser.add_argument("--environment", required=True, choices=("demo", "production"))
    parser.add_argument("--symbol", default="ETHUSDT")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.exit(2, "请在交互式终端运行，以便隐藏输入的 API 凭据。\n")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            key = getpass("API Key（输入隐藏） ").strip()
            secret = getpass("API Secret（输入隐藏） ").strip()
    except (GetPassWarning, EOFError, KeyboardInterrupt):
        parser.exit(2, "\n已停止读取 API 凭据。\n")

    symbol = args.symbol.upper()
    try:
        checks, leverage = check_account(BinanceExecution(key, secret, args.environment), symbol)
    except (ExchangeError, ValueError) as exc:
        parser.exit(2, f"只读核对失败：{exc}\n")
    except (KeyError, TypeError, DecimalException):
        parser.exit(2, "币安响应缺少可核对的账户或合约信息。\n")
    print(f"{args.environment} / {symbol} 签名读取成功")
    for label, passed in checks.items():
        print(f"{'通过' if passed else '待处理'}  {label}")
    print(f"币安当前杠杆 {leverage} 倍")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
