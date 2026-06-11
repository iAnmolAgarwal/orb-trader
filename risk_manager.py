"""Position sizing, the daily kill-switch, and the order approval gate.

RiskManager.approve() is the SINGLE entry point through which every signal
must pass before any order exists. The OrderManager takes this object as a
constructor dependency and refuses to work without it — the gate is
structural, not conventional (spec §0.8).

Sizing notes:
- Equities: risk_amount = capital x RISK_PER_TRADE; per-share risk is the
  tick-rounded SL distance; qty = floor(risk/per_share_risk), then capped by
  estimated MIS margin (qty x entry x margin_rate must fit inside available
  margin with headroom) and by MAX_POSITION_VALUE. Anything that floors to
  zero is rejected with the reason logged.
- Index options: premium-loss-at-stop is ESTIMATED as
  underlying_SL_distance x DELTA_EST (default 0.5 for ATM) — an explicit,
  documented approximation (README → Assumptions). lots floor, never round
  up; capped by premium outlay against available cash.

Kill switch: realized PnL (each closed trade debited a configurable cost
estimate) breaching -DAILY_LOSS_LIMIT x capital trips EXACTLY ONCE per
calendar date; it writes state/lockout_YYYYMMDD.json and fires the engine's
kill callback (cancel-all → square-off → stop ticker → exit). A same-day
restart sees the lockout file and refuses to trade; only a new calendar date
clears it.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from brokers.base import round_to_tick
from config import IST, STATE_DIR, entries_allowed
from strategy import Signal

logger = logging.getLogger("orb.risk")


class LockedOutError(RuntimeError):
    """Raised when today's kill-switch lockout file exists at startup."""


@dataclass(frozen=True)
class SizedOrderPlan:
    signal: Signal
    qty: int            # total units: shares, or lots * lot_size for options
    lots: int           # 0 for equities
    est_margin: float   # margin (equity) or premium outlay (options) reserved
    risk_amount: float
    notes: str = ""


@dataclass(frozen=True)
class Rejection:
    reason: str


def lockout_path(state_dir: Path, d: date) -> Path:
    return state_dir / f"lockout_{d.strftime('%Y%m%d')}.json"


def check_lockout(d: date, state_dir: Path | None = None) -> dict | None:
    """Return the lockout record if trading is locked for date d, else None."""
    p = lockout_path(state_dir or STATE_DIR, d)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return {"date": d.isoformat(), "reason": "lockout file unreadable"}


class RiskManager:
    def __init__(
        self,
        settings,
        capital: float,
        today: date,
        state_dir: Path | None = None,
        on_kill: Callable[[dict], None] | None = None,
    ) -> None:
        if capital <= 0:
            raise ValueError(f"capital snapshot must be positive, got {capital}")
        self.settings = settings
        self.capital = capital            # fixed for the day (spec §8)
        self.today = today
        self.state_dir = state_dir or STATE_DIR
        self.on_kill = on_kill
        self.realized_pnl = 0.0
        self.trades_taken = 0
        self.margin_used = 0.0
        self.tripped = False
        existing = check_lockout(today, self.state_dir)
        if existing is not None:
            raise LockedOutError(
                f"kill-switch lockout active for {today}: "
                f"{existing.get('reason', 'daily loss limit hit')} — refusing to trade. "
                f"Delete is NOT the answer; the lockout clears on the next calendar date."
            )

    # -- approval gate -------------------------------------------------------

    def approve(self, signal: Signal, now: datetime,
                open_positions: int = 0) -> SizedOrderPlan | Rejection:
        """The hard gate. Enforces (in order): kill switch, entry-window
        cutoff, trade-count and concurrency limits, then sizing."""
        if self.tripped:
            return self._reject(signal, "kill switch tripped — no new trades today")
        if not entries_allowed(now):
            return self._reject(signal, f"outside entry window at {now.time()} "
                                        "(entries 09:30:00-14:44:59 IST)")
        if self.trades_taken >= self.settings.max_trades_per_day:
            return self._reject(signal, f"MAX_TRADES_PER_DAY "
                                        f"({self.settings.max_trades_per_day}) reached")
        if open_positions >= self.settings.max_concurrent_positions:
            return self._reject(signal, f"MAX_CONCURRENT_POSITIONS "
                                        f"({self.settings.max_concurrent_positions}) reached")

        if signal.kind == "EQUITY":
            result = self._size_equity(signal)
        elif signal.kind == "INDEX_OPTION":
            result = self._size_option(signal)
        else:
            result = Rejection(f"unknown signal kind {signal.kind!r}")

        if isinstance(result, SizedOrderPlan):
            self.trades_taken += 1
            self.margin_used += result.est_margin
            logger.info("APPROVED %s %s qty=%d lots=%d est_margin=%.0f (%s)",
                        signal.side, signal.signal_symbol, result.qty,
                        result.lots, result.est_margin, result.notes)
        else:
            logger.info("REJECTED %s %s: %s", signal.side, signal.signal_symbol,
                        result.reason)
        return result

    def _reject(self, signal: Signal, reason: str) -> Rejection:
        logger.info("REJECTED %s %s: %s", signal.side, signal.signal_symbol, reason)
        return Rejection(reason)

    @property
    def _available_margin(self) -> float:
        return self.capital * self.settings.margin_headroom - self.margin_used

    def _size_equity(self, signal: Signal) -> SizedOrderPlan | Rejection:
        s = self.settings
        risk_amount = self.capital * s.risk_per_trade
        entry = signal.entry_ref
        per_share_risk = round_to_tick(abs(entry - signal.stop_loss), signal.tick_size)
        if per_share_risk < signal.tick_size:
            return Rejection(f"SL distance {per_share_risk} below one tick "
                             f"({signal.tick_size})")
        if per_share_risk < s.min_sl_pct * entry:
            return Rejection(f"SL distance {per_share_risk:.2f} below MIN_SL_PCT "
                             f"({s.min_sl_pct:.2%} of {entry:.2f})")
        qty = math.floor(risk_amount / per_share_risk)
        if qty < 1:
            return Rejection(f"risk {risk_amount:.0f} / per-share risk "
                             f"{per_share_risk:.2f} floors to zero quantity")
        notes = []
        margin_per_share = entry * s.margin_rate
        max_by_margin = math.floor(self._available_margin / margin_per_share)
        if max_by_margin < qty:
            notes.append(f"margin cap {max_by_margin} < risk qty {qty}")
            qty = max_by_margin
        max_by_value = math.floor(s.max_position_value / entry)
        if max_by_value < qty:
            notes.append(f"MAX_POSITION_VALUE cap {max_by_value}")
            qty = max_by_value
        if qty < 1:
            return Rejection("margin/position-value caps reduce quantity to zero: "
                             + "; ".join(notes))
        return SizedOrderPlan(signal=signal, qty=qty, lots=0,
                              est_margin=qty * margin_per_share,
                              risk_amount=risk_amount, notes="; ".join(notes))

    def _size_option(self, signal: Signal) -> SizedOrderPlan | Rejection:
        s = self.settings
        risk_amount = self.capital * s.risk_per_trade
        sl_distance = abs(signal.entry_ref - signal.stop_loss)
        est_loss_per_unit = sl_distance * s.delta_est
        if est_loss_per_unit <= 0:
            return Rejection("zero estimated premium loss at stop — bad signal levels")
        per_lot_loss = est_loss_per_unit * signal.lot_size
        lots = math.floor(risk_amount / per_lot_loss)  # never round up
        if lots < 1:
            return Rejection(f"risk {risk_amount:.0f} buys less than one lot "
                             f"(est loss/lot {per_lot_loss:.0f})")
        notes = []
        if signal.option_premium_est <= 0:
            return Rejection("no option premium available to size outlay")
        per_lot_outlay = signal.option_premium_est * signal.lot_size
        max_by_cash = math.floor(self._available_margin / per_lot_outlay)
        if max_by_cash < lots:
            notes.append(f"premium-outlay cap {max_by_cash} < risk lots {lots}")
            lots = max_by_cash
        if lots < 1:
            return Rejection("available cash cannot cover one lot of premium")
        qty = lots * signal.lot_size
        return SizedOrderPlan(signal=signal, qty=qty, lots=lots,
                              est_margin=lots * per_lot_outlay,
                              risk_amount=risk_amount,
                              notes="; ".join(notes) or
                                    f"delta-approx sizing (delta={s.delta_est})")

    # -- trade lifecycle feedback (called by OrderManager) ---------------------

    def record_trade_closed(self, gross_pnl: float, est_margin: float) -> None:
        """Account a completed round trip (gross PnL minus the configured cost
        estimate) and pull the kill switch if the daily floor is breached."""
        self.margin_used = max(0.0, self.margin_used - est_margin)
        self.realized_pnl += gross_pnl - self.settings.cost_per_trade_est
        limit = -self.settings.daily_loss_limit * self.capital
        logger.info("realized PnL now %.2f (limit %.2f)", self.realized_pnl, limit)
        if not self.tripped and self.realized_pnl <= limit:
            self._trip()

    def refund_unfilled(self, plan: SizedOrderPlan) -> None:
        """An entry that never filled at all releases its slot and margin."""
        self.trades_taken = max(0, self.trades_taken - 1)
        self.margin_used = max(0.0, self.margin_used - plan.est_margin)

    def _trip(self) -> None:
        # guarded by caller's `not self.tripped`; set the flag FIRST so a
        # reentrant call from the kill callback can never re-trigger
        self.tripped = True
        record = {
            "date": self.today.isoformat(),
            "tripped_at": datetime.now(IST).isoformat(),
            "realized_pnl": round(self.realized_pnl, 2),
            "capital": self.capital,
            "reason": f"daily loss limit {self.settings.daily_loss_limit:.0%} breached",
        }
        path = lockout_path(self.state_dir, self.today)
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record, indent=2))
        except OSError:
            logger.critical("FAILED to write lockout file %s", path, exc_info=True)
        logger.critical("KILL SWITCH TRIPPED: %s — locking out for the day", record)
        if self.on_kill is not None:
            try:
                self.on_kill(record)
            except Exception:
                logger.exception("kill callback raised — continuing shutdown")
