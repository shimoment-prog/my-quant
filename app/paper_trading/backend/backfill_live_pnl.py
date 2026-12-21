"""Reconcile missing funding from read-only Binance history. Never submit an order."""
import argparse
from contextlib import closing
from decimal import Decimal, DecimalException
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from .binance_execution import BinanceExecution, ExchangeError
from .live_accounting import apply_reconciliations, close_amounts, trade_fills
from .live_credentials import CredentialVault


class _History(BinanceExecution):
    def _request(self, method, endpoint, *args, **kwargs):
        if method != "GET" or endpoint not in (
                "/fapi/v1/time", "/fapi/v1/userTrades", "/fapi/v3/positionRisk",
                "/fapi/v1/income", "/fapi/v1/fundingRate"):
            raise ValueError("仅允许查询成交、仓位和资金费")
        return super()._request(method, endpoint, *args, **kwargs)

    def funding(self, symbol, start, end):
        return self._history("/fapi/v1/income", {"symbol": symbol, "incomeType": "FUNDING_FEE"},
                             start, end_ms=end, weight=30)


def _verify(exchange, symbol, trade):
    start = min(trade["signal_time_ms"], trade["entry_time_ms"])
    end = trade["exit_time_ms"]
    rows = exchange.trades(symbol, max(0, start - 1), end)
    entries, exits = trade_fills(trade, rows)
    if (not entries or not exits or max(r["time"] for r in exits) != end
            or any(sum(Decimal(str(r["qty"])) for r in group) != Decimal(trade["exact_quantity"])
                   for group in (entries, exits))):
        raise ValueError("原成交无法复核")
    income = exchange.funding(symbol, min(r["time"] for r in entries), end)
    amounts = close_amounts(exchange, symbol, trade, entries, exits, income)
    if amounts["net_pnl"] is None or any(amounts[k] != trade[k] for k in ("gross_pnl", "entry_fee", "exit_fee")):
        raise ValueError("资金费归属不清或原盈亏与手续费不一致")
    return amounts


def _binding(db):
    row = db.execute("SELECT body FROM settings WHERE key='credential_id'").fetchone()
    return json.loads(row[0]) if row else None


def _append(db, task, trade, amounts, binding):
    # The running service owns jobs.body and can replace it at any moment. Keep
    # reconciliations in the same append-only journal as fills, with no delivery.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if _binding(db) != binding:
            raise ValueError("账户已变更")
        row = db.execute("SELECT body FROM jobs WHERE id=?", (task["id"],)).fetchone()
        if not row:
            return False
        current = json.loads(row[0])
        apply_reconciliations(db, current)
        if task["symbol"] != current["symbol"] or trade not in current["trades"]:
            return False
        data = {"trade_id": trade["id"], "exit_time_ms": trade["exit_time_ms"], "amounts": amounts}
        db.execute("INSERT INTO events(task_id,time_ms,type,message,data) VALUES (?,?,?,?,?)",
                   (task["id"], time.time_ns() // 1_000_000, "pnl_reconciled",
                    f"已核对历史资金费，净盈亏 {amounts['net_pnl']:+.8f} USDT",
                    json.dumps(data, allow_nan=False)))
    return True


def backfill(db, exchange, binding, apply=False):
    if not binding or _binding(db) != binding:
        raise ValueError("请核对工作台绑定的账户")
    unresolved = 0
    for (body,) in db.execute("SELECT body FROM jobs").fetchall():
        task = json.loads(body)
        apply_reconciliations(db, task)
        for trade in task["trades"]:
            if trade["status"] != "closed" or not trade.get("funding_unallocated") or trade.get("net_pnl") is not None:
                continue
            symbol = task["symbol"]
            try:
                amounts = _verify(exchange, symbol, trade)
                if apply and not _append(db, task, trade, amounts, binding):
                    print(symbol, "记录已变化，跳过")
                    continue
                print(symbol, "已补算" if apply else "预览", f"资金费 {amounts['funding']:+.8f}",
                      f"净盈亏 {amounts['net_pnl']:+.8f} USDT")
            except (ExchangeError, DecimalException, ValueError, KeyError, TypeError) as exc:
                print(symbol, "待核算", type(exc).__name__)
                unresolved += 1
    return unresolved


def main():
    parser = argparse.ArgumentParser(description="核实双向持仓的历史资金费，默认仅预览")
    parser.add_argument("--environment", choices=("demo", "production"), required=True)
    parser.add_argument("--runtime", type=Path, default=Path(__file__).resolve().parents[1] / "runtime")
    parser.add_argument("--apply", action="store_true", help="向工作台追加已核实的历史核算记录")
    args = parser.parse_args()
    path = (args.runtime / f"execution-{args.environment}.sqlite3").resolve()
    mode = "rw" if args.apply else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=2)) as db:
        credentials = CredentialVault(args.runtime).load(args.environment)
        if not credentials:
            parser.error("未找到工作台的凭据")
        marker = hashlib.sha256(credentials[0].encode()).hexdigest()
        missing = backfill(db, _History(*credentials, args.environment), marker, args.apply)
        return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
