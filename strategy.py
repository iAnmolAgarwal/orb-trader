"""ORB + VWAP + RSI strategy: indicator primitives, signal types, and the
per-instrument state machine.

Native Wilder RSI lives here (not pandas-ta): the published pandas-ta build
needs numpy<2 (no wheels for this Python) and its EWM-form RSI does not match
a classic SMA-seeded Wilder computation in the seed region. The incremental
implementation below is validated against a hand-computed reference in
tests/test_indicators.py and is seedable from a previous session's candles
(spec §7.3 warmup).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

logger = logging.getLogger("orb.strategy")


class WilderRSI:
    """Incremental Wilder RSI.

    Classic Wilder smoothing, made explicit:
      gain_i = max(close_i - close_{i-1}, 0); loss_i = max(-(change), 0)
      seed (after `length` changes): avg = simple mean of the first `length`
      then: avg_i = (avg_{i-1} * (length-1) + x_i) / length
      RSI  = 100 - 100 / (1 + avg_gain / avg_loss)

    value is None until length+1 closes have been seen. A perfectly flat
    seed window (avg_gain == avg_loss == 0) reads as neutral 50.0; avg_loss
    of 0 with gains reads 100.0 (standard convention).
    """

    def __init__(self, length: int = 14) -> None:
        if length < 2:
            raise ValueError("RSI length must be >= 2")
        self.length = length
        self._prev_close: float | None = None
        self._avg_gain: float | None = None
        self._avg_loss: float | None = None
        self._seed_gains: list[float] = []
        self._seed_losses: list[float] = []
        self._value: float | None = None

    def update(self, close: float) -> float | None:
        if self._prev_close is None:
            self._prev_close = close
            return None
        change = close - self._prev_close
        self._prev_close = close
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        if self._avg_gain is None:
            self._seed_gains.append(gain)
            self._seed_losses.append(loss)
            if len(self._seed_gains) < self.length:
                return None
            self._avg_gain = sum(self._seed_gains) / self.length
            self._avg_loss = sum(self._seed_losses) / self.length
        else:
            self._avg_gain = (self._avg_gain * (self.length - 1) + gain) / self.length
            self._avg_loss = (self._avg_loss * (self.length - 1) + loss) / self.length
        if self._avg_loss == 0.0:
            self._value = 100.0 if self._avg_gain > 0.0 else 50.0
        else:
            rs = self._avg_gain / self._avg_loss
            self._value = 100.0 - 100.0 / (1.0 + rs)
        return self._value

    def seed(self, closes: Iterable[float]) -> None:
        """Warm up from historical closes (previous session's 5m candles)."""
        for c in closes:
            self.update(c)

    @property
    def value(self) -> float | None:
        return self._value

    @property
    def ready(self) -> bool:
        return self._value is not None


@dataclass(frozen=True)
class Signal:
    """A fully-specified trade intent emitted by the strategy. Prices are in
    the SIGNAL instrument's terms (the equity itself, or the index FUTURES
    contract for index strategies); execution_* describe what actually gets
    traded (same instrument for equities; nearest-expiry ATM option for
    indices)."""
    side: str                    # "LONG" | "SHORT"
    kind: str                    # "EQUITY" | "INDEX_OPTION"
    signal_token: int
    signal_symbol: str
    entry_ref: float             # signal-candle close that triggered entry
    stop_loss: float             # initial SL level on the signal instrument
    target: float                # 2R target on the signal instrument
    r_value: float               # |entry_ref - stop_loss|
    # execution instrument (== signal instrument for equities)
    execution_symbol: str = ""
    execution_exchange: str = "NSE"
    execution_token: int = 0
    lot_size: int = 1
    tick_size: float = 0.05
    option_premium_est: float = 0.0   # ATM option LTP at signal time
    underlying: str = ""
"""
(The Strategy state machine is appended below in the build's strategy step.)
"""
