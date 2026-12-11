"""Check the Binance account using signed read-only requests."""

import argparse
from decimal import Decimal, DecimalException
from getpass import getpass, GetPassWarning
import sys
import warnings

from .binance_execution import BinanceExecution, ExchangeError


MARGIN_MODES = {"isolated": ("ISOLATED", "逐仓"), "cross": ("CROSSED", "全仓")}


def check_account(exchange, symbol, *, side=None, margin_mode="isolated", auto_add_margin=False):
    if not isinstance(margin_mode, str) or margin_mode not in MARGIN_MODES:
        raise ValueError("保证金模式请选择逐仓或全仓")
    if type(auto_add_margin) is not bool:
        raise ValueError("自动追加保证金须为开启或关闭")
    if margin_mode == "cross" and auto_add_margin:
        raise ValueError("自动追加保证金只适用于逐仓")
    expected_mode, margin_label = MARGIN_MODES[margin_mode]
    contract = exchange.filters(symbol)
    if (contract["status"], contract["marginAsset"], contract["contractType"]) != ("TRADING", "USDT", "PERPETUAL"):
        raise ValueError("请选择正在交易的 USDT 永续合约")

    account = exchange.account()
    dual = exchange.position_mode()
    if side is not None and (not dual or side not in ("long", "short")):
        raise ValueError("指定多头或空头方向前，账户须使用双向持仓")
    config = exchange.symbol_config(symbol)
    orders = exchange.open_orders(symbol)
    conditions = exchange.open_algos(symbol)
    positions = [row for row in account["positions"] if row["symbol"] == symbol]

    mode = "双向持仓" if dual else "单向持仓"
    checks = {
        f"持仓模式（{mode}）": True,
        margin_label: config["marginType"] == expected_mode,
    }
    if margin_mode == "cross":
        cross_fields = ("availableBalance", "totalCrossWalletBalance", "totalCrossUnPnl", "totalMaintMargin")
        fields_complete = all(
            account.get(field) is not None and Decimal(account[field]).is_finite() for field in cross_fields
        )
        checks["全仓账户保证金数据可核对"] = fields_complete and Decimal(account["totalMaintMargin"]) >= 0
        available = Decimal(account.get("availableBalance") or "0")
        checks["全仓账户有可用保证金"] = available.is_finite() and available > 0
    else:
        assets = {row["asset"]: row for row in account["assets"]}
        auto_add_label = "开启自动追加保证金" if auto_add_margin else "关闭自动追加保证金"
        checks[auto_add_label] = str(config.get("isAutoAddMargin")).lower() == str(auto_add_margin).lower()
        checks["有可用 USDT 保证金"] = Decimal(assets.get("USDT", {}).get("availableBalance", "0")) > 0
    if dual:
        pending = orders + conditions
        if any(row.get("positionSide") not in ("LONG", "SHORT") for row in positions + pending):
            raise ExchangeError("币安未返回有效的多空持仓方向")
        for leg, label in (("LONG", "多头方向"), ("SHORT", "空头方向")):
            if side is not None and side.upper() != leg:
                continue
            checks[f"{label}无持仓"] = not any(
                row["positionSide"] == leg and Decimal(row["positionAmt"]) != 0 for row in positions
            )
            checks[f"{label}无挂单（含条件单）"] = not any(row["positionSide"] == leg for row in pending)
    else:
        checks["合约无持仓"] = not any(Decimal(row["positionAmt"]) != 0 for row in positions)
        checks["合约无挂单（含条件单）"] = not orders and not conditions
    return checks, int(config["leverage"])


def main():
    parser = argparse.ArgumentParser(description="只读核对币安 U 本位账户和指定合约配置")
    parser.add_argument("--environment", required=True, choices=("demo", "production"))
    parser.add_argument("--symbol", default="ETHUSDT")
    parser.add_argument("--side", choices=("long", "short"), help="只核对双向持仓账户的指定方向")
    parser.add_argument("--margin-mode", choices=MARGIN_MODES, default="isolated",
                        help="按任务配置核对保证金模式，默认逐仓")
    parser.add_argument("--auto-add-margin", action="store_true", help="核对逐仓已开启自动追加保证金，默认核对关闭")
    args = parser.parse_args()
    if args.margin_mode == "cross" and args.auto_add_margin:
        parser.error("自动追加保证金只适用于逐仓")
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
        checks, leverage = check_account(BinanceExecution(key, secret, args.environment), symbol,
                                         side=args.side, margin_mode=args.margin_mode,
                                         auto_add_margin=args.auto_add_margin)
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
