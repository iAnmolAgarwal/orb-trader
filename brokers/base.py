"""Broker-agnostic interface: shared dataclasses + the BaseBroker ABC.

Adapters for other brokers (Upstox, Angel One, ...) are written against the
docstring contracts below — strategy/risk/order code never sees anything
broker-specific. Keep these contracts precise.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import Callable


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"      # stop-limit (only stop type available for options)
    SL_M = "SL-M"  # stop-market (equities only at Zerodha)


class OrderStatus(str, Enum):
    OPEN = "OPEN"
    TRIGGER_PENDING = "TRIGGER PENDING"
    COMPLETE = "COMPLETE"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"

    @property
    def is_terminal(self) -> bool:
        return self in (OrderStatus.COMPLETE, OrderStatus.CANCELLED, OrderStatus.REJECTED)

    @property
    def is_working(self) -> bool:
        return not self.is_terminal


@dataclass(frozen=True)
class Tick:
    """One normalized market tick.

    exchange_ts is ALWAYS timezone-aware IST and is the only timestamp candle
    construction may use. volume_cum is the day-cumulative traded volume
    (None for instruments that don't report it, e.g. index spot); last_qty is
    the last traded quantity (informational only — never sum it for candle
    volume, the cumulative diff is the correct method).
    """
    instrument_token: int
    ltp: float
    exchange_ts: datetime
    volume_cum: int | None = None
    last_qty: int = 0

    def __post_init__(self) -> None:
        if self.exchange_ts.tzinfo is None:
            raise ValueError(f"Tick with naive exchange_ts: {self!r}")


@dataclass
class Order:
    """A broker order as this system sees it. order_id is broker-assigned and
    opaque. filled_qty/avg_fill_price update as fills arrive; status follows
    OrderStatus. tag identifies this bot's orders for reconciliation."""
    order_id: str
    symbol: str
    exchange: str
    side: Side
    qty: int
    order_type: OrderType
    price: float | None = None          # limit price (LIMIT / SL)
    trigger_price: float | None = None  # trigger (SL / SL-M)
    product: str = "MIS"
    tag: str = ""
    status: OrderStatus = OrderStatus.OPEN
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    placed_at: datetime | None = None
    status_message: str = ""

    def copy(self) -> "Order":
        return replace(self)


@dataclass
class Position:
    """Net intraday position. qty is signed (+long / -short); avg_price is the
    net average entry. tag is best-effort: Zerodha positions don't carry tags,
    so the adapter back-fills it by cross-referencing the day's tagged orders
    for the same symbol (documented limitation)."""
    symbol: str
    exchange: str
    qty: int
    avg_price: float
    product: str = "MIS"
    realized_pnl: float = 0.0
    tag: str = ""


@dataclass(frozen=True)
class Fill:
    order_id: str
    symbol: str
    side: Side
    qty: int
    price: float
    ts: datetime


@dataclass(frozen=True)
class InstrumentMeta:
    """Static contract facts, sourced ONLY from the daily instrument dump —
    never hardcoded (lot sizes and expiry rules change; spec §5.2)."""
    token: int
    symbol: str
    exchange: str
    tick_size: float = 0.05
    lot_size: int = 1
    instrument_type: str = "EQ"  # EQ / FUT / CE / PE
    expiry: str = ""             # ISO date for derivatives, "" otherwise
    strike: float = 0.0
    name: str = ""               # underlying name for derivatives


def round_to_tick(price: float, tick_size: float) -> float:
    """Round to the instrument's tick. All prices sent to any broker must
    pass through this."""
    if tick_size <= 0:
        raise ValueError(f"bad tick_size {tick_size}")
    ticks = round(price / tick_size)
    return round(ticks * tick_size, 4)


TickCallback = Callable[[Tick], None]
OrderUpdateCallback = Callable[[Order], None]


class BaseBroker(ABC):
    """Contract every adapter must honor exactly.

    Threading: subscribe() callbacks may fire on a network thread and must do
    nothing but normalize + enqueue. All other methods are called from the
    main engine thread. Order-update callbacks may fire on either thread;
    adapters must say which (PaperBroker: engine thread, synchronous;
    Zerodha: ticker thread — the engine enqueues them).
    """

    @abstractmethod
    def connect(self) -> None:
        """Authenticate / open the session. Raise a descriptive exception on
        failure (e.g. expired access token must point at generate_token.py)."""

    @abstractmethod
    def get_margins(self) -> dict:
        """Return at least {'available_cash': float} — equity-segment cash
        available for the day's capital snapshot."""

    @abstractmethod
    def get_ltp(self, tokens: list[int]) -> dict[int, float]:
        """Last traded price per instrument token. Tokens with no known price
        are omitted from the result (never invented)."""

    @abstractmethod
    def get_instruments(self, exchange: str) -> list[dict]:
        """Full instrument master for an exchange ('NSE'/'NFO'), as dicts with
        at least: instrument_token, tradingsymbol, name, instrument_type,
        expiry, strike, lot_size, tick_size, exchange."""

    @abstractmethod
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
        """Place a regular-variety order; return the broker order id.
        MUST be idempotency-safe at the call site: on a transport timeout the
        caller re-checks the order book by tag before any retry (never blind
        retry). Prices must already be tick-rounded."""

    @abstractmethod
    def modify_order(
        self,
        order_id: str,
        price: float | None = None,
        trigger_price: float | None = None,
        qty: int | None = None,
    ) -> None:
        """Modify a working order in place (used for SL trailing). Raises if
        the order is no longer working."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> None:
        """Cancel a working order. Cancelling an already-terminal order raises;
        callers treat 'already complete' as a race to handle, not an error."""

    @abstractmethod
    def get_orders(self) -> list[Order]:
        """Today's full order book (all statuses), normalized."""

    @abstractmethod
    def get_positions(self) -> list[Position]:
        """Current net intraday positions (zero-qty rows may be included)."""

    @abstractmethod
    def subscribe(self, tokens: list[int], on_tick: TickCallback) -> None:
        """Start streaming ticks for tokens. on_tick(Tick) MUST be cheap and
        non-blocking (normalize + enqueue only). Idempotent for repeat calls;
        additional tokens may be subscribed mid-session."""

    @abstractmethod
    def set_order_update_callback(self, cb: OrderUpdateCallback) -> None:
        """Register cb(Order) for near-real-time order state changes. A
        low-frequency get_orders() poll remains the reconciliation backstop."""

    @abstractmethod
    def square_off_all(self, tag_prefix: str) -> list[str]:
        """Emergency flatten: cancel every working order whose tag starts with
        tag_prefix, then place opposite marketable orders for every open
        position attributable to that prefix. Returns exit order ids. The
        ordinary 15:15 routine lives in OrderManager (escalation included) —
        this is the last-resort hammer."""

    def get_historical_candles(
        self, token: int, interval: str, from_dt: datetime, to_dt: datetime
    ) -> list[dict] | None:
        """Historical OHLCV candles (dicts: ts/open/high/low/close/volume) or
        None when unsupported/unavailable (Kite historical API is a paid
        add-on — callers MUST degrade gracefully, spec §7.3)."""
        return None
