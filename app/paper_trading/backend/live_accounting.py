"""Attribute USD-M funding to closed positions without changing the account ledger."""
from collections import defaultdict
from decimal import Decimal, DecimalException
import json
import logging

from .binance_execution import ExchangeError


LOGGER = logging.getLogger(__name__)
SIDES = ("LONG", "SHORT")
UNIT = Decimal("0.00000001")
CLOCK_MARGIN_MS = 1000


def _number(raw):
    value = Decimal(str(raw))
    if not value.is_finite():
        raise ValueError("无效金额")
    return value


def _sum(rows, key):
    return sum((_number(row[key]) for row in rows), Decimal(0))


def trade_fills(trade, rows):
    """Only match closes after the first fill of this entry, on the same leg."""
    leg = trade.get("position_side", "BOTH")
    direction = "BUY" if trade["side"] == "long" else "SELL"
    same_leg = [r for r in rows if r.get("positionSide", "BOTH") == leg]
    entries = [r for r in same_leg if str(r["orderId"]) == str(trade["entry_order_id"])
               and r["side"] == direction]
    if not entries:
        return [], []
    first = min(int(r["time"]) for r in entries)
    exits = [r for r in same_leg if int(r["time"]) >= first and r["side"] != direction]
    return entries, exits


def _snapshot(exchange, symbol):
    positions = exchange.positions(symbol)
    if not isinstance(positions, dict) or set(positions) - set(SIDES):
        raise ValueError("双向持仓快照不完整")
    return {side: (_number(row["positionAmt"]), row.get("updateTime"))
            for side, row in positions.items()}


def _settlement_positions(exchange, symbol, trade, stamps):
    """Undo *all* symbol fills from a stable exchange snapshot, including manual trades."""
    leg = trade["position_side"]
    start = min(trade["entry_time_ms"], trade["signal_time_ms"])
    end = trade["exit_time_ms"]
    before = _snapshot(exchange, symbol)
    fills = exchange.trades(symbol, max(0, start - 1))
    if before != _snapshot(exchange, symbol):
        raise ValueError("核算期间仓位发生变化")
    quantities = {s: before.get(s, (Decimal(0),))[0] for s in SIDES}
    changes = []
    seen = set()
    entered = Decimal(0)
    for row in fills:
        side, action, qty = row["positionSide"], row["side"], _number(row["qty"])
        if (row.get("symbol", symbol) != symbol or side not in SIDES
                or action not in ("BUY", "SELL") or qty <= 0):
            raise ValueError("成交方向或数量无效")
        if row.get("id") is not None:
            if row["id"] in seen:
                raise ValueError("成交重复")
            seen.add(row["id"])
        stamp = int(row["time"])
        if side == leg and str(row["orderId"]) == str(trade["entry_order_id"]):
            entered += qty
        changes.append((stamp, side, qty if action == "BUY" else -qty, row["orderId"]))
    if entered != _number(trade["exact_quantity"]):
        raise ValueError("开仓数量未核平")
    # There must be no other exposure on this leg before entry or just after exit.
    # The opposite leg may predate this trade and may already have been closed.
    changes.sort(key=lambda change: change[0])

    def rewind(until):
        while changes and changes[-1][0] > until:
            stamp, side, delta, order_id = changes.pop()
            if (side == leg and stamp <= end and (delta > 0) == (leg == "LONG")
                    and str(order_id) != str(trade["entry_order_id"])):
                raise ValueError("同向存在其他开仓成交")
            quantities[side] -= delta
            if quantities["LONG"] < 0 or quantities["SHORT"] > 0:
                raise ValueError("历史持仓方向不一致")

    rewind(end)
    if quantities[leg]:
        raise ValueError("平仓后仍有同向仓位")
    result = {}
    for stamp in sorted(stamps, reverse=True):
        if any(abs(stamp - ts) <= CLOCK_MARGIN_MS for ts, *_ in changes):
            raise ValueError("成交与资金费结算时间重叠")
        rewind(stamp)
        if not quantities[leg] or abs(quantities[leg]) > entered:
            raise ValueError("结算仓位与交易不符")
        result[stamp] = quantities.copy()
    rewind(-1)
    if quantities[leg]:
        raise ValueError("开仓前存在同向仓位")
    return result


def _dual_amount(leg, amounts, rows, rate):
    # Fees paid are negative. Reconcile both sides to the posted account amount,
    # allowing only the rounding of the two USDT amounts at eight decimal places.
    unit_fee = -_number(rate["markPrice"]) * _number(rate["fundingRate"])
    expected = {s: (amounts[s] * unit_fee).quantize(UNIT) for s in SIDES}
    total = _sum(rows, "income")
    if abs(total - sum(expected.values())) > UNIT * 2:
        raise ValueError("资金费率推算与币安流水不符")
    if len(rows) == 1:
        # A net posting lacks a side. Use the same deterministic residual for
        # both trade reports so the two amounts always add to the actual ledger.
        return expected["LONG"] if leg == "LONG" else total - expected["LONG"]
    if len(rows) != 2:
        raise ValueError("结算明细数量异常")
    for long_row, short_row in (rows, rows[::-1]):
        pair = {"LONG": long_row, "SHORT": short_row}
        if all((pair[s].get("positionSide") not in SIDES or pair[s]["positionSide"] == s)
               and abs(_number(pair[s]["income"]) - expected[s]) <= UNIT for s in SIDES):
            return _number(pair[leg]["income"])
    raise ValueError("无法确认两笔资金费归属")


def _funding(exchange, symbol, trade, rows):
    if any(row.get("asset") != "USDT" for row in rows):
        raise ValueError("资金费币种无法换算")
    identifiers = [str(r["tranId"]) for r in rows if r.get("tranId") is not None]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("资金费流水重复")
    leg = trade.get("position_side", "BOTH")
    if leg == "BOTH" or not rows:
        return _sum(rows, "income"), "ledger"
    if leg not in SIDES:
        raise ValueError("未知持仓方向")
    groups = defaultdict(list)
    # Binance may stamp the two postings for one settlement a few ms apart.
    stamp = None
    for row in sorted(rows, key=lambda r: int(r["time"])):
        if stamp is None or int(row["time"]) - stamp > CLOCK_MARGIN_MS:
            stamp = int(row["time"])
        groups[stamp].append(row)
    unknown = [ts for ts, group in groups.items() if any(r.get("positionSide") not in SIDES for r in group)]
    exposures = _settlement_positions(exchange, symbol, trade, unknown) if unknown else {}
    dual = [ts for ts, positions in exposures.items() if all(positions.values())]
    rates = []
    if dual:
        rates = exchange.funding_rates(symbol, max(0, min(dual) - CLOCK_MARGIN_MS), max(dual) + CLOCK_MARGIN_MS)
    total = Decimal(0)
    for ts, group in groups.items():
        if ts not in exposures:
            total += _sum([row for row in group if row["positionSide"] == leg], "income")
        elif ts not in dual:
            if len(group) != 1 or any(r.get("positionSide") in SIDES and r["positionSide"] != leg for r in group):
                raise ValueError("资金费方向与结算仓位不符")
            total += _sum(group, "income")
        else:
            matches = [r for r in rates if abs(r["fundingTime"] - ts) <= CLOCK_MARGIN_MS]
            if len(matches) != 1:
                raise ValueError("未核实结算费率")
            total += _dual_amount(leg, exposures[ts], group, matches[0])
    return total, "rate" if dual else "ledger"


def close_amounts(exchange, symbol, trade, entries, exits, income):
    """Compute one closed trade. Uncertain funding never blocks recording a close."""
    start = min(int(row["time"]) for row in entries)
    rows = [r for r in income if r.get("symbol") == symbol and r["incomeType"] == "FUNDING_FEE"
            and start <= int(r["time"]) <= trade["exit_time_ms"]]
    gross = _sum(exits, "realizedPnl")
    fee_complete = all(r.get("commissionAsset") == "USDT" for r in entries + exits)
    entry_fee, exit_fee = _sum(entries, "commission"), _sum(exits, "commission")
    subtotal = gross - entry_fee - exit_fee if fee_complete else None
    try:
        if not rows and trade.get("funding_unallocated"):
            raise ValueError("已知资金费流水缺失")
        if not rows and start // 3_600_000 != trade["exit_time_ms"] // 3_600_000:
            rates = exchange.funding_rates(symbol, start, trade["exit_time_ms"])
            if any(_number(r["fundingRate"]) for r in rates):
                raise ValueError("已跨非零费率结算点，资金费流水尚未核实")
        funding, source = _funding(exchange, symbol, trade, rows)
    except (ExchangeError, ValueError, KeyError, TypeError, DecimalException) as exc:
        LOGGER.warning("%s funding allocation pending (%s)", symbol, type(exc).__name__)
        funding, source = None, "pending"
    net = subtotal + funding if subtotal is not None and funding is not None else None
    return dict(gross_pnl=float(gross), fee_complete=fee_complete,
                entry_fee=float(entry_fee) if fee_complete else None,
                exit_fee=float(exit_fee) if fee_complete else None,
                funding=float(funding) if funding is not None else None, funding_source=source,
                funding_unallocated=funding is None,
                pnl_before_funding=float(subtotal) if subtotal is not None else None,
                net_pnl=float(net) if net is not None else None)


def apply_reconciliations(db, task):
    """Read all corrections, independent of the UI's most recent 150 log entries."""
    pending = {t["id"]: t for t in task["trades"] if t.get("funding_unallocated")}
    if not pending:
        return
    for row in db.execute("SELECT data FROM events WHERE task_id=? AND type='pnl_reconciled' ORDER BY id",
                          (task["id"],)):
        result = json.loads(row[0])
        trade = pending.get(result["trade_id"])
        if trade and trade["exit_time_ms"] == result["exit_time_ms"]:
            trade.update(result["amounts"])
