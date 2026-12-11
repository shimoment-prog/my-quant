"""Closed-candle double Keltner and DMI signals for Binance execution."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from math import isfinite
from typing import Optional

if __package__:
    from . import keltner_dmi
    from .engine import INTERVAL_MS, MAX_HISTORY, WARMUP_BARS, confirmed_chart, entry_levels, normalize_candle, validate_config
else:
    import keltner_dmi
    from engine import INTERVAL_MS, MAX_HISTORY, WARMUP_BARS, confirmed_chart, entry_levels, normalize_candle, validate_config


@dataclass(frozen=True)
class EntryIntent:
    side: str
    close_ms: int
    reference: float
    stop: float
    target: float
    di_gap: float
    adx: Optional[float]


class LiveSignals:
    """Persist indicator recursion and waiting setups independently of fills."""

    def __init__(self, source_config, tick_size, state=None):
        config = validate_config(source_config)
        strategy = config["strategy"]
        if (config["interval"] != "1h" or strategy["kind"] != "code"
                or strategy["id"] != keltner_dmi.STRATEGY_ID):
            raise ValueError("实盘首版支持 1 小时双肯特纳通道 + DMI 逆势策略")
        tick_size = float(tick_size)
        if not isfinite(tick_size) or tick_size <= 0:
            raise ValueError("实盘合约最小价格单位无效")
        self._tick = tick_size
        self._step = INTERVAL_MS[config["interval"]]
        self._params = strategy["params"]
        self._specs = keltner_dmi.chart_specs(self._params)
        signature = {"symbol": config["symbol"], "interval": config["interval"], "strategy": strategy}
        if state is not None and state.get("signature") != signature:
            raise ValueError("实盘信号状态与策略配置不匹配")
        self._state = deepcopy(state) if state is not None else {
            "signature": signature, "last_close_ms": None, "recursion": {}, "setup": None, "bars": [],
        }

    @property
    def last_close_ms(self):
        return self._state["last_close_ms"]

    @property
    def minimum_warmup_bars(self):
        return max(WARMUP_BARS, self._params["length"])

    def _advance(self, candle):
        values, recursion = keltner_dmi.calculate(self._state["recursion"], candle, self._params)
        bar = dict(candle, indicators=values)
        bars = self._state["bars"]
        bars.append(bar)
        del bars[:-MAX_HISTORY]
        self._state.update(recursion=recursion, last_close_ms=bar["close_time_ms"] + 1)
        return bar

    def bootstrap(self, candles, now_ms):
        """Preheat from consecutive confirmed candles without arming entries."""
        if self.last_close_ms is not None:
            raise ValueError("实盘信号已初始化")
        checked = [normalize_candle(candle, self._step) for candle in candles]
        if len(checked) < self.minimum_warmup_bars:
            raise ValueError(f"实盘信号至少需要 {self.minimum_warmup_bars} 根已收盘 K 线预热")
        previous_close = checked[0]["open_time_ms"]
        for candle in checked:
            if candle["open_time_ms"] != previous_close or candle["close_time_ms"] + 1 > now_ms:
                raise ValueError("用于实盘预热的 K 线存在缺口、重复或尚未收盘")
            previous_close = candle["close_time_ms"] + 1
        for candle in checked:
            self._advance(candle)

    def on_bar(self, candle, received_ms, allow_entries=True):
        """Advance a single confirmed candle and return its entry intent, if any."""
        if self.last_close_ms is None:
            raise ValueError("请先预热实盘信号")
        candle = normalize_candle(candle, self._step)
        if candle["close_time_ms"] + 1 > received_ms:
            raise ValueError("未收盘 K 线不能推进实盘策略")
        if candle["open_time_ms"] < self.last_close_ms:
            return None
        if candle["open_time_ms"] != self.last_close_ms:
            raise ValueError("实盘 K 线存在缺口，须先补齐")
        bar = self._advance(candle)
        if not allow_entries:
            self._state["setup"] = None
            return None
        setup, side, audit = keltner_dmi.evaluate_setup(self._state["setup"], bar, self._params)
        self._state["setup"] = setup
        if not side:
            return None
        reference = bar["close"]
        levels = entry_levels(side, reference, audit["trigger"]["extreme"], 1, self._tick)
        if levels is None:
            return None
        stop, target = levels
        return EntryIntent("long" if side == 1 else "short", self.last_close_ms, reference,
                           stop, target, audit["di_gap"], audit["adx"])

    def snapshot(self):
        return deepcopy(self._state)

    def chart(self):
        return confirmed_chart(self._specs, self._state["bars"])

    @staticmethod
    def saved_chart(checkpoint):
        if not checkpoint:
            return {"candles": [], "indicators": []}
        params = checkpoint["signature"]["strategy"]["params"]
        return confirmed_chart(keltner_dmi.chart_specs(params), checkpoint["bars"])
