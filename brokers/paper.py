"""PaperBroker: simulated fills against the live or replayed tick stream.

Fill model (documented assumptions — see README):
- MARKET and marketable LIMIT orders fill on the NEXT tick of the instrument
  after placement, at LTP plus adverse slippage of `paper_slippage_ticks`
  ticks (buys fill higher, sells lower), capped at the limit price.
- SL (stop-limit): arms as TRIGGER PENDING; a tick crossing the trigger
  converts it to a working limit order; it fills only while the market is
  within the limit band — a gap through the band leaves it unfilled, exactly
  the failure mode the square-off escalation exists for.
- SL-M (stop-market): trigger cross fills immediately at LTP ± slippage.
- Fills are all-or-none (partial-fill handling is unit-tested against the
  scriptable MockBroker; simulating queue depth here would add noise, not
  signal).

Order-update callbacks fire synchronously on the engine thread, inside
process_tick(); the engine dispatches every tick to process_tick() BEFORE the
data handler sees it, so fills always precede candle/strategy reactions to
the same tick.
"""

from __future__ import annotations

import itertools
import logging
import threading
from datetime import datetime

from brokers.base import (
    BaseBroker,
    Fill,
    InstrumentMeta,
    Order,
    OrderStatus,
    OrderType,
    OrderUpdateCallback,
    Position,
    Side,
    Tick,
    TickCallback,
    round_to_tick,
)

logger = logging.getLogger("orb.broker.paper")


class PaperBroker(BaseBroker):
    """BaseBroker implementation that simulates the exchange.

    `feed` is an optional upstream tick source with subscribe(tokens, on_tick)
    (and optionally connect()/get_ltp()): the Zerodha adapter in paper mode,
    or a replay feed. Without a feed, the driver pushes ticks straight into
    process_tick() and the registered on_tick callback.
    """

    def __init__(self, settings, feed=None) -> None:
        self.settings = settings
        self.feed = feed
        self._lock = threading.RLock()
        self._orders: dict[str, Order] = {}
        self._order_seq = itertools.count(1)
        # internal bookkeeping per order_id
        self._placed_at_tick: dict[str, int] = {}
        self._sl_triggered: set[str] = set()
        self._tick_seq: dict[int, int] = {}
        self._last_tick: dict[int, Tick] = {}
        self._positions: dict[tuple[str, str], Position] = {}
        self._fills: list[Fill] = []
        self._meta_by_token: dict[int, InstrumentMeta] = {}
        self._meta_by_symbol: dict[tuple[str, str], InstrumentMeta] = {}
        self._on_order_update: OrderUpdateCallback | None = None
        self._on_tick: TickCallback | None = None
        self.day_realized_pnl = 0.0

    # -- wiring ------------------------------------------------------------

    def register_instruments(self, metas: list[InstrumentMeta]) -> None:
        """The engine registers every tradeable/watched instrument up front so
        fills can be matched to ticks and prices tick-rounded."""
        with self._lock:
            for m in metas:
                self._meta_by_token[m.token] = m
                self._meta_by_symbol[(m.symbol, m.exchange)] = m

    def _meta_for(self, symbol: str, exchange: str) -> InstrumentMeta:
        meta = self._meta_by_symbol.get((symbol, exchange))
        if meta is None:
            raise KeyError(f"unregistered instrument {exchange}:{symbol}")
        return meta

    # -- BaseBroker --------------------------------------------------------

    def connect(self) -> None:
        if self.feed is not None and hasattr(self.feed, "connect"):
            self.feed.connect()
        logger.info("PaperBroker connected (feed=%s)", type(self.feed).__name__ if self.feed else None)

    def get_margins(self) -> dict:
        if self.feed is not None and hasattr(self.feed, "get_margins"):
            try:
                return self.feed.get_margins()
            except Exception:
                logger.warning("paper feed margins unavailable; using PAPER_CAPITAL")
        return {"available_cash": self.settings.paper_capital}

    def get_ltp(self, tokens: list[int]) -> dict[int, float]:
        out: dict[int, float] = {}
        missing: list[int] = []
        with self._lock:
            for t in tokens:
                tick = self._last_tick.get(t)
                if tick is not None:
                    out[t] = tick.ltp
                else:
                    missing.append(t)
        if missing and self.feed is not None and hasattr(self.feed, "get_ltp"):
            try:
                out.update(self.feed.get_ltp(missing))
            except Exception:
                logger.warning("paper feed LTP lookup failed for %s", missing)
        return out

    def get_instruments(self, exchange: str) -> list[dict]:
        if self.feed is not None and hasattr(self.feed, "get_instruments"):
            return self.feed.get_instruments(exchange)
        raise RuntimeError(
            "PaperBroker has no feed that can serve the instrument master; "
            "run scripts/fetch_instruments.py with credentials or provide a cache"
        )

    def place_order(
        self,
        symbol: str,
        exchange: str,
        side: Side,
        qty: int,
        order_type: OrderType,
        price: float | None = None,
        trigger_price: float | None = None,
        product: str = "MIS",
        tag: str = "",
    ) -> str:
        if qty <= 0:
            raise ValueError(f"qty must be positive, got {qty}")
        if order_type in (OrderType.LIMIT, OrderType.SL) and price is None:
            raise ValueError(f"{order_type.value} order requires a limit price")
        if order_type in (OrderType.SL, OrderType.SL_M) and trigger_price is None:
            raise ValueError(f"{order_type.value} order requires a trigger price")
        meta = self._meta_for(symbol, exchange)
        with self._lock:
            oid = f"P{next(self._order_seq):06d}"
            status = (
                OrderStatus.TRIGGER_PENDING
                if order_type in (OrderType.SL, OrderType.SL_M)
                else OrderStatus.OPEN
            )
            order = Order(
                order_id=oid, symbol=symbol, exchange=exchange, side=side,
                qty=qty, order_type=order_type,
                price=round_to_tick(price, meta.tick_size) if price is not None else None,
                trigger_price=round_to_tick(trigger_price, meta.tick_size) if trigger_price is not None else None,
                product=product, tag=tag, status=status,
                placed_at=self._last_tick[meta.token].exchange_ts if meta.token in self._last_tick else None,
            )
            self._orders[oid] = order
            self._placed_at_tick[oid] = self._tick_seq.get(meta.token, 0)
            logger.info("paper order placed %s", order)
            return oid

    def modify_order(self, order_id, price=None, trigger_price=None, qty=None) -> None:
        with self._lock:
            order = self._require_working(order_id)
            meta = self._meta_for(order.symbol, order.exchange)
            if price is not None:
                order.price = round_to_tick(price, meta.tick_size)
            if trigger_price is not None:
                order.trigger_price = round_to_tick(trigger_price, meta.tick_size)
            if qty is not None:
                if qty <= 0:
                    raise ValueError("modified qty must be positive")
                order.qty = qty
            logger.info("paper order modified %s", order)

    def cancel_order(self, order_id: str) -> None:
        with self._lock:
            order = self._require_working(order_id)
            order.status = OrderStatus.CANCELLED
            logger.info("paper order cancelled %s", order_id)
        self._emit(order)

    def _require_working(self, order_id: str) -> Order:
        order = self._orders.get(order_id)
        if order is None:
            raise KeyError(f"unknown order {order_id}")
        if order.status.is_terminal:
            raise ValueError(f"order {order_id} is {order.status.value}, not working")
        return order

    def get_orders(self) -> list[Order]:
        with self._lock:
            return [o.copy() for o in self._orders.values()]

    def get_positions(self) -> list[Position]:
        with self._lock:
            return [
                Position(p.symbol, p.exchange, p.qty, p.avg_price, p.product,
                         p.realized_pnl, p.tag)
                for p in self._positions.values()
            ]

    def subscribe(self, tokens: list[int], on_tick: TickCallback) -> None:
        self._on_tick = on_tick
        if self.feed is not None:
            self.feed.subscribe(tokens, on_tick)

    def set_order_update_callback(self, cb: OrderUpdateCallback) -> None:
        self._on_order_update = cb

    def square_off_all(self, tag_prefix: str) -> list[str]:
        with self._lock:
            working = [o for o in self._orders.values()
                       if o.status.is_working and o.tag.startswith(tag_prefix)]
            open_pos = [p for p in self._positions.values() if p.qty != 0]
        for o in working:
            self.cancel_order(o.order_id)
        exit_ids = []
        for p in open_pos:
            side = Side.SELL if p.qty > 0 else Side.BUY
            exit_ids.append(self.place_order(
                p.symbol, p.exchange, side, abs(p.qty), OrderType.MARKET,
                product=p.product, tag=p.tag or tag_prefix,
            ))
        return exit_ids

    # -- simulation core -----------------------------------------------------

    def process_tick(self, tick: Tick) -> None:
        """Advance the simulated exchange by one tick. Must be called for every
        tick BEFORE any other component reacts to it."""
        token = tick.instrument_token
        with self._lock:
            self._tick_seq[token] = self._tick_seq.get(token, 0) + 1
            seq = self._tick_seq[token]
            self._last_tick[token] = tick
            meta = self._meta_by_token.get(token)
            if meta is None:
                return
            candidates = [
                o for o in list(self._orders.values())
                if o.status.is_working
                and (o.symbol, o.exchange) == (meta.symbol, meta.exchange)
                and self._placed_at_tick[o.order_id] < seq  # fills start at the NEXT tick
            ]
        for order in candidates:
            self._try_fill(order, tick, meta)

    def _try_fill(self, order: Order, tick: Tick, meta: InstrumentMeta) -> None:
        ltp = tick.ltp
        slip = self.settings.paper_slippage_ticks * meta.tick_size
        fill_price: float | None = None

        if order.order_type == OrderType.MARKET:
            fill_price = ltp + slip * order.side.sign
        elif order.order_type == OrderType.LIMIT:
            if order.side is Side.BUY and ltp <= order.price:
                fill_price = min(order.price, ltp + slip)
            elif order.side is Side.SELL and ltp >= order.price:
                fill_price = max(order.price, ltp - slip)
        elif order.order_type in (OrderType.SL, OrderType.SL_M):
            triggered = order.order_id in self._sl_triggered
            if not triggered:
                crossed = (ltp >= order.trigger_price if order.side is Side.BUY
                           else ltp <= order.trigger_price)
                if crossed:
                    self._sl_triggered.add(order.order_id)
                    with self._lock:
                        order.status = OrderStatus.OPEN
                    triggered = True
            if triggered:
                if order.order_type == OrderType.SL_M:
                    fill_price = ltp + slip * order.side.sign
                else:  # SL: now a plain limit — fills only inside the band
                    if order.side is Side.BUY and ltp <= order.price:
                        fill_price = min(order.price, ltp + slip)
                    elif order.side is Side.SELL and ltp >= order.price:
                        fill_price = max(order.price, ltp - slip)

        if fill_price is None:
            return
        fill_price = round_to_tick(fill_price, meta.tick_size)
        with self._lock:
            if order.status.is_terminal:  # raced with a cancel
                return
            order.status = OrderStatus.COMPLETE
            order.filled_qty = order.qty
            order.avg_fill_price = fill_price
            fill = Fill(order.order_id, order.symbol, order.side, order.qty,
                        fill_price, tick.exchange_ts)
            self._fills.append(fill)
            self._apply_fill_to_position(order, fill, meta)
        logger.info("paper fill %s %s %d @ %.2f (%s)", order.side.value,
                    order.symbol, order.qty, fill_price, order.order_id)
        self._emit(order)

    def _apply_fill_to_position(self, order: Order, fill: Fill, meta: InstrumentMeta) -> None:
        key = (order.symbol, order.exchange)
        pos = self._positions.get(key)
        if pos is None:
            pos = Position(order.symbol, order.exchange, 0, 0.0,
                           order.product, 0.0, order.tag)
            self._positions[key] = pos
        signed = fill.qty * order.side.sign
        if pos.qty == 0 or (pos.qty > 0) == (signed > 0):
            # opening / adding: blend the average
            total = pos.qty + signed
            pos.avg_price = (
                (abs(pos.qty) * pos.avg_price + abs(signed) * fill.price) / abs(total)
            )
            pos.qty = total
            if order.tag:
                pos.tag = order.tag
        else:
            # reducing / flipping: realize PnL on the closed quantity
            closed = min(abs(pos.qty), abs(signed))
            direction = 1 if pos.qty > 0 else -1
            pnl = (fill.price - pos.avg_price) * closed * direction
            pos.realized_pnl += pnl
            self.day_realized_pnl += pnl
            pos.qty += signed
            if pos.qty == 0:
                pos.avg_price = 0.0
            elif (pos.qty > 0) != (direction > 0):  # flipped through zero
                pos.avg_price = fill.price

    def _emit(self, order: Order) -> None:
        if self._on_order_update is not None:
            try:
                self._on_order_update(order.copy())
            except Exception:
                logger.exception("order-update callback raised for %s", order.order_id)

    # -- introspection for tests / EOD --------------------------------------

    def get_fills(self) -> list[Fill]:
        with self._lock:
            return list(self._fills)

    def is_flat(self) -> bool:
        with self._lock:
            return all(p.qty == 0 for p in self._positions.values())
