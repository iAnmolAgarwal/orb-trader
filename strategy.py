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

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from brokers.base import round_to_tick
from config import atomic_write_json, entries_allowed, in_orb_window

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


# ---------------------------------------------------------------------------
# Per-instrument ORB state machine
# ---------------------------------------------------------------------------
# AWAITING_OPEN → BUILDING_RANGE (09:15–09:30) → ARMED (orb locked)
#   → IN_POSITION → back to ARMED on close (per-side daily limits apply)
#   → DONE_DAY when both sides are exhausted or the ORB sanity filter skips
#     the instrument.
#
# Entries are evaluated ONLY on finalized 1-minute candle closes delivered by
# DataHandler.on_candle_close — a forming candle can never reach this code,
# which is the structural anti-lookahead guarantee the tests assert.


class _SideLedger:
    """Daily per-side accounting: one trade per side per instrument, plus an
    optional single re-entry after a stop-out (ALLOW_REENTRY)."""

    def __init__(self) -> None:
        self.taken = 0
        self.last_was_stop = False

    def allowed(self, allow_reentry: bool) -> bool:
        if self.taken == 0:
            return True
        return allow_reentry and self.taken == 1 and self.last_was_stop

    def to_dict(self) -> dict:
        return {"taken": self.taken, "last_was_stop": self.last_was_stop}

    @classmethod
    def from_dict(cls, d: dict) -> "_SideLedger":
        ledger = cls()
        ledger.taken = int(d.get("taken", 0))
        ledger.last_was_stop = bool(d.get("last_was_stop", False))
        return ledger


class TrackedInstrument:
    def __init__(self, token: int, symbol: str, kind: str, rsi_length: int,
                 underlying: str = "") -> None:
        self.token = token
        self.symbol = symbol
        self.kind = kind                  # "EQUITY" | "INDEX_OPTION"
        self.underlying = underlying      # index name when kind=INDEX_OPTION
        self.state = "AWAITING_OPEN"
        self.rsi = WilderRSI(rsi_length)
        self.rsi_suppressed = False       # historical warmup unavailable
        self._rsi_suppression_logged = False
        self.orb_high: float | None = None
        self.orb_low: float | None = None
        self.orb_avg_volume: float = 0.0   # mean 1m volume over the ORB window
        self.in_position = False
        self.sides = {"LONG": _SideLedger(), "SHORT": _SideLedger()}

    def done_for_day(self) -> bool:
        return self.state == "DONE_DAY"


class Strategy:
    """Exact rules, no discretion (spec §7):

    LONG : close > orb_high AND close > session VWAP AND RSI14(5m) < 70
    SHORT: close < orb_low  AND close < session VWAP AND RSI14(5m) > 30
    plus: no open position in the instrument, per-side daily limits, entries
    only on finalized 1m closes whose evaluation instant is inside
    [09:30:00, 14:45:00).

    Stops: opposite ORB boundary capped at MAX_SL_PCT (the cap IS the SL when
    it binds). Target: entry ± TARGET_R x R. For index instruments all levels
    live on the FUTURES chart; execution is the nearest-expiry ATM option.

    RSI warmup (spec §7.3): seed_rsi() with the previous session's 5m closes
    when historical data exists; otherwise mark_rsi_unavailable() SUPPRESSES
    the RSI filter (logged loudly) until enough live 5m bars accumulate.
    An RSI that is merely not-ready (no warmup, not marked) blocks entries —
    being conservative is the default.
    """

    def __init__(self, settings, data_handler, instrument_store,
                 signal_sink: Callable[[Signal, datetime], object | None],
                 ltp_lookup: Callable[[int], float | None] | None = None,
                 today: date | None = None,
                 state_dir: Path | None = None) -> None:
        self.settings = settings
        self.dh = data_handler
        self.store = instrument_store
        self.sink = signal_sink
        self.ltp_lookup = ltp_lookup or (lambda token: None)
        self.today = today
        # state_dir=None disables ledger persistence (unit-test mode);
        # build_engine always passes a real directory (REVIEW N2)
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self._tracked: dict[int, TrackedInstrument] = {}
        # token -> sides restored from disk or marked by reconciliation
        # before the instrument is tracked; applied in track_*()
        self._pending_sides: dict[int, dict[str, _SideLedger]] = {}
        self._load_ledgers()

    # -- wiring ---------------------------------------------------------------

    def track_equity(self, meta) -> TrackedInstrument:
        t = TrackedInstrument(meta.token, meta.symbol, "EQUITY",
                              self.settings.rsi_length)
        self._restore_sides(t)
        self._tracked[meta.token] = t
        return t

    def track_index_future(self, underlying: str, fut_meta) -> TrackedInstrument:
        """Signal instrument = current-month futures; execution = ATM option."""
        t = TrackedInstrument(fut_meta.token, fut_meta.symbol, "INDEX_OPTION",
                              self.settings.rsi_length, underlying=underlying)
        self._restore_sides(t)
        self._tracked[fut_meta.token] = t
        return t

    def _restore_sides(self, t: TrackedInstrument) -> None:
        saved = self._pending_sides.pop(t.token, None)
        if saved:
            t.sides.update(saved)
            logger.info("%s: per-side ledger restored: %s", t.symbol,
                        {s: led.to_dict() for s, led in t.sides.items()})

    def tracked_tokens(self) -> list[int]:
        return list(self._tracked)

    def seed_rsi(self, token: int, closes: list[float]) -> None:
        t = self._tracked[token]
        t.rsi.seed(closes)
        logger.info("%s: RSI seeded from %d historical 5m closes (ready=%s)",
                    t.symbol, len(closes), t.rsi.ready)

    def mark_rsi_unavailable(self, token: int) -> None:
        t = self._tracked[token]
        t.rsi_suppressed = True
        logger.warning("%s: NO historical candles for RSI warmup — the RSI "
                       "filter is SUPPRESSED until ~%d live 5m bars accumulate",
                       t.symbol, self.settings.rsi_length + 1)

    # -- trade lifecycle feedback ----------------------------------------------

    def on_trade_closed(self, signal_token: int, side: str, exit_reason: str) -> None:
        # a close for a not-yet-tracked token (adopted trade finalized during
        # reconciliation) is ignored: the side stays marked taken with
        # last_was_stop=False — re-entry stays blocked, the conservative default
        t = self._tracked.get(signal_token)
        if t is None:
            return
        t.in_position = False
        ledger = t.sides.get(side)
        if ledger is None:
            return
        if exit_reason == "ABORTED":
            # the entry never filled: the attempt doesn't count against limits
            ledger.taken = max(0, ledger.taken - 1)
        else:
            ledger.last_was_stop = exit_reason in ("SL_HIT", "CATASTROPHE")
        self._persist_ledgers()
        self._refresh_done_state(t)

    def mark_side_taken(self, signal_token: int, side: str) -> None:
        """Reconciliation hook (REVIEW N2): a restored/adopted trade proves this
        instrument+side already traded today. Conservative floor — never
        decrements a count and never grants a re-entry — so a missing or
        corrupt ledger file can only block entries, not permit duplicates."""
        sides = (self._tracked[signal_token].sides
                 if signal_token in self._tracked
                 else self._pending_sides.setdefault(
                     signal_token, {"LONG": _SideLedger(), "SHORT": _SideLedger()}))
        ledger = sides.get(side)
        if ledger is None or ledger.taken > 0:
            return
        ledger.taken = 1
        self._persist_ledgers()

    def _refresh_done_state(self, t: TrackedInstrument) -> None:
        if t.state == "DONE_DAY" or t.in_position:
            return
        allow = self.settings.allow_reentry
        if not t.sides["LONG"].allowed(allow) and not t.sides["SHORT"].allowed(allow):
            t.state = "DONE_DAY"
            logger.info("%s: both sides exhausted — done for the day", t.symbol)
        elif t.orb_high is not None:
            t.state = "ARMED"

    # -- candle events -----------------------------------------------------------

    def on_candle_close(self, token: int, candle, timeframe: str) -> None:
        t = self._tracked.get(token)
        if t is None:
            return
        if timeframe == "5m":
            t.rsi.update(candle.close)
            if t.rsi_suppressed and t.rsi.ready and not t._rsi_suppression_logged:
                t._rsi_suppression_logged = True
                logger.info("%s: RSI warmed up from live bars — filter active "
                            "again", t.symbol)
            return
        if timeframe != "1m" or t.done_for_day():
            return

        if t.state in ("AWAITING_OPEN", "BUILDING_RANGE"):
            if self.dh.orb_locked(token):
                self._lock_range(t, candle)
            elif in_orb_window(candle.start):
                t.state = "BUILDING_RANGE"
        if t.state == "ARMED" and not t.in_position:
            self._evaluate_entry(t, candle)

    def _lock_range(self, t: TrackedInstrument, candle) -> None:
        orb = self.dh.get_opening_range(t.token)
        if orb is None:
            t.state = "DONE_DAY"
            logger.warning("%s: no opening range available — skipping today",
                           t.symbol)
            return
        ref = candle.close
        pct = orb.range_pct(ref)
        if pct < self.settings.orb_min_range_pct:
            t.state = "DONE_DAY"
            logger.info("%s: ORB range %.3f%% below minimum (%.3f%%) — noise, "
                        "skipping", t.symbol, pct * 100,
                        self.settings.orb_min_range_pct * 100)
            return
        if pct > self.settings.orb_max_range_pct:
            t.state = "DONE_DAY"
            logger.info("%s: ORB range %.3f%% above maximum (%.3f%%) — gap "
                        "chaos, skipping", t.symbol, pct * 100,
                        self.settings.orb_max_range_pct * 100)
            return
        t.orb_high, t.orb_low = orb.high, orb.low
        t.orb_avg_volume = orb.avg_volume
        t.state = "ARMED"
        logger.info("%s: ORB locked %.2f / %.2f (%.2f%% of price)",
                    t.symbol, orb.high, orb.low, pct * 100)

    # -- entry evaluation ---------------------------------------------------------

    def _evaluate_entry(self, t: TrackedInstrument, candle) -> None:
        if candle.synthetic:
            # a feed gap synthesizes zero-volume candles that repeat the last
            # real close; entering on one opens a position at a stale price
            # with no fresh tick confirmation. Entries require a real candle
            # (trailing is guarded the same way — REVIEW hunt #5).
            return
        eval_time = candle.close_time
        if not entries_allowed(eval_time):
            return
        close = candle.close
        vwap = self.dh.get_vwap(t.token)
        if vwap is None:
            return  # no traded volume yet — VWAP filter cannot pass
        rsi = t.rsi.value

        side: str | None = None
        if close > t.orb_high and close > vwap and self._rsi_ok(t, rsi, "LONG"):
            side = "LONG"
        elif close < t.orb_low and close < vwap and self._rsi_ok(t, rsi, "SHORT"):
            side = "SHORT"
        if side is None or not t.sides[side].allowed(self.settings.allow_reentry):
            return

        reject = self._quality_reject(t, side, candle, close)
        if reject is not None:
            # logged so a filtered breakout is auditable (like a risk rejection)
            logger.info("FILTERED %s %s @ %.2f — %s", side, t.symbol, close, reject)
            return

        signal = self._build_signal(t, side, close)
        if signal is None:
            return
        # breakout margin beyond the broken ORB boundary (positive = through it)
        margin = (close - t.orb_high) if side == "LONG" else (t.orb_low - close)
        # log the breakout BAR's OHLCV + margin so signal quality (volume
        # conviction, wick rejection, margin) is auditable post-hoc (SIGNAL-2)
        logger.info("SIGNAL %s %s @ %.2f (orb %.2f/%.2f vwap %.2f rsi %s | "
                    "bar O%.2f H%.2f L%.2f V%d | margin %+.2f %+.3f%%)",
                    side, t.symbol, close, t.orb_high, t.orb_low, vwap,
                    f"{rsi:.1f}" if rsi is not None else "suppressed",
                    candle.open, candle.high, candle.low, candle.volume,
                    margin, margin / close * 100)
        accepted = self.sink(signal, eval_time)
        if accepted is not None:
            t.in_position = True
            t.state = "IN_POSITION"
            t.sides[side].taken += 1
            self._persist_ledgers()

    def _quality_reject(self, t: TrackedInstrument, side: str, candle,
                        close: float) -> str | None:
        """Signal-quality gates (SIGNAL-1). Returns a reason string if the
        breakout fails an ENABLED filter, else None. Each gate is off when its
        setting is 0.0, so default behavior is unchanged. A breakout must clear
        every enabled gate."""
        s = self.settings
        orb_range = t.orb_high - t.orb_low
        margin = (close - t.orb_high) if side == "LONG" else (t.orb_low - close)
        if s.breakout_min_margin_pct > 0 and margin < s.breakout_min_margin_pct * close:
            return (f"margin {margin / close * 100:.3f}% < "
                    f"{s.breakout_min_margin_pct * 100:.3f}%")
        if (s.breakout_min_range_frac > 0 and orb_range > 0
                and margin < s.breakout_min_range_frac * orb_range):
            return (f"margin {margin:.2f} < {s.breakout_min_range_frac:.2f}"
                    f"×ORB_range {orb_range:.2f}")
        if (s.breakout_volume_mult > 0 and t.orb_avg_volume > 0
                and candle.volume < s.breakout_volume_mult * t.orb_avg_volume):
            return (f"vol {candle.volume} < {s.breakout_volume_mult:.1f}"
                    f"×ORB_avg {t.orb_avg_volume:.0f}")
        if s.breakout_min_body_frac > 0:
            rng = candle.high - candle.low
            favor = (close - candle.low) if side == "LONG" else (candle.high - close)
            body_frac = favor / rng if rng > 0 else 1.0
            if body_frac < s.breakout_min_body_frac:
                return (f"body {body_frac:.2f} < {s.breakout_min_body_frac:.2f} "
                        f"(wick rejection)")
        return None

    def _rsi_ok(self, t: TrackedInstrument, rsi: float | None, side: str) -> bool:
        if rsi is None:
            if t.rsi_suppressed:
                return True   # documented degradation (spec §7.3)
            return False      # not warmed up and not explicitly suppressed
        if side == "LONG":
            return rsi < self.settings.rsi_overbought
        return rsi > self.settings.rsi_oversold

    def _build_signal(self, t: TrackedInstrument, side: str,
                      close: float) -> Signal | None:
        d = 1 if side == "LONG" else -1
        raw_sl = t.orb_low if side == "LONG" else t.orb_high
        max_dist = self.settings.max_sl_pct * close
        if abs(close - raw_sl) > max_dist:
            raw_sl = close - d * max_dist   # the cap binds → the cap IS the SL
        if t.kind == "EQUITY":
            meta = self.store.by_token(t.token) if self.store else None
            tick = meta.tick_size if meta else 0.05
            sl = round_to_tick(raw_sl, tick)
            r = abs(close - sl)
            if r <= 0:
                return None
            target = round_to_tick(close + d * self.settings.target_r * r, tick)
            return Signal(side=side, kind="EQUITY", signal_token=t.token,
                          signal_symbol=t.symbol, entry_ref=close, stop_loss=sl,
                          target=target, r_value=r,
                          execution_symbol=t.symbol, execution_exchange="NSE",
                          execution_token=t.token, lot_size=1, tick_size=tick)

        # index: levels on futures; execution in the nearest-expiry ATM option
        opt_type = "CE" if side == "LONG" else "PE"
        try:
            opt = self.store.atm_option(t.underlying, close, opt_type,
                                        self.today or date.today())
        except (KeyError, ValueError):
            logger.warning("%s: no ATM %s resolvable near %.2f — skipping signal",
                           t.symbol, opt_type, close, exc_info=True)
            return None
        premium = self.ltp_lookup(opt.token) or 0.0
        sl = round_to_tick(raw_sl, 0.05)
        r = abs(close - sl)
        if r <= 0:
            return None
        target = round_to_tick(close + d * self.settings.target_r * r, 0.05)
        return Signal(side=side, kind="INDEX_OPTION", signal_token=t.token,
                      signal_symbol=t.symbol, entry_ref=close, stop_loss=sl,
                      target=target, r_value=r,
                      execution_symbol=opt.symbol, execution_exchange=opt.exchange,
                      execution_token=opt.token, lot_size=opt.lot_size,
                      tick_size=opt.tick_size, option_premium_est=premium,
                      underlying=t.underlying)

    # -- per-side ledger persistence (REVIEW N2) --------------------------------
    # The daily one-trade-per-side limits live only in this process; without a
    # durable copy a mid-day restart would grant an extra same-side entry. Every
    # mutation flushes atomically; the file is scoped to the trading date.

    def _ledger_path(self) -> Path | None:
        if self.state_dir is None:
            return None
        d = self.today or date.today()
        return self.state_dir / f"strategy_ledger_{d.strftime('%Y%m%d')}.json"

    def _load_ledgers(self) -> None:
        path = self._ledger_path()
        if path is None or not path.exists():
            return
        try:
            payload = json.loads(path.read_text())
            expected = (self.today or date.today()).isoformat()
            if payload.get("date") != expected:
                logger.warning("side ledger %s is dated %s, not %s — ignoring",
                               path, payload.get("date"), expected)
                return
            for token, sides in payload["sides"].items():
                self._pending_sides[int(token)] = {
                    side: _SideLedger.from_dict(d)
                    for side, d in sides.items() if side in ("LONG", "SHORT")}
            logger.info("restored per-side ledgers for %d instruments from %s",
                        len(self._pending_sides), path)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # degrade, never crash: reconciliation marks adopted sides taken,
            # so a lost ledger can only block entries, not permit duplicates
            logger.warning("side ledger %s unreadable — starting from the "
                           "reconciled trades only", path, exc_info=True)

    def _persist_ledgers(self) -> None:
        path = self._ledger_path()
        if path is None:
            return
        sides = {t.token: {s: led.to_dict() for s, led in t.sides.items()}
                 for t in self._tracked.values()}
        for token, pending in self._pending_sides.items():
            sides.setdefault(token,
                             {s: led.to_dict() for s, led in pending.items()})
        payload = {"date": (self.today or date.today()).isoformat(),
                   "sides": sides}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, payload)
        except OSError:
            logger.exception("side-ledger persistence FAILED — restart "
                             "protection degraded")
