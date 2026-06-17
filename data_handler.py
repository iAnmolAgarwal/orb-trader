"""Tick ingestion, 1m/5m candle construction, session VWAP, opening range,
and the instrument store.

Non-obvious decisions encoded here (spec §6):
- Ticks are bucketed by EXCHANGE timestamp, never local arrival time.
- Per-candle volume is the diff of the day-cumulative volume field between
  bucket closes (max(0, now - prev), None/reset guarded). Summing last-traded
  quantities undercounts and is never done.
- 1-minute candles are the single source of truth; 5-minute candles and the
  09:15:00-09:29:59 opening range are aggregated from FINALIZED 1m candles —
  raw ticks are never resampled twice.
- A candle finalizes on the first tick of the next bucket OR a clock-based
  flush, so illiquid symbols still close candles. A minute with zero ticks
  synthesizes OHLC = previous close, volume 0 (keeps RSI continuous).
- Index spot carries no volume → VWAP is undefined on it; index strategies
  therefore run signals on the current-month FUTURES contract (resolved via
  InstrumentStore), which this module treats like any other token.
"""

from __future__ import annotations

import csv
import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable

from brokers.base import InstrumentMeta, Tick
from config import IST, MARKET_OPEN, ORB_LOCK_TIME, ensure_aware

logger = logging.getLogger("orb.data")

ONE_MIN = timedelta(minutes=1)


@dataclass(frozen=True)
class Candle:
    token: int
    start: datetime          # bucket start, aware IST
    open: float
    high: float
    low: float
    close: float
    volume: int
    duration_secs: int = 60
    synthetic: bool = False  # zero-tick minute, OHLC = previous close

    @property
    def close_time(self) -> datetime:
        return self.start + timedelta(seconds=self.duration_secs)

    @property
    def typical_price(self) -> float:
        return (self.high + self.low + self.close) / 3.0


@dataclass(frozen=True)
class OpeningRange:
    high: float
    low: float
    n_candles: int
    avg_volume: float = 0.0   # mean 1m volume of the REAL bars in the window

    def range_pct(self, ref_price: float) -> float:
        return (self.high - self.low) / ref_price if ref_price else 0.0


class SessionVWAP:
    """Cumulative session VWAP over finalized 1m candles from 09:15:
    sum(typical_price * volume) / sum(volume), typical = (H+L+C)/3.
    Resets daily by construction (one instance per session)."""

    def __init__(self) -> None:
        self.cum_pv = 0.0
        self.cum_v = 0
        self._value: float | None = None

    def update(self, candle: Candle) -> float | None:
        if candle.start.timetz().replace(tzinfo=None) >= MARKET_OPEN and candle.volume > 0:
            self.cum_pv += candle.typical_price * candle.volume
            self.cum_v += candle.volume
            self._value = self.cum_pv / self.cum_v
        return self._value

    @property
    def value(self) -> float | None:
        """None until the first traded volume of the session."""
        return self._value


def floor_minute(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


def floor_5min(ts: datetime) -> datetime:
    f = floor_minute(ts)
    return f.replace(minute=f.minute - f.minute % 5)


class _TokenStream:
    """Per-instrument tick→candle state. Mutated only under DataHandler's lock."""

    def __init__(self, token: int) -> None:
        self.token = token
        # open bucket (cur_minute is None when no bucket is open)
        self.cur_minute: datetime | None = None
        self.o = self.h = self.l = self.c = 0.0
        self.cum_in_bucket: int | None = None
        # closed-bucket bookkeeping
        self.next_minute: datetime | None = None  # next expected bucket when closed
        self.cum_prev_close: int | None = None    # cumulative volume baseline
        self.prev_close_price: float | None = None
        # hygiene
        self.last_good_ltp: float | None = None
        self.pending_freak: Tick | None = None
        # output
        self.candles_1m: list[Candle] = []
        self.candles_5m: list[Candle] = []
        self.vwap = SessionVWAP()
        self.orb: OpeningRange | None = None
        self.orb_locked = False


class DataHandler:
    """Consumes normalized Ticks (engine thread), produces finalized candles,
    session VWAP and the locked opening range per token.

    get_candles() returns copies and is safe to call from any thread;
    on_candle_close callbacks fire on the engine thread, after the candle is
    appended, in (token, candle, timeframe) form with timeframe in {"1m","5m"}.
    """

    def __init__(self, settings) -> None:
        self.settings = settings
        self._lock = threading.RLock()
        self._streams: dict[int, _TokenStream] = {}
        self._callbacks: list[Callable[[int, Candle, str], None]] = []
        self.dropped_out_of_order = 0
        self.rejected_freak = 0

    # -- wiring --------------------------------------------------------------

    def add_on_candle_close(self, cb: Callable[[int, Candle, str], None]) -> None:
        self._callbacks.append(cb)

    def _stream(self, token: int) -> _TokenStream:
        st = self._streams.get(token)
        if st is None:
            st = self._streams[token] = _TokenStream(token)
        return st

    # -- public accessors ------------------------------------------------------

    def get_candles(self, token: int, timeframe: str = "1m") -> list[Candle]:
        with self._lock:
            st = self._streams.get(token)
            if st is None:
                return []
            src = st.candles_1m if timeframe == "1m" else st.candles_5m
            return list(src)

    def get_vwap(self, token: int) -> float | None:
        with self._lock:
            st = self._streams.get(token)
            return st.vwap.value if st else None

    def get_opening_range(self, token: int) -> OpeningRange | None:
        """The locked ORB, or None while still building (or if no data existed
        in the window at all — callers must skip such instruments)."""
        with self._lock:
            st = self._streams.get(token)
            return st.orb if st and st.orb_locked else None

    def orb_locked(self, token: int) -> bool:
        with self._lock:
            st = self._streams.get(token)
            return bool(st and st.orb_locked)

    def last_price(self, token: int) -> float | None:
        with self._lock:
            st = self._streams.get(token)
            if st is None:
                return None
            return st.c if st.cur_minute is not None else st.prev_close_price

    # -- tick path -------------------------------------------------------------

    def on_tick(self, tick: Tick) -> None:
        ts = ensure_aware(tick.exchange_ts)
        emitted: list[tuple[int, Candle, str]] = []
        with self._lock:
            st = self._stream(tick.instrument_token)
            accepted = self._hygiene_filter(st, tick)
            for t in accepted:
                self._apply_tick(st, t, emitted)
        self._fire(emitted)

    def _hygiene_filter(self, st: _TokenStream, tick: Tick) -> list[Tick]:
        """Freak-tick rejection: a print deviating more than freak_tick_pct
        from the last good price is held back unless the NEXT tick confirms
        the move (i.e. lands near the freak print rather than back near the
        old price)."""
        pct = self.settings.freak_tick_pct
        last = st.last_good_ltp
        if last is None or pct <= 0:
            st.last_good_ltp = tick.ltp
            return [tick]

        def deviates(p: float, ref: float) -> bool:
            return abs(p - ref) / ref > pct

        if st.pending_freak is not None:
            pending = st.pending_freak
            st.pending_freak = None
            if deviates(tick.ltp, last) and not deviates(tick.ltp, pending.ltp):
                # confirmed: it was a genuine fast move — release both
                st.last_good_ltp = tick.ltp
                return [pending, tick]
            self.rejected_freak += 1
            logger.warning("freak tick rejected token=%s ltp=%.2f (last good %.2f)",
                           pending.instrument_token, pending.ltp, last)
            # fall through: judge the current tick on its own merits
        if deviates(tick.ltp, last):
            st.pending_freak = tick
            return []
        st.last_good_ltp = tick.ltp
        return [tick]

    def _apply_tick(self, st: _TokenStream, tick: Tick,
                    emitted: list[tuple[int, Candle, str]]) -> None:
        minute = floor_minute(tick.exchange_ts)

        floor_ref = st.cur_minute if st.cur_minute is not None else st.next_minute
        if floor_ref is not None and minute < floor_ref:
            self.dropped_out_of_order += 1
            logger.warning("out-of-order tick dropped token=%s ts=%s (current bucket %s)",
                           tick.instrument_token, tick.exchange_ts, floor_ref)
            return

        if st.cur_minute is not None and minute > st.cur_minute:
            self._finalize_bucket(st, emitted)

        if st.cur_minute is None:
            # synthesize any wholly-empty minutes between buckets
            while st.next_minute is not None and st.next_minute < minute:
                self._synthesize(st, emitted)
            # open a new bucket on this tick
            st.cur_minute = minute
            st.o = st.h = st.l = st.c = tick.ltp
            st.cum_in_bucket = tick.volume_cum
            if st.cum_prev_close is None and tick.volume_cum is not None:
                # day baseline: cumulative before this very first trade we saw
                st.cum_prev_close = max(0, tick.volume_cum - (tick.last_qty or 0))
        else:
            st.h = max(st.h, tick.ltp)
            st.l = min(st.l, tick.ltp)
            st.c = tick.ltp
            if tick.volume_cum is not None:
                st.cum_in_bucket = tick.volume_cum

    # -- clock path --------------------------------------------------------------

    def flush(self, now: datetime) -> None:
        """Clock-based candle finalization: close any bucket whose minute ended
        more than candle_flush_grace_secs ago, and synthesize empty minutes,
        so candles close even when the feed goes quiet."""
        now = ensure_aware(now)
        grace = timedelta(seconds=self.settings.candle_flush_grace_secs)
        emitted: list[tuple[int, Candle, str]] = []
        with self._lock:
            for st in self._streams.values():
                while True:
                    if st.cur_minute is not None and now >= st.cur_minute + ONE_MIN + grace:
                        self._finalize_bucket(st, emitted)
                    elif (st.cur_minute is None and st.next_minute is not None
                          and st.prev_close_price is not None
                          and now >= st.next_minute + ONE_MIN + grace):
                        self._synthesize(st, emitted)
                    else:
                        break
        self._fire(emitted)

    # -- finalization ----------------------------------------------------------------

    def _finalize_bucket(self, st: _TokenStream, emitted: list) -> None:
        vol = 0
        if st.cum_in_bucket is not None:
            if st.cum_prev_close is None:
                vol = st.cum_in_bucket
            else:
                vol = max(0, st.cum_in_bucket - st.cum_prev_close)
                if st.cum_in_bucket < st.cum_prev_close:
                    logger.warning("cumulative volume went backwards on token=%s "
                                   "(%s -> %s) — treating as reset",
                                   st.token, st.cum_prev_close, st.cum_in_bucket)
            st.cum_prev_close = st.cum_in_bucket
        candle = Candle(st.token, st.cur_minute, st.o, st.h, st.l, st.c, vol)
        st.cur_minute = None
        st.cum_in_bucket = None
        self._emit_1m(st, candle, emitted)

    def _synthesize(self, st: _TokenStream, emitted: list) -> None:
        px = st.prev_close_price
        candle = Candle(st.token, st.next_minute, px, px, px, px, 0, synthetic=True)
        self._emit_1m(st, candle, emitted)

    def _emit_1m(self, st: _TokenStream, candle: Candle, emitted: list) -> None:
        st.candles_1m.append(candle)
        st.next_minute = candle.start + ONE_MIN
        st.prev_close_price = candle.close
        st.vwap.update(candle)
        emitted.append((st.token, candle, "1m"))
        self._maybe_lock_orb(st, candle)
        if candle.start.minute % 5 == 4:
            five = self._aggregate_5m(st, floor_5min(candle.start))
            if five is not None:
                st.candles_5m.append(five)
                emitted.append((st.token, five, "5m"))

    def _aggregate_5m(self, st: _TokenStream, bucket: datetime) -> Candle | None:
        members = [c for c in st.candles_1m if floor_5min(c.start) == bucket]
        if not members:
            return None
        return Candle(
            st.token, bucket,
            members[0].open,
            max(c.high for c in members),
            min(c.low for c in members),
            members[-1].close,
            sum(c.volume for c in members),
            duration_secs=300,
            synthetic=all(c.synthetic for c in members),
        )

    def _maybe_lock_orb(self, st: _TokenStream, candle: Candle) -> None:
        """Lock the opening range the first time a candle at/after 09:30
        finalizes. Bounds are inclusive of 09:15:00 through 09:29:59 by
        exchange timestamp — i.e. 1m candles starting in [09:15, 09:30)."""
        if st.orb_locked:
            return
        if candle.start.timetz().replace(tzinfo=None) >= ORB_LOCK_TIME:
            window = [c for c in st.candles_1m
                      if MARKET_OPEN <= c.start.timetz().replace(tzinfo=None) < ORB_LOCK_TIME]
            real = [c for c in window if not c.synthetic]
            if real:
                st.orb = OpeningRange(
                    high=max(c.high for c in window),
                    low=min(c.low for c in window),
                    n_candles=len(window),
                    avg_volume=sum(c.volume for c in real) / len(real),
                )
            else:
                st.orb = None
                logger.warning("token=%s: no real candles in the opening-range "
                               "window — instrument will be skipped today", st.token)
            st.orb_locked = True

    def _fire(self, emitted: list[tuple[int, Candle, str]]) -> None:
        for token, candle, timeframe in emitted:
            for cb in self._callbacks:
                try:
                    cb(token, candle, timeframe)
                except Exception:
                    logger.exception("on_candle_close callback failed for token=%s", token)


# ---------------------------------------------------------------------------
# Instrument store
# ---------------------------------------------------------------------------

class InstrumentStore:
    """Lookup layer over the daily instrument dump (scripts/fetch_instruments.py
    caches kite.instruments('NSE') + ('NFO') to state/). lot_size, tick_size,
    strike ladders and expiries come ONLY from here — never hardcoded, because
    contract sizes and weekly-expiry availability change (spec §5.2)."""

    def __init__(self, rows: list[dict]) -> None:
        self._by_token: dict[int, InstrumentMeta] = {}
        self._by_symbol: dict[tuple[str, str], InstrumentMeta] = {}
        for row in rows:
            meta = self._normalize(row)
            if meta is None:
                continue
            self._by_token[meta.token] = meta
            self._by_symbol[(meta.symbol, meta.exchange)] = meta

    @staticmethod
    def _normalize(row: dict) -> InstrumentMeta | None:
        try:
            expiry = row.get("expiry") or ""
            if isinstance(expiry, (date, datetime)):
                expiry = expiry.strftime("%Y-%m-%d")
            expiry = str(expiry).strip()[:10]
            if expiry in ("", "NaT", "nan", "None"):
                expiry = ""
            return InstrumentMeta(
                token=int(row["instrument_token"]),
                symbol=str(row["tradingsymbol"]).strip(),
                exchange=str(row.get("exchange", "NSE")).strip(),
                tick_size=float(row.get("tick_size") or 0.05),
                lot_size=int(float(row.get("lot_size") or 1)),
                instrument_type=str(row.get("instrument_type", "EQ")).strip(),
                expiry=expiry,
                strike=float(row.get("strike") or 0.0),
                name=str(row.get("name") or "").strip(),
            )
        except (KeyError, ValueError, TypeError) as exc:
            logger.debug("skipping malformed instrument row %r (%s)", row, exc)
            return None

    @classmethod
    def from_csv(cls, *paths: Path) -> "InstrumentStore":
        rows: list[dict] = []
        for p in paths:
            with open(p, newline="", encoding="utf-8") as fh:
                rows.extend(csv.DictReader(fh))
        store = cls(rows)
        logger.info("instrument store loaded: %d instruments from %s",
                    len(store._by_token), ", ".join(str(p) for p in paths))
        return store

    def __len__(self) -> int:
        return len(self._by_token)

    def by_token(self, token: int) -> InstrumentMeta:
        return self._by_token[token]

    def by_symbol(self, symbol: str, exchange: str = "NSE") -> InstrumentMeta:
        return self._by_symbol[(symbol, exchange)]

    def equity(self, symbol: str) -> InstrumentMeta:
        meta = self._by_symbol.get((symbol, "NSE"))
        if meta is None or meta.instrument_type != "EQ":
            raise KeyError(f"no NSE equity named {symbol!r} in the instrument dump")
        return meta

    def _expiry_date(self, meta: InstrumentMeta) -> date:
        return date.fromisoformat(meta.expiry)

    def current_month_future(self, underlying: str, today: date) -> InstrumentMeta:
        """Nearest-expiry (>= today) future for the underlying — the index
        strategies' signal instrument (spot has no volume, hence no VWAP)."""
        futs = [m for m in self._by_token.values()
                if m.instrument_type == "FUT" and m.name == underlying
                and m.expiry and self._expiry_date(m) >= today]
        if not futs:
            raise KeyError(f"no live future found for {underlying!r}")
        return min(futs, key=self._expiry_date)

    def atm_option(self, underlying: str, ref_price: float, opt_type: str,
                   today: date) -> InstrumentMeta:
        """Nearest-expiry (>= today) option of opt_type ('CE'/'PE') with the
        strike closest to ref_price (ties → lower strike)."""
        if opt_type not in ("CE", "PE"):
            raise ValueError(f"opt_type must be CE or PE, got {opt_type!r}")
        opts = [m for m in self._by_token.values()
                if m.instrument_type == opt_type and m.name == underlying
                and m.expiry and self._expiry_date(m) >= today]
        if not opts:
            raise KeyError(f"no live {opt_type} options for {underlying!r}")
        nearest = min(self._expiry_date(m) for m in opts)
        ladder = [m for m in opts if self._expiry_date(m) == nearest]
        return min(ladder, key=lambda m: (abs(m.strike - ref_price), m.strike))
