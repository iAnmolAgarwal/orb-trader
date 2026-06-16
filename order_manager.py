"""Synthetic bracket lifecycle: entry → resting hard SL → software target →
trailing → exit → reconcile → journal.

Why the bracket is synthesized this way (spec §9 — read before touching):

- Zerodha discontinued bracket/cover order varieties; everything here uses
  variety="regular" orders, so there is NO exchange-side OCO. If an SL order
  and a target order rested simultaneously against one position, a fast
  market could fill BOTH and flip us into an unintended reverse position.
  Therefore: the hard SL ALWAYS rests at the broker from the moment the
  entry fills (crash protection), while the TARGET is managed in software —
  when the target level is crossed on tick we FIRST cancel the SL, then
  place the exit. Never both at once.

- Index options: signals/levels/trailing live on the index FUTURES chart;
  the position is a bought ATM option. The broker-resting order is a
  CATASTROPHE stop on the premium itself (entry_premium x (1 - CAT_STOP_PCT))
  so the position is protected even if this process dies; the strategy SL /
  target / trail on the underlying futures are monitored in software and
  exit the option with a marketable limit.

- Trailing = modify_order on the resting SL (trigger and, for stop-limit,
  the limit), MONOTONIC tightening only — asserted, never assumed.

- The 15:15 square-off escalates: cancel everything, exit at marketable
  limits, re-placed at progressively more aggressive prices every
  SQUAREOFF_ESCALATION_SECS until positions() confirms flat; loud alerts
  from 15:18 (Zerodha's own RMS force-closes MIS leftovers later, with a
  per-position penalty — we finish first).

- Every transition is persisted to state/trades_YYYYMMDD.json so a crash
  restart resumes managing live trades (reconcile_startup()).

RiskManager is a constructor dependency: no order can exist without a
SizedOrderPlan from risk.approve() — the gate is structural.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from brokers.base import BaseBroker, Order, OrderStatus, OrderType, Side, Tick, round_to_tick
from config import (STATE_DIR, atomic_write_json, square_off_alert_due,
                    tag_prefix as make_tag_prefix)
from data_handler import Candle
from journal import TradeJournal
from risk_manager import Rejection, RiskManager, SizedOrderPlan
from strategy import Signal

logger = logging.getLogger("orb.orders")

LIVE_STATES = ("ENTRY_PLACED", "ENTRY_FILLED", "SL_PLACED", "MANAGING", "EXIT_PENDING")
TERMINAL_STATES = ("JOURNALED", "ABORTED")

# Broker order pushes are best-effort (Kite postbacks can be dropped); the
# clock pass re-reads the order book on this cadence as the reconciliation
# backstop whenever live trades exist. One GET per interval — far inside the
# adapter's throttle.
ORDER_POLL_SECS = 5.0


class Trade:
    """Mutable per-trade record. All datetimes aware-IST; persisted as ISO."""

    def __init__(self, trade_id: str, plan: SizedOrderPlan) -> None:
        self.trade_id = trade_id            # doubles as the order tag
        self.signal = plan.signal
        self.qty_planned = plan.qty
        self.lots = plan.lots
        self.est_margin = plan.est_margin
        self.risk_amount = plan.risk_amount
        self.state = "SIGNAL"
        self.qty_filled = 0
        self.entry_order_id: str | None = None
        self.entry_done = False             # terminal entry order (full/cancelled)
        self.entry_avg = 0.0
        self.entry_time: datetime | None = None
        self.entry_placed_at: datetime | None = None
        self.sl_order_id: str | None = None
        self.sl_level = plan.signal.stop_loss   # signal-instrument terms
        self.cat_trigger: float | None = None   # option premium catastrophe trigger
        self.trail_active = False
        self.exit_order_id: str | None = None
        self.pending_exit_reason: str | None = None
        self.exit_attempts = 0
        self.last_exit_attempt: datetime | None = None
        # cumulative close-side fill ledger: SL and exit orders can partially
        # fill and then be cancelled — re-placing the FULL quantity afterwards
        # would close more than we hold and reverse the position (REVIEW C3)
        self.exit_filled = 0                       # qty closed across all SL/exit fills
        self.exit_notional = 0.0                   # sum(qty * price) of those fills
        self.exit_order_fills: dict[str, list] = {}  # order_id -> [filled_qty, notional]
        self.exit_avg = 0.0
        self.exit_time: datetime | None = None
        self.exit_reason: str | None = None
        self.pnl = 0.0

    # signal-direction: +1 long, -1 short (in SIGNAL-instrument terms)
    @property
    def d(self) -> int:
        return 1 if self.signal.side == "LONG" else -1

    @property
    def is_live(self) -> bool:
        return self.state in LIVE_STATES

    @property
    def qty_open(self) -> int:
        """What we still hold: entry fills minus everything already closed."""
        return self.qty_filled - self.exit_filled

    @property
    def entry_exec_side(self) -> Side:
        if self.signal.kind == "INDEX_OPTION":
            return Side.BUY            # CE for long signals, PE for short — always bought
        return Side.BUY if self.signal.side == "LONG" else Side.SELL

    @property
    def exit_exec_side(self) -> Side:
        return self.entry_exec_side.opposite

    @property
    def entry_basis(self) -> float:
        """Level the trail measures from: real avg fill for equities; the
        signal-candle close on futures for options (the option's own fill
        price is irrelevant to underlying levels)."""
        if self.signal.kind == "EQUITY" and self.entry_avg:
            return self.entry_avg
        return self.signal.entry_ref

    def to_dict(self) -> dict:
        out = dict(self.__dict__)
        out["signal"] = asdict(self.signal)
        for k in ("entry_time", "entry_placed_at", "last_exit_attempt", "exit_time"):
            v = out[k]
            out[k] = v.isoformat() if isinstance(v, datetime) else None
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "Trade":
        sig = Signal(**d["signal"])
        plan = SizedOrderPlan(signal=sig, qty=d["qty_planned"], lots=d["lots"],
                              est_margin=d["est_margin"], risk_amount=d["risk_amount"])
        t = cls(d["trade_id"], plan)
        for k, v in d.items():
            if k in ("signal", "trade_id"):
                continue
            if k in ("entry_time", "entry_placed_at", "last_exit_attempt", "exit_time"):
                v = datetime.fromisoformat(v) if v else None
            setattr(t, k, v)
        return t


class OrderManager:
    def __init__(
        self,
        settings,
        broker: BaseBroker,
        risk: RiskManager,
        journal: TradeJournal,
        today: date,
        state_dir: Path | None = None,
    ) -> None:
        if not isinstance(risk, RiskManager):
            raise TypeError("OrderManager requires a RiskManager — the risk gate "
                            "is structural, not optional")
        self.settings = settings
        self.broker = broker
        self.risk = risk
        self.journal = journal
        self.today = today
        self.state_dir = state_dir or STATE_DIR
        self.tag_prefix = make_tag_prefix(today)
        self.trades: dict[str, Trade] = {}
        self._order_index: dict[str, tuple[str, str]] = {}  # order_id -> (trade_id, role)
        self._seq = 0
        self._last_order_poll: datetime | None = None
        self.squareoff_active = False
        self.squareoff_reason: str | None = None
        # optional observer: cb(signal_token, side, exit_reason) fires when a
        # trade leaves the live set (JOURNALED or ABORTED) — the strategy uses
        # it for per-side daily limits and re-entry accounting
        self.on_trade_closed = None
        # optional observer: cb(signal_token, side) fires during reconciliation
        # for every restored trade that consumed an entry today — the strategy
        # marks the side taken so a restart can't grant a duplicate (REVIEW N2)
        self.on_trade_adopted = None

    def _notify_closed(self, trade: Trade, reason: str) -> None:
        if self.on_trade_closed is not None:
            try:
                self.on_trade_closed(trade.signal.signal_token,
                                     trade.signal.side, reason)
            except Exception:
                logger.exception("trade-closed callback failed for %s",
                                 trade.trade_id)

    def _notify_adopted(self, trade: Trade) -> None:
        if self.on_trade_adopted is not None:
            try:
                self.on_trade_adopted(trade.signal.signal_token,
                                      trade.signal.side)
            except Exception:
                logger.exception("trade-adopted callback failed for %s",
                                 trade.trade_id)

    # ------------------------------------------------------------------ utils

    def _next_tag(self) -> str:
        self._seq += 1
        return f"{self.tag_prefix}{self._seq:03d}"

    def open_trade_count(self) -> int:
        return sum(1 for t in self.trades.values() if t.is_live)

    def has_live_trade(self, signal_token: int) -> bool:
        return any(t.is_live for t in self.trades.values()
                   if t.signal.signal_token == signal_token)

    def is_flat(self) -> bool:
        return all(not t.is_live for t in self.trades.values())

    def _ltp(self, token: int, fallback: float) -> float:
        try:
            return self.broker.get_ltp([token]).get(token, fallback)
        except Exception:
            logger.warning("LTP lookup failed for %s; using fallback %.2f",
                           token, fallback, exc_info=True)
            return fallback

    def _marketable_price(self, token: int, side: Side, tick_size: float,
                          fallback: float, aggression: int = 1) -> float:
        """Limit priced THROUGH the touch: buy above LTP, sell below, with
        aggression scaling for square-off escalation. The offset is clamped to
        ~10% of LTP and the result floored at one tick: a marketable limit
        further through the touch adds nothing and risks a non-positive price
        or a price-band rejection — which would make every escalated exit
        bounce until the 15:25 hammer (REVIEW M3)."""
        ltp = self._ltp(token, fallback)
        offset = self.settings.entry_limit_offset_ticks * tick_size * aggression
        offset = min(offset, max(ltp * 0.10, tick_size))
        return max(round_to_tick(ltp + offset * side.sign, tick_size), tick_size)

    def _register(self, order_id: str, trade: Trade, role: str) -> None:
        self._order_index[order_id] = (trade.trade_id, role)

    def _transition(self, trade: Trade, state: str) -> None:
        logger.info("trade %s: %s -> %s", trade.trade_id, trade.state, state)
        trade.state = state
        self._persist()

    # ------------------------------------------------------------ entry path

    def handle_signal(self, signal: Signal, now: datetime) -> Trade | None:
        """The ONLY way a trade comes into being. Signal → risk gate → entry."""
        if self.squareoff_active:
            logger.info("signal %s %s ignored: square-off in progress",
                        signal.side, signal.signal_symbol)
            return None
        if self.has_live_trade(signal.signal_token):
            logger.info("signal %s %s ignored: live trade already exists",
                        signal.side, signal.signal_symbol)
            return None
        result = self.risk.approve(signal, now, open_positions=self.open_trade_count())
        if isinstance(result, Rejection):
            return None
        plan: SizedOrderPlan = result
        trade = Trade(self._next_tag(), plan)
        self.trades[trade.trade_id] = trade

        use_market = (self.settings.entry_order_style == "market"
                      and signal.kind == "EQUITY")
        try:
            if use_market:
                order_id = self.broker.place_order(
                    signal.execution_symbol, signal.execution_exchange,
                    trade.entry_exec_side, plan.qty, OrderType.MARKET,
                    product="MIS", tag=trade.trade_id)
            else:
                fallback = (signal.option_premium_est
                            if signal.kind == "INDEX_OPTION" else signal.entry_ref)
                price = self._marketable_price(
                    signal.execution_token, trade.entry_exec_side,
                    signal.tick_size, fallback)
                order_id = self.broker.place_order(
                    signal.execution_symbol, signal.execution_exchange,
                    trade.entry_exec_side, plan.qty, OrderType.LIMIT,
                    price=price, product="MIS", tag=trade.trade_id)
        except Exception:
            # NO blind retry on placement (spec §5.2): mark aborted; the
            # broker adapter itself re-checks the order book on timeouts.
            logger.exception("entry placement failed for %s — aborting trade",
                             trade.trade_id)
            self.risk.refund_unfilled(plan)
            self._transition(trade, "ABORTED")
            return None
        trade.entry_order_id = order_id
        trade.entry_placed_at = now
        self._register(order_id, trade, "entry")
        self._transition(trade, "ENTRY_PLACED")
        return trade

    # ----------------------------------------------------------- order events

    def on_order_update(self, order: Order) -> None:
        ref = self._order_index.get(order.order_id)
        if ref is None:
            return  # not ours (manual orders, other systems)
        trade = self.trades.get(ref[0])
        if trade is None or trade.state in TERMINAL_STATES:
            return
        role = ref[1]
        if role == "entry":
            self._on_entry_update(trade, order)
        elif role == "sl":
            self._on_sl_update(trade, order)
        elif role == "exit":
            self._on_exit_update(trade, order)

    def _on_entry_update(self, trade: Trade, order: Order) -> None:
        if order.status.is_terminal:
            # settle this FIRST: actions below (exit during square-off) must
            # not try to cancel an entry the broker already finalized
            trade.entry_done = True
        if order.filled_qty > trade.qty_filled:
            first_fill = trade.qty_filled == 0
            trade.qty_filled = order.filled_qty
            trade.entry_avg = order.avg_fill_price or trade.entry_avg
            if first_fill:
                if trade.entry_avg <= 0:
                    # missing average price would poison the catastrophe-stop
                    # trigger (premium * pct of ZERO) and the PnL (REVIEW M2)
                    sig = trade.signal
                    fb = (sig.option_premium_est if sig.kind == "INDEX_OPTION"
                          else sig.entry_ref)
                    trade.entry_avg = self._ltp(sig.execution_token, fb)
                    logger.critical("entry fill for %s reported NO average "
                                    "price — approximating with LTP %.2f; "
                                    "verify against the contract note",
                                    trade.trade_id, trade.entry_avg)
                trade.entry_time = order.placed_at
                self._transition(trade, "ENTRY_FILLED")
                if self.squareoff_active:
                    # no point resting an SL we would cancel on the next pass —
                    # the fill won a race against square-off; exit it now
                    self._initiate_exit(trade,
                                        self.squareoff_reason or "TIME_SQUAREOFF",
                                        order.placed_at)
                else:
                    self._place_hard_sl(trade)
            elif trade.sl_order_id is not None:
                # partial-fill top-up: the protective qty tracks the fill
                try:
                    self.broker.modify_order(trade.sl_order_id, qty=trade.qty_open)
                    self._persist()
                except Exception:
                    logger.exception("failed to grow SL qty for %s", trade.trade_id)
            elif trade.exit_order_id is not None:
                # already swapping to an exit: it must cover the new fills too
                self._sync_exit_qty(trade)
        if order.status == OrderStatus.COMPLETE:
            trade.entry_done = True
            self._persist()
        elif order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            trade.entry_done = True
            if trade.qty_filled == 0:
                logger.warning("trade %s: entry %s with no fill — aborting%s",
                               trade.trade_id, order.status.value,
                               f" ({order.status_message})"
                               if order.status_message else "")
                self.risk.refund_unfilled(SizedOrderPlan(
                    signal=trade.signal, qty=trade.qty_planned, lots=trade.lots,
                    est_margin=trade.est_margin, risk_amount=trade.risk_amount))
                self._transition(trade, "ABORTED")
                self._notify_closed(trade, "ABORTED")
            else:
                self._persist()

    def _place_hard_sl(self, trade: Trade) -> None:
        """The hard SL rests at the broker the moment the entry fills —
        protection if this process dies (spec §9)."""
        sig = trade.signal
        offset = self.settings.sl_protection_offset_ticks * sig.tick_size
        try:
            if sig.kind == "INDEX_OPTION":
                # catastrophe stop on the PREMIUM itself; options cannot use SL-M
                trigger = trade.entry_avg * (1.0 - self.settings.cat_stop_pct)
                trigger = max(round_to_tick(trigger, sig.tick_size), sig.tick_size)
                limit = max(round_to_tick(trigger - offset, sig.tick_size), 0.05)
                trade.cat_trigger = trigger
                oid = self.broker.place_order(
                    sig.execution_symbol, sig.execution_exchange, Side.SELL,
                    trade.qty_open, OrderType.SL, price=limit,
                    trigger_price=trigger, product="MIS", tag=trade.trade_id)
            else:
                trigger = round_to_tick(trade.sl_level, sig.tick_size)
                side = trade.exit_exec_side
                if self.settings.equity_use_slm:
                    oid = self.broker.place_order(
                        sig.execution_symbol, sig.execution_exchange, side,
                        trade.qty_open, OrderType.SL_M,
                        trigger_price=trigger, product="MIS", tag=trade.trade_id)
                else:
                    limit = round_to_tick(trigger - offset * (1 if side is Side.SELL else -1),
                                          sig.tick_size)
                    oid = self.broker.place_order(
                        sig.execution_symbol, sig.execution_exchange, side,
                        trade.qty_open, OrderType.SL, price=limit,
                        trigger_price=trigger, product="MIS", tag=trade.trade_id)
        except Exception:
            logger.critical("FAILED to place protective SL for %s — exiting the "
                            "position immediately", trade.trade_id, exc_info=True)
            self._initiate_exit(trade, "SL_PLACEMENT_FAILED",
                                trade.entry_placed_at)
            return
        trade.sl_order_id = oid
        self._register(oid, trade, "sl")
        self._transition(trade, "SL_PLACED")
        self._transition(trade, "MANAGING")

    # ------------------------------------------------- close-side fill ledger

    def _apply_close_fills(self, trade: Trade, order: Order) -> int:
        """Fold an SL/exit order's cumulative fills into the trade's close
        ledger; returns the newly-seen quantity. Idempotent — websocket
        updates and order-book polls can replay the same state safely."""
        if order.filled_qty <= 0:
            return 0
        prev_filled, prev_notional = trade.exit_order_fills.get(
            order.order_id, (0, 0.0))
        if order.filled_qty <= prev_filled:
            return 0
        delta = order.filled_qty - prev_filled
        px = order.avg_fill_price
        if px and px > 0:
            notional = order.filled_qty * px
        else:
            px = self._ltp(trade.signal.execution_token,
                           trade.entry_avg or trade.signal.entry_ref)
            logger.critical("order %s reported fills with NO average price — "
                            "approximating %d units at LTP %.2f for %s; verify "
                            "against the contract note",
                            order.order_id, delta, px, trade.trade_id)
            notional = prev_notional + delta * px
        trade.exit_order_fills[order.order_id] = [order.filled_qty, notional]
        trade.exit_filled += delta
        trade.exit_notional += notional - prev_notional
        return delta

    def _close_avg(self, trade: Trade, fallback: float) -> float:
        """Quantity-weighted average price across every close-side fill."""
        if trade.exit_filled > 0 and trade.exit_notional > 0:
            return trade.exit_notional / trade.exit_filled
        return fallback

    def _sync_exit_qty(self, trade: Trade) -> None:
        """Late fill reports (a partially-filled SL/exit that got cancelled)
        shrink the open quantity; a working exit order sized before the report
        must shrink with it — or it closes more than we hold and reverses the
        position. Symmetrically, late entry fills grow it."""
        if trade.exit_order_id is None:
            return
        # the broker's quantity field is the order TOTAL: fills already made
        # by the working order itself stay inside its own quantity
        own_fills = trade.exit_order_fills.get(trade.exit_order_id, (0, 0.0))[0]
        target_qty = trade.qty_open + own_fills
        try:
            if trade.qty_open <= 0:
                exit_id, trade.exit_order_id = trade.exit_order_id, None
                self.broker.cancel_order(exit_id)
            else:
                self.broker.modify_order(trade.exit_order_id, qty=target_qty)
        except Exception:
            logger.warning("exit qty sync raced for %s — deferring to its "
                           "order update", trade.trade_id, exc_info=True)
        self._persist()

    def _on_sl_update(self, trade: Trade, order: Order) -> None:
        delta = self._apply_close_fills(trade, order)
        if delta and trade.exit_order_id is not None:
            # the SL filled inside the cancel→exit swap gap (REVIEW C3):
            # the working exit must shrink (or go) before it overcloses
            self._sync_exit_qty(trade)
        if order.status == OrderStatus.COMPLETE:
            reason = "CATASTROPHE" if trade.signal.kind == "INDEX_OPTION" else "SL_HIT"
            if trade.qty_open <= 0:
                if trade.exit_order_id is None:
                    self._finalize_exit(trade,
                                        self._close_avg(trade, order.avg_fill_price),
                                        order.placed_at, reason)
                else:
                    # an exit order is still working (its cancel raced above) —
                    # finalize when its terminal update lands
                    trade.pending_exit_reason = reason
                    self._persist()
            else:
                logger.critical("SL for %s filled less than the open quantity "
                                "(%d still open) — exiting the remainder",
                                trade.trade_id, trade.qty_open)
                trade.sl_order_id = None
                self._initiate_exit(trade, reason, order.placed_at)
        elif order.status == OrderStatus.REJECTED:
            # the resting protection NEVER existed (RMS/price-band rejection):
            # the position is naked and equities have no software stop — get
            # out now, mirroring the placement-failure path (REVIEW C2)
            if order.order_id == trade.sl_order_id and trade.state == "MANAGING":
                logger.critical("hard SL REJECTED for %s (%s) — position is "
                                "NAKED; exiting immediately", trade.trade_id,
                                order.status_message)
                trade.sl_order_id = None
                self._initiate_exit(trade, "SL_REJECTED", order.placed_at)
        elif order.status == OrderStatus.CANCELLED:
            # our own pre-exit swap clears sl_order_id BEFORE cancelling; if
            # the id still matches, someone else pulled our protection — re-arm
            if (order.order_id == trade.sl_order_id and trade.state == "MANAGING"
                    and trade.qty_open > 0):
                logger.critical("hard SL for %s CANCELLED externally — "
                                "re-placing protection NOW", trade.trade_id)
                trade.sl_order_id = None
                self._place_hard_sl(trade)
            # otherwise: expected confirmation of our own cancel; any fills it
            # carried were folded into the ledger above.

    def _on_exit_update(self, trade: Trade, order: Order) -> None:
        delta = self._apply_close_fills(trade, order)
        if (delta and trade.exit_order_id is not None
                and order.order_id != trade.exit_order_id):
            # an older (cancelled/raced) exit reported late fills — shrink the
            # working replacement so we never close more than we hold
            self._sync_exit_qty(trade)
        reason = trade.pending_exit_reason or "TIME_SQUAREOFF"
        if order.status == OrderStatus.COMPLETE:
            if trade.qty_open <= 0:
                if (trade.exit_order_id is None
                        or order.order_id == trade.exit_order_id):
                    self._finalize_exit(trade,
                                        self._close_avg(trade, order.avg_fill_price),
                                        order.placed_at, reason)
                # else: an OLDER exit closed everything while a replacement is
                # still working; _sync_exit_qty above cancelled it — finalize
                # on the replacement's terminal update
            elif order.order_id == trade.exit_order_id:
                logger.warning("exit for %s completed below the open quantity "
                               "(%d still open) — re-placing the remainder",
                               trade.trade_id, trade.qty_open)
                trade.exit_order_id = None
                self._persist()    # clock pass / escalation re-places
        elif order.status == OrderStatus.REJECTED:
            if order.order_id == trade.exit_order_id:
                logger.critical("exit order REJECTED for %s — will re-attempt "
                                "via escalation", trade.trade_id)
                trade.exit_order_id = None
                self._persist()
        elif order.status == OrderStatus.CANCELLED:
            if order.order_id == trade.exit_order_id:
                trade.exit_order_id = None
            if (trade.state == "EXIT_PENDING" and trade.exit_order_id is None
                    and trade.qty_open <= 0 and trade.exit_filled > 0):
                self._finalize_exit(trade, self._close_avg(trade, 0.0),
                                    order.placed_at, reason)
            else:
                self._persist()

    # ------------------------------------------------------------- tick path

    def on_tick(self, tick: Tick) -> None:
        """Software OCO leg: target detection (and, for options, the
        underlying-futures SL/trail levels) evaluated on the SIGNAL token."""
        for trade in list(self.trades.values()):
            if trade.state != "MANAGING":
                continue
            if trade.signal.signal_token != tick.instrument_token:
                continue
            d = trade.d
            if (tick.ltp - trade.signal.target) * d >= 0:
                self._initiate_exit(trade, "TARGET_HIT", tick.exchange_ts)
            elif (trade.signal.kind == "INDEX_OPTION"
                  and (tick.ltp - trade.sl_level) * d <= 0):
                # underlying crossed the strategy SL — exit the option NOW;
                # the resting premium catastrophe stop is only the backstop
                self._initiate_exit(trade, "SL_HIT", tick.exchange_ts)

    # ----------------------------------------------------------- candle path

    def on_candle_close(self, token: int, candle: Candle, timeframe: str) -> None:
        """Trailing on finalized 1-minute closes of the signal instrument:
        at +1R move SL to breakeven, then ratchet to close ∓ 1R. The trail
        ONLY tightens — asserted below."""
        if timeframe != "1m":
            return
        for trade in list(self.trades.values()):
            if trade.state != "MANAGING" or trade.signal.signal_token != token:
                continue
            self._maybe_trail(trade, candle.close)

    def _maybe_trail(self, trade: Trade, close: float) -> None:
        sig = trade.signal
        d = trade.d
        r = sig.r_value
        profit = (close - trade.entry_basis) * d
        if profit < self.settings.trail_activation_r * r:
            return
        candidate = close - d * r  # at exactly +1R this IS breakeven
        tightened = (candidate - trade.sl_level) * d > 0
        if not tightened:
            return
        new_level = candidate
        assert (new_level - trade.sl_level) * d > 0, \
            f"trail would loosen: {trade.sl_level} -> {new_level} (d={d})"
        old = trade.sl_level
        trade.sl_level = new_level
        if not trade.trail_active:
            trade.trail_active = True
            logger.info("trade %s: trail ACTIVE at +%.1fR, SL %.2f -> %.2f "
                        "(breakeven-or-better)", trade.trade_id, profit / r, old, new_level)
        if sig.kind == "EQUITY" and trade.sl_order_id is not None:
            trigger = round_to_tick(new_level, sig.tick_size)
            offset = self.settings.sl_protection_offset_ticks * sig.tick_size
            try:
                if self.settings.equity_use_slm:
                    self.broker.modify_order(trade.sl_order_id, trigger_price=trigger)
                else:
                    limit_dir = 1 if trade.exit_exec_side is Side.SELL else -1
                    self.broker.modify_order(
                        trade.sl_order_id, trigger_price=trigger,
                        price=round_to_tick(trigger - offset * limit_dir, sig.tick_size))
            except Exception:
                logger.exception("trail modify failed for %s (SL stays %.2f at broker)",
                                 trade.trade_id, old)
                trade.sl_level = old
                return
        self._persist()

    # -------------------------------------------------------------- exit path

    def _initiate_exit(self, trade: Trade, reason: str, now: datetime | None,
                       aggression: int = 1) -> None:
        """Cancel the resting SL FIRST, then place the exit — never both
        working at once (no exchange OCO; both could fill)."""
        if trade.state == "EXIT_PENDING" and trade.exit_order_id is not None:
            return
        sig = trade.signal
        if trade.sl_order_id is not None:
            # clear BEFORE the call: a synchronous CANCELLED callback (paper
            # broker) must not look like an EXTERNAL cancel of our protection
            sl_id, trade.sl_order_id = trade.sl_order_id, None
            try:
                self.broker.cancel_order(sl_id)
            except Exception:
                # race: the SL may have just filled — its update will finalize
                trade.sl_order_id = sl_id
                logger.warning("SL cancel raced for %s; deferring to its update",
                               trade.trade_id)
                return
        if trade.entry_order_id and not trade.entry_done:
            try:
                self.broker.cancel_order(trade.entry_order_id)
            except Exception:
                # ambiguous: the entry may have just gone terminal WITH a fill —
                # wait for its authoritative update before deciding (REVIEW C6)
                logger.warning("entry-remainder cancel raced for %s — deferring "
                               "to the entry update", trade.trade_id)
                trade.pending_exit_reason = reason
                self._persist()
                return
            trade.entry_done = True
            if trade.state in TERMINAL_STATES:
                return  # a synchronous cancel callback already settled the trade
        if trade.qty_filled == 0:
            # nothing confirmed filled — but a cancel acknowledgement is only a
            # request RECEIPT; a fill may still be in flight. Never abort here:
            # a terminal trade ignores all further updates, so an aborted-but-
            # filled entry would ride naked. The entry's authoritative update
            # aborts (CANCELLED, no fill) or adopts the position (REVIEW C6).
            trade.pending_exit_reason = reason
            self._persist()
            return
        if trade.qty_open <= 0:
            # everything already closed by earlier SL/exit fills
            self._finalize_exit(trade, self._close_avg(trade, 0.0), now, reason)
            return
        fallback = (sig.option_premium_est if sig.kind == "INDEX_OPTION"
                    else sig.entry_ref)
        price = self._marketable_price(sig.execution_token, trade.exit_exec_side,
                                       sig.tick_size, fallback, aggression)
        try:
            oid = self.broker.place_order(
                sig.execution_symbol, sig.execution_exchange,
                trade.exit_exec_side, trade.qty_open, OrderType.LIMIT,
                price=price, product="MIS", tag=trade.trade_id)
        except Exception:
            logger.critical("exit placement FAILED for %s — escalation will retry",
                            trade.trade_id, exc_info=True)
            trade.exit_order_id = None
            trade.pending_exit_reason = reason
            self._transition(trade, "EXIT_PENDING")
            return
        trade.exit_order_id = oid
        trade.pending_exit_reason = reason
        trade.exit_attempts += 1
        trade.last_exit_attempt = now
        self._register(oid, trade, "exit")
        self._transition(trade, "EXIT_PENDING")

    def _finalize_exit(self, trade: Trade, exit_avg: float, ts: datetime | None,
                       reason: str) -> None:
        if trade.state not in LIVE_STATES:
            return  # already finalized via another update path — never double-book
        if not exit_avg or exit_avg <= 0:
            sig = trade.signal
            fb = (sig.option_premium_est if sig.kind == "INDEX_OPTION"
                  else sig.entry_ref)
            exit_avg = self._ltp(sig.execution_token, fb)
            logger.critical("no exit price known for %s — approximating with "
                            "LTP %.2f for accounting; verify against the "
                            "contract note (REVIEW M2)", trade.trade_id, exit_avg)
        trade.exit_avg = exit_avg
        trade.exit_time = ts
        trade.exit_reason = reason
        if trade.signal.kind == "INDEX_OPTION":
            trade.pnl = (exit_avg - trade.entry_avg) * trade.qty_filled
        else:
            trade.pnl = (exit_avg - trade.entry_avg) * trade.qty_filled * trade.d
        self._transition(trade, "EXITED")
        self.risk.record_trade_closed(trade.pnl, trade.est_margin)
        self._reconcile_trade(trade)
        self._journal_trade(trade)

    def _reconcile_trade(self, trade: Trade) -> None:
        sig = trade.signal
        try:
            for p in self.broker.get_positions():
                if (p.symbol, p.exchange) == (sig.execution_symbol, sig.execution_exchange):
                    if p.qty != 0:
                        logger.critical(
                            "RECONCILE MISMATCH %s: broker still shows qty=%d in %s "
                            "after exit — manual attention required",
                            trade.trade_id, p.qty, p.symbol)
        except Exception:
            logger.warning("post-exit position check failed for %s", trade.trade_id,
                           exc_info=True)
        self._transition(trade, "RECONCILED")

    def _journal_trade(self, trade: Trade) -> None:
        sig = trade.signal
        # per-unit planned risk: SL distance for equities; delta-scaled SL
        # distance for options (matches the sizing approximation)
        r_unit = sig.r_value * (self.settings.delta_est
                                if sig.kind == "INDEX_OPTION" else 1.0)
        denom = r_unit * trade.qty_filled
        r_multiple = round(trade.pnl / denom, 2) if denom > 0 else ""
        self.journal.record(
            date=self.today.isoformat(),
            symbol=sig.execution_symbol,
            side=sig.side,
            qty=trade.qty_filled,
            lots=trade.lots,
            entry_time=trade.entry_time.isoformat() if trade.entry_time else "",
            entry_price=trade.entry_avg,
            initial_sl=sig.stop_loss,
            exit_time=trade.exit_time.isoformat() if trade.exit_time else "",
            exit_price=trade.exit_avg,
            exit_reason=trade.exit_reason or "",
            pnl_rupees=round(trade.pnl, 2),
            r_multiple=r_multiple,
            entry_order_id=trade.entry_order_id or "",
            sl_order_id=trade.sl_order_id or "",
            exit_order_id=trade.exit_order_id or "",
            tag=trade.trade_id,
        )
        self._transition(trade, "JOURNALED")
        self._notify_closed(trade, trade.exit_reason or "")

    # ------------------------------------------------------------- clock path

    def on_clock(self, now: datetime) -> None:
        """Called every engine iteration: entry-fill timeouts and square-off
        escalation are CLOCK-driven so they fire even if the feed goes quiet."""
        self._poll_orders(now)
        for trade in list(self.trades.values()):
            if (trade.entry_order_id and not trade.entry_done
                    and trade.entry_placed_at is not None
                    and (now - trade.entry_placed_at).total_seconds()
                    >= self.settings.entry_fill_timeout_secs):
                logger.info("trade %s: entry fill timeout — cancelling remainder",
                            trade.trade_id)
                trade.entry_done = True
                try:
                    self.broker.cancel_order(trade.entry_order_id)
                except Exception:
                    logger.warning("entry cancel raced for %s", trade.trade_id)
            if (trade.state == "EXIT_PENDING" and trade.exit_order_id is None
                    and not self.squareoff_active):
                # an exit placement failed earlier (e.g. transient REST error)
                self._retry_exit(trade, now)
        if self.squareoff_active:
            self.process_square_off(now)

    def _poll_orders(self, now: datetime) -> None:
        """Reconciliation backstop (REVIEW C5): broker pushes are best-effort,
        so a dropped COMPLETE/CANCELLED/REJECTED would otherwise strand a live
        trade forever. Replay our orders from the book through the normal
        handlers (all idempotent), and kill any WORKING order that carries a
        live trade's tag but is unknown to the index — the residue of an
        ambiguous placement that landed late (duplicate-order guard)."""
        live = [t for t in self.trades.values() if t.is_live]
        if not live:
            return
        if (self._last_order_poll is not None
                and (now - self._last_order_poll).total_seconds() < ORDER_POLL_SECS):
            return
        self._last_order_poll = now
        try:
            orders = self.broker.get_orders()
        except Exception:
            logger.warning("order poll failed — will retry next interval",
                           exc_info=True)
            return
        live_tags = {t.trade_id for t in live}
        for o in orders:
            if o.order_id in self._order_index:
                self.on_order_update(o)
            elif o.status.is_working and o.tag in live_tags:
                logger.critical("untracked WORKING order %s carries live tag %s "
                                "— cancelling (late-landing duplicate?)",
                                o.order_id, o.tag)
                try:
                    self.broker.cancel_order(o.order_id)
                except Exception:
                    logger.warning("could not cancel stray order %s",
                                   o.order_id, exc_info=True)

    # ------------------------------------------------------------- square-off

    def start_square_off(self, reason: str, now: datetime) -> None:
        """15:15 hard square-off / kill-switch path: cancel all working orders,
        then marketable exits for everything filled."""
        if self.squareoff_active:
            return
        self.squareoff_active = True
        self.squareoff_reason = reason
        logger.warning("SQUARE-OFF started (%s)", reason)
        for trade in list(self.trades.values()):
            if not trade.is_live:
                continue
            if trade.state in ("MANAGING", "SL_PLACED", "ENTRY_FILLED", "ENTRY_PLACED"):
                self._initiate_exit(trade, reason, now)
        self._persist()

    def process_square_off(self, now: datetime) -> None:
        """Escalation loop: any exit unfilled for SQUAREOFF_ESCALATION_SECS is
        cancelled and re-placed at a more aggressive marketable price. Trades
        stuck BEFORE the exit swap (a cancel that raced or failed when
        square-off started, an entry that filled after it) are re-attempted on
        the same cadence — they used to be skipped entirely (REVIEW M1)."""
        for trade in list(self.trades.values()):
            if not trade.is_live:
                continue
            if trade.state != "EXIT_PENDING":
                if (trade.last_exit_attempt is None
                        or (now - trade.last_exit_attempt).total_seconds()
                        >= self.settings.squareoff_escalation_secs):
                    trade.last_exit_attempt = now
                    self._initiate_exit(trade,
                                        self.squareoff_reason or "TIME_SQUAREOFF",
                                        now)
                continue
            if trade.exit_order_id is None:
                self._retry_exit(trade, now)
            elif (trade.last_exit_attempt is not None
                  and (now - trade.last_exit_attempt).total_seconds()
                  >= self.settings.squareoff_escalation_secs):
                logger.warning("square-off escalation for %s (attempt %d)",
                               trade.trade_id, trade.exit_attempts + 1)
                try:
                    self.broker.cancel_order(trade.exit_order_id)
                except Exception:
                    logger.warning("escalation cancel raced for %s — assuming fill",
                                   trade.trade_id)
                    continue
                trade.exit_order_id = None
                self._retry_exit(trade, now)
        if square_off_alert_due(now) and not self.is_flat():
            live = [t.trade_id for t in self.trades.values() if t.is_live]
            logger.critical("NOT FLAT at %s — live trades: %s — broker RMS "
                            "force-close (with penalty) approaches; escalating",
                            now.time(), live)

    def _retry_exit(self, trade: Trade, now: datetime) -> None:
        sig = trade.signal
        if trade.qty_open <= 0:
            if trade.exit_filled > 0:
                self._finalize_exit(trade, self._close_avg(trade, 0.0), now,
                                    trade.pending_exit_reason or "TIME_SQUAREOFF")
            return
        fallback = (sig.option_premium_est if sig.kind == "INDEX_OPTION"
                    else sig.entry_ref)
        price = self._marketable_price(sig.execution_token, trade.exit_exec_side,
                                       sig.tick_size, fallback,
                                       aggression=trade.exit_attempts + 1)
        try:
            oid = self.broker.place_order(
                sig.execution_symbol, sig.execution_exchange,
                trade.exit_exec_side, trade.qty_open, OrderType.LIMIT,
                price=price, product="MIS", tag=trade.trade_id)
        except Exception:
            logger.critical("escalated exit placement failed for %s",
                            trade.trade_id, exc_info=True)
            return
        trade.exit_order_id = oid
        trade.exit_attempts += 1
        trade.last_exit_attempt = now
        self._register(oid, trade, "exit")
        self._persist()

    # ------------------------------------------------------------ persistence

    def _state_path(self) -> Path:
        return self.state_dir / f"trades_{self.today.strftime('%Y%m%d')}.json"

    def _persist(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "seq": self._seq,
                "trades": {tid: t.to_dict() for tid, t in self.trades.items()},
                "order_index": {k: list(v) for k, v in self._order_index.items()},
            }
            atomic_write_json(self._state_path(), payload)
        except OSError:
            logger.exception("state persistence FAILED — crash recovery degraded")

    # --------------------------------------------------------- reconciliation

    def reconcile_startup(self, now: datetime) -> None:
        """Crash-safe startup (spec §0.7): never assume a clean slate.
        - Persisted live trades: adopt (resume managing; re-place a missing
          SL) when RECONCILE_ADOPT, else flatten.
        - Broker positions carrying our tag WITHOUT a state record: orphans —
          flatten with a loud alert.
        - Working tagged orders attached to nothing: cancel."""
        path = self._state_path()
        if path.exists():
            try:
                payload = json.loads(path.read_text())
                self._seq = payload.get("seq", 0)
                for tid, td in payload.get("trades", {}).items():
                    self.trades[tid] = Trade.from_dict(td)
                self._order_index = {k: (v[0], v[1]) for k, v in
                                     payload.get("order_index", {}).items()}
                logger.info("restored %d persisted trades from %s",
                            len(self.trades), path)
            except Exception:
                # never crash, never skip reconciliation: discard any partial
                # load and fall back to the broker order-book pass below (C4
                # replay finds nothing to replay; tagged positions/orders are
                # handled as orphans/strays)
                logger.critical("state file %s unreadable — discarding partial "
                                "load, falling back to broker order-book "
                                "reconciliation (orphan handling only)",
                                path, exc_info=True)
                self.trades.clear()
                self._order_index = {}

        # restored trades prove which sides traded today — surface them BEFORE
        # the book replay below (which may close them) so the strategy's
        # per-side ledger blocks duplicate same-side entries even when its own
        # ledger file was lost or corrupted (REVIEW N2)
        for trade in self.trades.values():
            if trade.state != "ABORTED":
                self._notify_adopted(trade)

        try:
            orders = self.broker.get_orders()
            positions = self.broker.get_positions()
        except Exception:
            logger.critical("reconciliation fetch failed — cannot verify broker "
                            "state", exc_info=True)
            raise

        working_by_id = {o.order_id: o for o in orders if o.status.is_working}
        book_by_id = {o.order_id: o for o in orders}
        pre_existing = set(self._order_index)

        # Replay the authoritative book through the normal handlers FIRST:
        # everything that happened while we were down — entry fills, SL fills,
        # rejections, cancels — is processed exactly like a live update (all
        # handlers are idempotent). A crash between entry fill and SL
        # placement gets its protection placed right here (REVIEW C4).
        for oid, (tid, _role) in list(self._order_index.items()):
            trade = self.trades.get(tid)
            if trade is None or not trade.is_live:
                continue
            order = book_by_id.get(oid)
            if order is not None:
                self.on_order_update(order)

        adopted_symbols: set[tuple[str, str]] = set()

        for trade in list(self.trades.values()):
            if not trade.is_live:
                continue
            sig = trade.signal
            if not self.settings.reconcile_adopt:
                logger.warning("RECONCILE_ADOPT=false: flattening %s", trade.trade_id)
                self._initiate_exit(trade, "RECONCILE_FLATTEN", now)
                adopted_symbols.add((sig.execution_symbol, sig.execution_exchange))
                continue
            adopted_symbols.add((sig.execution_symbol, sig.execution_exchange))
            pos_qty = sum(p.qty for p in positions
                          if (p.symbol, p.exchange) == (sig.execution_symbol,
                                                        sig.execution_exchange))
            if (trade.state in ("ENTRY_FILLED", "SL_PLACED", "MANAGING")
                    and trade.qty_filled > 0):
                if pos_qty == 0:
                    # the resting SL (or RMS) closed it while we were down
                    logger.warning("adopted trade %s found already flat — "
                                   "finalizing at last known SL level",
                                   trade.trade_id)
                    exit_px = (trade.cat_trigger if sig.kind == "INDEX_OPTION"
                               else trade.sl_level) or trade.sl_level
                    self._finalize_exit(trade, exit_px, now, "SL_HIT")
                    continue
                if (trade.sl_order_id is None
                        or (trade.sl_order_id in pre_existing
                            and trade.sl_order_id not in working_by_id)):
                    # an SL placed during the replay above is NOT in the
                    # (stale) fetched book — pre_existing keeps us from
                    # doubling protection on it
                    logger.critical("adopted trade %s has NO working SL — "
                                    "re-placing protection now", trade.trade_id)
                    trade.sl_order_id = None
                    self._place_hard_sl(trade)
                else:
                    logger.info("adopted trade %s: position %d, SL %s working",
                                trade.trade_id, pos_qty, trade.sl_order_id)

        # orphans: tagged positions we have no live record for
        for p in positions:
            if p.qty == 0 or not p.tag.startswith(self.tag_prefix):
                continue
            if (p.symbol, p.exchange) in adopted_symbols:
                continue
            logger.critical("ORPHANED tagged position %s qty=%d (no state record) "
                            "— flattening NOW", p.symbol, p.qty)
            side = Side.SELL if p.qty > 0 else Side.BUY
            try:
                self.broker.place_order(p.symbol, p.exchange, side, abs(p.qty),
                                        OrderType.MARKET, product=p.product,
                                        tag=self.tag_prefix + "ORF")
            except Exception:
                logger.critical("orphan flatten FAILED for %s — manual action "
                                "required", p.symbol, exc_info=True)

        # stray working orders with our tag, attached to nothing we manage
        known_ids = set(self._order_index)
        for o in orders:
            if (o.status.is_working and o.tag.startswith(self.tag_prefix)
                    and o.order_id not in known_ids):
                logger.warning("cancelling stray tagged order %s (%s %s)",
                               o.order_id, o.side.value, o.symbol)
                try:
                    self.broker.cancel_order(o.order_id)
                except Exception:
                    logger.warning("stray cancel failed for %s", o.order_id,
                                   exc_info=True)
        self._persist()

    # ---------------------------------------------------------------- reports

    def eod_summary(self) -> dict:
        done = [t for t in self.trades.values() if t.state == "JOURNALED"]
        wins = [t for t in done if t.pnl > 0]
        total_r = 0.0
        for t in done:
            r_unit = t.signal.r_value * (self.settings.delta_est
                                         if t.signal.kind == "INDEX_OPTION" else 1.0)
            if r_unit * t.qty_filled > 0:
                total_r += t.pnl / (r_unit * t.qty_filled)
        return {
            "trades": len(done),
            "wins": len(wins),
            "win_rate": round(len(wins) / len(done), 2) if done else 0.0,
            "gross_pnl": round(sum(t.pnl for t in done), 2),
            "est_costs": round(self.settings.cost_per_trade_est * len(done), 2),
            "net_pnl_est": round(sum(t.pnl for t in done)
                                 - self.settings.cost_per_trade_est * len(done), 2),
            "total_r": round(total_r, 2),
            "flat": self.is_flat(),
        }
