"""Zerodha Kite Connect adapter: REST (KiteConnect) + WebSocket (KiteTicker).

This is the ONLY module in the system allowed to import kiteconnect
(tests/test_architecture.py enforces it). Everything it returns is normalized
to the brokers.base contracts. Implementation realities encoded here
(spec §5.2):

- Daily tokens: the access token expires every morning; generate via
  scripts/generate_token.py (human in the loop — NO login/2FA automation).
- Bracket/cover varieties are discontinued — everything is variety="regular";
  the bracket is synthesized in order_manager.py.
- NO blind retry on place_order: a transport timeout is ambiguous (the order
  may have landed), so we re-fetch the order book and match by tag/symbol/
  side/qty before deciding. Safe calls (reads, modify, cancel) get jittered
  exponential backoff instead.
- A token-bucket throttle guards every REST call (≈3 req/s general, 5 req/s
  order ops — comfortably under Kite's 10/s, 200/min, 3,000/day caps).
  Nothing outside this adapter touches the REST client.
- KiteTicker runs threaded; on_ticks does nothing but normalize and hand the
  Tick to the registered callback (which must only enqueue). FULL mode.
  on_reconnect resubscribes; a heartbeat watchdog (checked by the engine via
  check_heartbeat) forces a reconnect when the feed goes quiet in market
  hours.
- Positions carry no tags at Zerodha; get_positions() back-fills tags
  best-effort by cross-referencing the day's tagged orders per symbol.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time as time_mod
from datetime import date, datetime
from pathlib import Path

from kiteconnect import KiteConnect, KiteTicker
from kiteconnect import exceptions as kite_ex
from requests import exceptions as req_ex
# KiteTicker runs on twisted's GLOBAL reactor in its own thread; the only
# thread-safe way into it from the engine thread is reactor.callFromThread
# (kiteconnect already depends on twisted — no new dependency).
from twisted.internet import reactor

from brokers.base import (BaseBroker, Order, OrderStatus, OrderType,
                          OrderUpdateCallback, Position, Side, Tick,
                          TickCallback)
from config import IST, MARKET_OPEN, TOKEN_FILE, in_market_hours

logger = logging.getLogger("orb.broker.zerodha")

# WebSocket close codes / watchdog backoff. autobahn REQUIRES a close code
# whenever a reason is supplied (a bare reason raises "close reason without
# close code"); 1000 is the normal-closure code, which leaves the factory's
# auto-reconnect free to re-open the socket.
_WS_CLOSE_NORMAL = 1000
# escalate from a gentle nudge to a full stop+fresh-start after this many
# consecutive failed reconnect attempts (a wedged-but-"connected" socket that
# the nudge cannot revive).
_WATCHDOG_NUDGE_ESCALATE = 3
# cap on the exponential backoff between forced reconnect attempts.
_WATCHDOG_BACKOFF_CAP_SECS = 120.0

_ORDER_TYPE_MAP = {
    OrderType.MARKET: KiteConnect.ORDER_TYPE_MARKET,
    OrderType.LIMIT: KiteConnect.ORDER_TYPE_LIMIT,
    OrderType.SL: KiteConnect.ORDER_TYPE_SL,
    OrderType.SL_M: KiteConnect.ORDER_TYPE_SLM,
}


# Exceptions after which the request MAY have reached the OMS. kiteconnect
# re-raises RAW requests exceptions on transport failures, and requests'
# Timeout/ConnectionError do NOT subclass the builtin TimeoutError/
# ConnectionError — catching only the builtins misses every real transport
# timeout (REVIEW C1). DataException is a gateway-level bad response (the
# request reached Kite's infra); NetworkException is Kite's own OMS-link
# error. After ANY of these: never assume not-placed.
_AMBIGUOUS_EXC = (kite_ex.NetworkException, kite_ex.DataException,
                  req_ex.RequestException, ConnectionError, TimeoutError)


class TokenBucket:
    """Blocking token-bucket throttle (thread-safe)."""

    def __init__(self, rate: float, capacity: float) -> None:
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.updated = time_mod.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time_mod.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait = (1.0 - self.tokens) / self.rate
            time_mod.sleep(wait)


def _with_backoff(fn, *, attempts: int = 3, base: float = 0.5, what: str = "call"):
    """Jittered exponential backoff for SAFE (idempotent) calls only."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except _AMBIGUOUS_EXC as exc:
            if attempt == attempts:
                raise
            delay = base * (2 ** (attempt - 1)) * (1 + random.random() * 0.5)
            logger.warning("%s failed (%s) — retry %d/%d in %.1fs",
                           what, exc, attempt, attempts, delay)
            time_mod.sleep(delay)


def _aware_ist(dt) -> datetime | None:
    """Kite returns naive datetimes that ARE IST wall-clock; attach the zone."""
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _norm_status(raw: str) -> OrderStatus:
    s = (raw or "").upper()
    if "COMPLETE" in s:
        return OrderStatus.COMPLETE
    if "CANCEL" in s:
        return OrderStatus.CANCELLED
    if "REJECT" in s:
        return OrderStatus.REJECTED
    if "TRIGGER" in s:
        return OrderStatus.TRIGGER_PENDING
    return OrderStatus.OPEN  # OPEN / PUT ORDER REQ RECEIVED / VALIDATION PENDING...


def _norm_order(row: dict) -> Order:
    try:
        order_type = OrderType(row.get("order_type") or "MARKET")
    except ValueError:
        # an exotic/manual order type in the SAME account's book must not
        # poison the whole fetch — the reconciliation poll depends on it
        logger.warning("unknown order_type %r on order %s — normalizing as "
                       "MARKET", row.get("order_type"), row.get("order_id"))
        order_type = OrderType.MARKET
    return Order(
        order_id=str(row.get("order_id", "")),
        symbol=row.get("tradingsymbol", ""),
        exchange=row.get("exchange", ""),
        side=Side.BUY if row.get("transaction_type") == "BUY" else Side.SELL,
        qty=int(row.get("quantity") or 0),
        order_type=order_type,
        price=float(row["price"]) if row.get("price") else None,
        trigger_price=float(row["trigger_price"]) if row.get("trigger_price") else None,
        product=row.get("product", "MIS"),
        tag=row.get("tag") or "",
        status=_norm_status(row.get("status", "")),
        filled_qty=int(row.get("filled_quantity") or 0),
        avg_fill_price=float(row.get("average_price") or 0.0),
        placed_at=_aware_ist(row.get("order_timestamp")),
        status_message=row.get("status_message") or "",
    )


# ---------------------------------------------------------------------------
# Token-file helpers — used by scripts/generate_token.py, which must NOT
# import kiteconnect itself (architecture isolation).
# ---------------------------------------------------------------------------

def build_login_url(api_key: str) -> str:
    return KiteConnect(api_key=api_key).login_url()

def exchange_request_token(api_key: str, api_secret: str, request_token: str) -> dict:
    """Human-in-the-loop step 2: swap the browser's request_token for the
    day's access token (kite.generate_session)."""
    return KiteConnect(api_key=api_key).generate_session(request_token, api_secret)

def write_token_file(access_token: str, path: Path | None = None) -> Path:
    path = path or TOKEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "access_token": access_token,
        "date": datetime.now(IST).date().isoformat(),
    }, indent=2))
    return path

def read_access_token(today: date, path: Path | None = None) -> str | None:
    """Today's access token from the token file, or None (tokens are flushed
    by Zerodha every morning — yesterday's token is garbage)."""
    path = path or TOKEN_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("date") != today.isoformat():
        logger.warning("token file %s is from %s, not today — ignoring",
                       path, data.get("date"))
        return None
    return data.get("access_token") or None


class ZerodhaBroker(BaseBroker):
    def __init__(self, settings, token_file: Path | None = None) -> None:
        if not settings.kite_api_key:
            raise RuntimeError("KITE_API_KEY missing from .env — paper mode needs "
                               "it only for the live tick feed; live mode always")
        self.settings = settings
        self.token_file = token_file or TOKEN_FILE
        access_token = settings.kite_access_token or read_access_token(
            datetime.now(IST).date(), self.token_file)
        if not access_token:
            raise RuntimeError(
                "No valid access token for today. Kite tokens expire daily — "
                "run `python scripts/generate_token.py` first (see README "
                "Morning Runbook).")
        self._access_token = access_token
        self.kite = KiteConnect(api_key=settings.kite_api_key,
                                access_token=access_token)
        self._general_bucket = TokenBucket(rate=3.0, capacity=3.0)
        self._order_bucket = TokenBucket(rate=5.0, capacity=5.0)
        self._ticker: KiteTicker | None = None
        self._subscribed: set[int] = set()
        self._sub_lock = threading.Lock()  # engine thread writes, ticker thread reads
        self._on_tick: TickCallback | None = None
        self._order_cb: OrderUpdateCallback | None = None
        self._known_order_ids: set[str] = set()
        self._ambiguous_sigs: set[tuple] = set()
        self.last_tick_monotonic: float | None = None
        # watchdog state (engine thread reads/writes; ticker thread only
        # clears on recovery — single int/float writes, GIL-atomic)
        self._connected_monotonic: float | None = None
        self._reconnect_attempts: int = 0
        self._next_reconnect_monotonic: float = 0.0

    # ------------------------------------------------------------------ REST

    def connect(self) -> None:
        self._general_bucket.acquire()
        try:
            profile = self.kite.profile()
        except kite_ex.TokenException as exc:
            raise RuntimeError(
                f"Kite rejected the access token ({exc}). Tokens expire every "
                "morning — run `python scripts/generate_token.py` and retry."
            ) from exc
        logger.info("Kite session OK for %s (%s)",
                    profile.get("user_id"), profile.get("user_name"))

    def get_margins(self) -> dict:
        self._general_bucket.acquire()
        m = _with_backoff(self.kite.margins, what="margins")
        avail = (m.get("equity") or {}).get("available") or {}
        cash = avail.get("live_balance", avail.get("cash", 0.0)) or 0.0
        return {"available_cash": float(cash), "raw": m}

    def get_ltp(self, tokens: list[int]) -> dict[int, float]:
        if not tokens:
            return {}
        self._general_bucket.acquire()
        raw = _with_backoff(lambda: self.kite.ltp(list(tokens)), what="ltp")
        out: dict[int, float] = {}
        for v in raw.values():
            try:
                out[int(v["instrument_token"])] = float(v["last_price"])
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def get_instruments(self, exchange: str) -> list[dict]:
        self._general_bucket.acquire()
        return _with_backoff(lambda: self.kite.instruments(exchange),
                             what=f"instruments({exchange})")

    def place_order(self, symbol, exchange, side, qty, order_type, price=None,
                    trigger_price=None, product="MIS", tag="") -> str:
        sig_key = (symbol, exchange, side.value, int(qty), order_type.value,
                   tag or "")
        if sig_key in self._ambiguous_sigs:
            # an earlier placement with this exact signature died ambiguously
            # and was not in the book at the time — it may have landed since.
            # Re-check before placing again, or BOTH could end up working.
            found = self._find_landed_order(symbol, side, qty, order_type, tag)
            if found is not None:
                logger.warning("earlier ambiguous placement DID land as %s — "
                               "adopting it instead of re-placing", found)
                self._ambiguous_sigs.discard(sig_key)
                self._known_order_ids.add(found)
                return found
        self._order_bucket.acquire()
        kwargs = dict(
            variety=KiteConnect.VARIETY_REGULAR,
            exchange=exchange,
            tradingsymbol=symbol,
            transaction_type=side.value,
            quantity=int(qty),
            product=product,
            order_type=_ORDER_TYPE_MAP[order_type],
            tag=tag or None,
        )
        if price is not None:
            kwargs["price"] = price
        if trigger_price is not None:
            kwargs["trigger_price"] = trigger_price
        try:
            order_id = str(self.kite.place_order(**kwargs))
        except _AMBIGUOUS_EXC as exc:
            # AMBIGUOUS failure: the order may have reached the exchange.
            # NEVER blind-retry — re-fetch the book and look for it (§5.2).
            logger.warning("place_order transport failure (%s) — checking the "
                           "order book before deciding", exc)
            time_mod.sleep(1.0)
            found = self._find_landed_order(symbol, side, qty, order_type, tag)
            if found is not None:
                logger.warning("order DID land as %s — adopting it", found)
                self._known_order_ids.add(found)
                return found
            # remember the signature: if it lands late, the next same-shaped
            # placement adopts it (and the OrderManager's poll sweeps strays)
            self._ambiguous_sigs.add(sig_key)
            raise RuntimeError(f"place_order failed and no matching order found "
                               f"in the book: {exc}") from exc
        self._known_order_ids.add(order_id)
        return order_id

    def _find_landed_order(self, symbol, side, qty, order_type, tag) -> str | None:
        try:
            rows = self.get_orders()
        except Exception:
            logger.critical("could not fetch order book while resolving an "
                            "ambiguous placement — assume NOT placed",
                            exc_info=True)
            return None
        for o in reversed(rows):  # newest last in Kite's book
            if (o.tag == tag and o.symbol == symbol and o.side == side
                    and o.qty == qty and o.order_type == order_type
                    and o.order_id not in self._known_order_ids):
                return o.order_id
        return None

    def modify_order(self, order_id, price=None, trigger_price=None, qty=None) -> None:
        self._order_bucket.acquire()
        kwargs = dict(variety=KiteConnect.VARIETY_REGULAR, order_id=order_id)
        if price is not None:
            kwargs["price"] = price
        if trigger_price is not None:
            kwargs["trigger_price"] = trigger_price
        if qty is not None:
            kwargs["quantity"] = int(qty)
        _with_backoff(lambda: self.kite.modify_order(**kwargs),
                      what=f"modify_order({order_id})")

    def cancel_order(self, order_id) -> None:
        self._order_bucket.acquire()
        _with_backoff(lambda: self.kite.cancel_order(
            variety=KiteConnect.VARIETY_REGULAR, order_id=order_id),
            what=f"cancel_order({order_id})")

    def get_orders(self) -> list[Order]:
        self._general_bucket.acquire()
        rows = _with_backoff(self.kite.orders, what="orders")
        return [_norm_order(r) for r in rows]

    def get_positions(self) -> list[Position]:
        self._general_bucket.acquire()
        raw = _with_backoff(self.kite.positions, what="positions")
        # best-effort tag back-fill: Kite positions carry no tags, so map
        # symbol -> most recent non-empty order tag from today's book
        tag_by_symbol: dict[str, str] = {}
        try:
            for o in self.get_orders():
                if o.tag:
                    tag_by_symbol[o.symbol] = o.tag
        except Exception:
            logger.warning("tag back-fill skipped: order fetch failed",
                           exc_info=True)
        out = []
        for r in raw.get("net", []):
            out.append(Position(
                symbol=r.get("tradingsymbol", ""),
                exchange=r.get("exchange", ""),
                qty=int(r.get("quantity") or 0),
                avg_price=float(r.get("average_price") or 0.0),
                product=r.get("product", "MIS"),
                realized_pnl=float(r.get("pnl") or 0.0),
                tag=tag_by_symbol.get(r.get("tradingsymbol", ""), ""),
            ))
        return out

    def get_historical_candles(self, token, interval, from_dt, to_dt):
        """5m candles for RSI warmup. The historical API is a PAID add-on —
        any failure degrades to None and the caller suppresses the RSI filter
        (spec §7.3)."""
        self._general_bucket.acquire()
        try:
            rows = self.kite.historical_data(token, from_dt, to_dt, interval)
        except Exception as exc:
            logger.warning("historical data unavailable for %s (%s) — RSI "
                           "warmup will be skipped", token, exc)
            return None
        return [{
            "ts": _aware_ist(r.get("date")),
            "open": r.get("open"), "high": r.get("high"),
            "low": r.get("low"), "close": r.get("close"),
            "volume": r.get("volume"),
        } for r in rows]

    def square_off_all(self, tag_prefix: str) -> list[str]:
        """Emergency hammer: cancel tagged working orders, market-out tagged
        positions. The orderly 15:15 routine with escalation lives in
        OrderManager — this is the last resort."""
        for o in self.get_orders():
            if o.status.is_working and o.tag.startswith(tag_prefix):
                try:
                    self.cancel_order(o.order_id)
                except Exception:
                    logger.critical("square_off_all: cancel %s failed",
                                    o.order_id, exc_info=True)
        exit_ids: list[str] = []
        for p in self.get_positions():
            if p.qty == 0 or not p.tag.startswith(tag_prefix):
                continue
            side = Side.SELL if p.qty > 0 else Side.BUY
            try:
                exit_ids.append(self.place_order(
                    p.symbol, p.exchange, side, abs(p.qty), OrderType.MARKET,
                    product=p.product, tag=tag_prefix + "EMX"))
            except Exception:
                logger.critical("square_off_all: exit for %s FAILED — manual "
                                "action required", p.symbol, exc_info=True)
        return exit_ids

    # ------------------------------------------------------------- WebSocket

    def subscribe(self, tokens: list[int], on_tick: TickCallback) -> None:
        self._on_tick = on_tick
        with self._sub_lock:
            new = [t for t in tokens if t not in self._subscribed]
            self._subscribed.update(tokens)
        if self._ticker is None:
            self._start_ticker()
        elif new and self._ticker.is_connected():
            # websocket writes must happen on the reactor thread; tokens not
            # sent here are picked up by on_connect at the next (re)connect
            kt = self._ticker
            reactor.callFromThread(kt.subscribe, new)
            reactor.callFromThread(kt.set_mode, KiteTicker.MODE_FULL, new)

    def set_order_update_callback(self, cb: OrderUpdateCallback) -> None:
        self._order_cb = cb

    def _start_ticker(self) -> None:
        kt = KiteTicker(self.settings.kite_api_key, self._access_token)
        kt.on_connect = self._ws_on_connect
        kt.on_ticks = self._ws_on_ticks
        kt.on_order_update = self._ws_on_order_update
        kt.on_reconnect = lambda ws, attempts: logger.warning(
            "KiteTicker reconnected (attempt %s) — resubscribing", attempts)
        kt.on_noreconnect = lambda ws: logger.critical(
            "KiteTicker gave up reconnecting — feed is DOWN")
        kt.on_error = lambda ws, code, reason: logger.error(
            "KiteTicker error %s: %s", code, reason)
        kt.on_close = lambda ws, code, reason: logger.warning(
            "KiteTicker closed %s: %s", code, reason)
        self._ticker = kt
        if reactor.running:
            # a previous ticker already started the global reactor: connect()
            # would call connectWS from THIS (engine) thread against the live
            # reactor — thread-unsafe in twisted. Schedule it on the reactor
            # thread instead; connect() sees reactor.running and only wires
            # the connection (no second reactor.run).
            reactor.callFromThread(kt.connect, True)
        else:
            kt.connect(threaded=True)
        logger.info("KiteTicker started (threaded), %d tokens pending subscribe",
                    len(self._subscribed))

    def _ws_on_connect(self, ws, response) -> None:
        # a fresh socket: (re)arm the connect grace and clear any in-flight
        # reconnect backoff so the watchdog judges the new connection cleanly
        self._connected_monotonic = time_mod.monotonic()
        self._reconnect_attempts = 0
        self._next_reconnect_monotonic = 0.0
        with self._sub_lock:  # the engine thread may be adding tokens right now
            tokens = list(self._subscribed)
        if tokens:
            ws.subscribe(tokens)
            ws.set_mode(KiteTicker.MODE_FULL, tokens)
            logger.info("subscribed %d tokens in FULL mode", len(tokens))

    def _ws_on_ticks(self, ws, ticks) -> None:
        # network thread: normalize + hand off ONLY; the callback enqueues
        self.last_tick_monotonic = time_mod.monotonic()
        if self._reconnect_attempts:        # a tick means the feed recovered
            self._reconnect_attempts = 0
            self._next_reconnect_monotonic = 0.0
        cb = self._on_tick
        if cb is None:
            return
        for t in ticks:
            try:
                ts = _aware_ist(t.get("exchange_timestamp")
                                or t.get("last_trade_time")) or datetime.now(IST)
                cb(Tick(
                    instrument_token=int(t["instrument_token"]),
                    ltp=float(t["last_price"]),
                    exchange_ts=ts,
                    volume_cum=t.get("volume_traded"),
                    last_qty=int(t.get("last_traded_quantity") or 0),
                ))
            except Exception:
                logger.exception("tick normalization failed: %r", t)

    def _ws_on_order_update(self, ws, data) -> None:
        if self._order_cb is None:
            return
        try:
            self._order_cb(_norm_order(data))
        except Exception:
            logger.exception("order-update normalization failed: %r", data)

    def check_heartbeat(self, now: datetime) -> None:
        """Engine calls this every loop: a silent feed in market hours beyond
        WS_WATCHDOG_SECS forces a reconnect, loudly and with backoff.

        Runs on the ENGINE thread — it only *decides*; the actual websocket
        work is marshalled onto the reactor thread (M4). A grace window after
        the open / after a (re)connect keeps the natural pre-open lull from
        false-firing the watchdog at 09:15:00 (M5)."""
        if self._ticker is None or self.last_tick_monotonic is None:
            return
        if not in_market_hours(now):
            return
        mono = time_mod.monotonic()
        # Grace: ticks lag the open and the pre-open feed is naturally quiet,
        # so the last pre-open tick must not arm the watchdog at the open; and
        # a freshly (re)connected socket needs time to re-establish/resubscribe
        # before its silence counts.
        grace = self.settings.ws_watchdog_grace_secs
        secs_since_open = (now - datetime.combine(
            now.date(), MARKET_OPEN, tzinfo=IST)).total_seconds()
        if secs_since_open < grace:
            return
        if (self._connected_monotonic is not None
                and mono - self._connected_monotonic < grace):
            return
        silent = mono - self.last_tick_monotonic
        if silent <= self.settings.ws_watchdog_secs:
            return
        if mono < self._next_reconnect_monotonic:
            return  # a recent forced reconnect is still in its backoff window

        self._reconnect_attempts += 1
        backoff = min(_WATCHDOG_BACKOFF_CAP_SECS,
                      self.settings.ws_watchdog_secs
                      * (2 ** (self._reconnect_attempts - 1)))
        self._next_reconnect_monotonic = mono + backoff
        try:
            connected = self._ticker.is_connected()
        except Exception:
            logger.exception("watchdog: is_connected() raised — treating as down")
            connected = False
        # a wedged-but-"connected" socket that a nudge can't revive escalates
        # to a full stop+fresh-start; a down socket restarts immediately
        fresh = (not connected
                 or self._reconnect_attempts > _WATCHDOG_NUDGE_ESCALATE)
        logger.critical("NO TICKS for %.0fs in market hours — forcing ticker "
                        "%s (attempt %d; backing off %.0fs before any retry)",
                        silent, "restart" if fresh else "reconnect",
                        self._reconnect_attempts, backoff)
        # ALL websocket work must run on the reactor thread (M4). callFromThread
        # only queues; an exception inside the queued call surfaces on the
        # reactor thread (NOT here), so _reconnect_on_reactor must swallow its
        # own failures — the backoff above guarantees a retry either way.
        reactor.callFromThread(self._reconnect_on_reactor, fresh)

    def _reconnect_on_reactor(self, fresh: bool) -> None:
        """Forced reconnect, executed ON the reactor thread (scheduled via
        callFromThread). MUST NOT raise: an uncaught error here is swallowed by
        twisted's runUntilCurrent and would silently wedge the feed with no
        recovery. The forced close always carries a NORMAL close code (1000) —
        a bare reason crashed autobahn ('close reason without close code') and
        the watchdog then repeated the broken close every cycle, freezing the
        feed (M5)."""
        kt = self._ticker
        if kt is None:
            return
        try:
            if not fresh:
                # connected-but-silent: drop the socket and let the factory's
                # own auto-reconnect re-open + resubscribe (KiteTicker
                # resubscribes on every non-first connect; our on_connect
                # re-sends the full token set too)
                kt._close(_WS_CLOSE_NORMAL, "watchdog reconnect")
            else:
                # down or nudges exhausted: stop the old retry machinery and
                # stand up a fresh connection — all on this (reactor) thread.
                try:
                    kt.close(_WS_CLOSE_NORMAL, "watchdog restart")
                except Exception:
                    logger.warning("watchdog: close during restart raised",
                                   exc_info=True)
                self._start_ticker()
        except Exception:
            logger.critical("watchdog forced reconnect FAILED on the reactor "
                            "thread — retrying with backoff", exc_info=True)

    def stop_ticker(self) -> None:
        kt = self._ticker
        if kt is None:
            return

        def _shutdown() -> None:
            # close() = stop_retry() + _close(1000): a NORMAL close code (M5 —
            # a bare reason crashes autobahn) and on the reactor thread (M4 —
            # the old inline close() was a cross-thread call into the reactor).
            try:
                kt.close(_WS_CLOSE_NORMAL, "shutdown")
            except Exception:
                logger.debug("ticker close during shutdown raised", exc_info=True)

        if reactor.running:
            reactor.callFromThread(_shutdown)
        else:
            _shutdown()
        self._ticker = None
