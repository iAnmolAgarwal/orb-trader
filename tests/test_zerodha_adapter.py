"""Zerodha adapter regression tests for the money-path review (REVIEW.md
findings C1 and M4). The adapter is built without credentials via
object.__new__; the Kite client and twisted reactor are faked."""

import threading
import time as time_mod
from datetime import datetime

import pytest
import requests.exceptions as req_ex

import brokers.zerodha as zmod
from brokers.base import OrderType, Side
from config import IST, Settings
from brokers.zerodha import TokenBucket, ZerodhaBroker, _norm_order


def make_broker(fake_kite=None):
    b = object.__new__(ZerodhaBroker)
    b.settings = Settings(kite_api_key="k", ws_watchdog_secs=30)
    b.kite = fake_kite
    b._general_bucket = TokenBucket(rate=10_000.0, capacity=10_000.0)
    b._order_bucket = TokenBucket(rate=10_000.0, capacity=10_000.0)
    b._ticker = None
    b._subscribed = set()
    b._sub_lock = threading.Lock()
    b._on_tick = None
    b._order_cb = None
    b._known_order_ids = set()
    b._ambiguous_sigs = set()
    b.last_tick_monotonic = None
    b._connected_monotonic = None
    b._reconnect_attempts = 0
    b._next_reconnect_monotonic = 0.0
    b._access_token = "t"
    return b


def book_row(order_id, status="OPEN", side="SELL", qty=375, otype="LIMIT",
             tag="ORB1206001", symbol="NIFTY26JUN22000CE"):
    return {
        "order_id": order_id, "tradingsymbol": symbol, "exchange": "NFO",
        "transaction_type": side, "quantity": qty, "order_type": otype,
        "price": 80.0, "trigger_price": None, "product": "MIS", "tag": tag,
        "status": status, "filled_quantity": 0, "average_price": 0.0,
        "order_timestamp": "2026-06-12 10:00:00", "status_message": "",
    }


class FakeKite:
    def __init__(self, place_exc=None, book=None):
        self.place_exc = place_exc
        self.book = book if book is not None else []
        self.place_calls = 0

    def place_order(self, **kwargs):
        self.place_calls += 1
        if self.place_exc is not None:
            raise self.place_exc
        return f"NEW{self.place_calls}"

    def orders(self):
        return list(self.book)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(time_mod, "sleep", lambda s: None)


# ---------------------------------------------------------------------------
# C1 — kiteconnect re-raises RAW requests exceptions on transport failures;
# requests.Timeout/ConnectionError do NOT subclass the builtins, so the old
# handler never ran the order-book re-check for real timeouts.
# ---------------------------------------------------------------------------

class TestC1AmbiguousPlacement:
    def test_transport_timeout_adopts_landed_order(self):
        landed = book_row("Z42")
        kite = FakeKite(place_exc=req_ex.Timeout("read timed out"),
                        book=[landed])
        b = make_broker(kite)
        oid = b.place_order("NIFTY26JUN22000CE", "NFO", Side.SELL, 375,
                            OrderType.LIMIT, price=80.0, tag="ORB1206001")
        assert oid == "Z42"
        assert "Z42" in b._known_order_ids

    def test_connection_error_unfound_raises_and_is_remembered(self):
        kite = FakeKite(place_exc=req_ex.ConnectionError("reset"), book=[])
        b = make_broker(kite)
        with pytest.raises(RuntimeError):
            b.place_order("NIFTY26JUN22000CE", "NFO", Side.SELL, 375,
                          OrderType.LIMIT, price=80.0, tag="ORB1206001")
        assert len(b._ambiguous_sigs) == 1

    def test_retry_after_ambiguous_failure_adopts_late_lander(self):
        """The first attempt 'failed' ambiguously and was not in the book yet;
        before re-placing the same signature, the adapter must re-check and
        adopt the late-landing order instead of creating a duplicate."""
        kite = FakeKite(place_exc=req_ex.Timeout("read timed out"), book=[])
        b = make_broker(kite)
        with pytest.raises(RuntimeError):
            b.place_order("NIFTY26JUN22000CE", "NFO", Side.SELL, 375,
                          OrderType.LIMIT, price=80.0, tag="ORB1206001")
        assert kite.place_calls == 1

        kite.book.append(book_row("Z77"))      # it landed after our re-check
        kite.place_exc = None                  # transport recovered
        oid = b.place_order("NIFTY26JUN22000CE", "NFO", Side.SELL, 375,
                            OrderType.LIMIT, price=80.0, tag="ORB1206001")
        assert oid == "Z77"
        assert kite.place_calls == 1           # NO second order placed
        assert not b._ambiguous_sigs

    def test_kite_data_exception_is_treated_as_ambiguous(self):
        # reach kiteconnect through the adapter module: the architecture test
        # (rightly) forbids importing it anywhere outside brokers/
        landed = book_row("Z11")
        kite = FakeKite(place_exc=zmod.kite_ex.DataException("bad gateway"),
                        book=[landed])
        b = make_broker(kite)
        oid = b.place_order("NIFTY26JUN22000CE", "NFO", Side.SELL, 375,
                            OrderType.LIMIT, price=80.0, tag="ORB1206001")
        assert oid == "Z11"

    def test_backoff_retries_raw_requests_errors(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise req_ex.ConnectionError("reset")
            return "ok"

        assert zmod._with_backoff(flaky, what="test") == "ok"
        assert calls["n"] == 3

    def test_norm_order_survives_unknown_order_type(self):
        row = book_row("Z1")
        row["order_type"] = "WEIRD_NEW_TYPE"
        order = _norm_order(row)               # must not raise: one bad row
        assert order.order_id == "Z1"          # would poison the whole poll


# ---------------------------------------------------------------------------
# M4 — twisted is single-reactor: all websocket work (reconnects, mid-session
# subscribes) must be marshalled onto the reactor thread via callFromThread.
# ---------------------------------------------------------------------------

class FakeReactor:
    def __init__(self):
        self.calls = []
        self.running = True

    def callFromThread(self, fn, *args, **kwargs):
        self.calls.append((fn, args))
        fn(*args, **kwargs)


class FakeTicker:
    MODE_FULL = "full"

    def __init__(self, connected=True):
        self.connected = connected
        self.closed = []          # (kind, code, reason)
        self.retry_stopped = False
        self.subscribed = []
        self.modes = []

    def is_connected(self):
        return self.connected

    def _close(self, code=None, reason=None):
        # autobahn rejects a reason without a code (the M5 production crash)
        if reason is not None and code is None:
            raise Exception("close reason without close code")
        self.closed.append(("nudge", code, reason))

    def close(self, code=None, reason=None):
        self.retry_stopped = True
        if reason is not None and code is None:
            raise Exception("close reason without close code")
        self.closed.append(("full", code, reason))

    def stop_retry(self):
        self.retry_stopped = True

    def subscribe(self, tokens):
        self.subscribed.append(tokens)

    def set_mode(self, mode, tokens):
        self.modes.append((mode, tokens))


class TestM4TickerThreading:
    def test_watchdog_nudges_connected_ticker_on_reactor_thread(self, monkeypatch):
        reactor = FakeReactor()
        monkeypatch.setattr(zmod, "reactor", reactor)
        b = make_broker()
        kt = FakeTicker(connected=True)
        b._ticker = kt
        b.last_tick_monotonic = time_mod.monotonic() - 120

        now = datetime(2026, 6, 12, 11, 0, tzinfo=IST)
        b.check_heartbeat(now)
        # close carries a valid code, and is marshalled via the reactor thread
        assert ("nudge", 1000, "watchdog reconnect") in kt.closed
        assert any(fn == b._reconnect_on_reactor for fn, _ in reactor.calls)
        assert b.last_tick_monotonic is not None

    def test_watchdog_restarts_dead_ticker(self, monkeypatch):
        reactor = FakeReactor()
        monkeypatch.setattr(zmod, "reactor", reactor)
        b = make_broker()
        kt = FakeTicker(connected=False)
        b._ticker = kt
        b.last_tick_monotonic = time_mod.monotonic() - 120
        started = []
        b._start_ticker = lambda: started.append(True)

        b.check_heartbeat(datetime(2026, 6, 12, 11, 0, tzinfo=IST))
        assert ("full", 1000, "watchdog restart") in kt.closed  # retries stopped
        assert kt.retry_stopped is True
        assert started == [True]                                # fresh connection

    def test_mid_session_subscribe_goes_via_reactor(self, monkeypatch):
        reactor = FakeReactor()
        monkeypatch.setattr(zmod, "reactor", reactor)
        monkeypatch.setattr(zmod.KiteTicker, "MODE_FULL", "full", raising=False)
        b = make_broker()
        kt = FakeTicker(connected=True)
        b._ticker = kt
        b._subscribed = {1, 2}

        b.subscribe([2, 3], on_tick=lambda t: None)
        assert kt.subscribed == [[3]]                      # only the new token
        assert all(fn in (kt.subscribe, kt.set_mode) for fn, _ in reactor.calls)
        assert b._subscribed == {1, 2, 3}

    def test_no_reconnect_outside_market_hours(self, monkeypatch):
        reactor = FakeReactor()
        monkeypatch.setattr(zmod, "reactor", reactor)
        b = make_broker()
        kt = FakeTicker(connected=True)
        b._ticker = kt
        b.last_tick_monotonic = time_mod.monotonic() - 120

        b.check_heartbeat(datetime(2026, 6, 12, 16, 0, tzinfo=IST))
        assert kt.closed == []
