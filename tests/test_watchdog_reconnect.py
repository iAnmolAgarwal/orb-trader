"""Regression suite for the live watchdog/websocket reconnect path (REVIEW
finding M5; re-verifies M4).

A live paper session froze at 09:15:00: the heartbeat watchdog logged
"NO TICKS for 40s" and crashed with autobahn's
``Exception("close reason without close code")`` raised on the twisted
reactor thread, after which the feed never recovered.

Three defects, three guards here:
  1. the forced close passed a bare reason with no close code (autobahn
     rejects it) -> always send a NORMAL close code (1000);
  2. the close runs on the reactor thread, so a failure there is invisible
     to the watchdog thread's try/except and silently wedges the feed ->
     retry with backoff, log loudly, never freeze;
  3. the last pre-open tick armed the watchdog at the open against the
     natural pre-open lull -> a grace window after the open / after connect.

The adapter is built credential-free via ``object.__new__``; the Kite
client and twisted reactor are faked.
"""

import threading
import time as time_mod
from datetime import datetime

import pytest

import brokers.zerodha as zmod
from config import IST, Settings
from brokers.zerodha import TokenBucket, ZerodhaBroker


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeClock:
    """Controllable monotonic clock (patched over time_mod.monotonic)."""

    def __init__(self, t=1000.0):
        self.t = t

    def monotonic(self):
        return self.t


class FakeReactor:
    """Runs scheduled work immediately, as the reactor thread eventually
    would — lets a test observe what the dispatched call actually does."""

    def __init__(self):
        self.calls = []
        self.running = True

    def callFromThread(self, fn, *args, **kwargs):
        self.calls.append((fn, args))
        fn(*args, **kwargs)


class DeferredReactor:
    """Records dispatches WITHOUT executing them — proves work is marshalled
    onto the reactor thread rather than run inline on the watchdog thread."""

    def __init__(self):
        self.calls = []
        self.running = True

    def callFromThread(self, fn, *args, **kwargs):
        self.calls.append((fn, args))


class FakeTicker:
    """Faithfully models KiteTicker's close contract: autobahn's sendClose
    raises on a reason supplied without a close code (the production crash)."""

    MODE_FULL = "full"

    def __init__(self, connected=True):
        self.connected = connected
        self.closed = []         # (kind, code, reason)
        self.retry_stopped = False
        self.subscribed = []
        self.modes = []

    def is_connected(self):
        return self.connected

    def _close(self, code=None, reason=None):
        if reason is not None and code is None:
            raise Exception("close reason without close code")
        self.closed.append(("nudge", code, reason))
        self.connected = False

    def close(self, code=None, reason=None):
        self.retry_stopped = True          # real close() calls stop_retry()
        if reason is not None and code is None:
            raise Exception("close reason without close code")
        self.closed.append(("full", code, reason))
        self.connected = False

    def stop_retry(self):
        self.retry_stopped = True

    def subscribe(self, tokens):
        self.subscribed.append(tokens)

    def set_mode(self, mode, tokens):
        self.modes.append((mode, tokens))


def make_broker(connected=True, clock=None):
    b = object.__new__(ZerodhaBroker)
    b.settings = Settings(kite_api_key="k", ws_watchdog_secs=30)
    b._general_bucket = TokenBucket(rate=10_000.0, capacity=10_000.0)
    b._order_bucket = TokenBucket(rate=10_000.0, capacity=10_000.0)
    b._subscribed = set()
    b._sub_lock = threading.Lock()
    b._on_tick = None
    b._order_cb = None
    b._known_order_ids = set()
    b._ambiguous_sigs = set()
    b._access_token = "t"
    b.last_tick_monotonic = None
    b._connected_monotonic = None
    b._reconnect_attempts = 0
    b._next_reconnect_monotonic = 0.0
    kt = FakeTicker(connected=connected)
    b._ticker = kt
    return b, kt


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(time_mod, "sleep", lambda s: None)


MIDDAY = datetime(2026, 6, 12, 11, 0, tzinfo=IST)   # well past open + grace


# ---------------------------------------------------------------------------
# Bug 1 — the forced close must carry a valid close code (1000)
# ---------------------------------------------------------------------------

def test_forced_close_sends_valid_code_not_bare_reason(monkeypatch):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=True)
    b.last_tick_monotonic = clock.t - 120

    # the fake reproduces autobahn's contract: a bare reason is rejected.
    with pytest.raises(Exception, match="close reason without close code"):
        kt._close(None, "bare reason")

    b.check_heartbeat(MIDDAY)               # must NOT raise, unlike the bug
    assert kt.closed == [("nudge", 1000, "watchdog reconnect")]
    assert kt.closed[0][1] == 1000


def test_dead_ticker_restart_uses_valid_close_code(monkeypatch):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=False)
    b.last_tick_monotonic = clock.t - 120
    started = []
    monkeypatch.setattr(b, "_start_ticker", lambda: started.append(True))

    b.check_heartbeat(MIDDAY)
    assert kt.closed == [("full", 1000, "watchdog restart")]
    assert kt.retry_stopped is True         # auto-retry stopped before restart
    assert started == [True]                # fresh connection scheduled


# ---------------------------------------------------------------------------
# Bug 1/M4 — the reconnect is marshalled onto the reactor thread, never run
# inline on the watchdog thread
# ---------------------------------------------------------------------------

def test_reconnect_dispatched_via_reactor_not_inline(monkeypatch):
    reactor = DeferredReactor()             # records, does NOT execute
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=True)
    b.last_tick_monotonic = clock.t - 120

    b.check_heartbeat(MIDDAY)
    # nothing touched the socket inline on the watchdog thread
    assert kt.closed == []
    # exactly one dispatch, to the reconnect handler, on the reactor thread
    assert len(reactor.calls) == 1
    fn, fargs = reactor.calls[0]
    assert fn == b._reconnect_on_reactor
    # running it as the reactor thread would performs the close with code 1000
    fn(*fargs)
    assert kt.closed == [("nudge", 1000, "watchdog reconnect")]


# ---------------------------------------------------------------------------
# Bug 2 — a failing reconnect retries with backoff, logs, and never freezes
# ---------------------------------------------------------------------------

def test_failing_reconnect_retries_with_backoff_and_logs(monkeypatch, caplog):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=False)    # dead -> fresh-restart path
    b.last_tick_monotonic = clock.t - 120
    attempts = {"n": 0}

    def failing_start():                    # broker re-auth down: restart fails
        attempts["n"] += 1
        raise RuntimeError("cannot reconnect")

    monkeypatch.setattr(b, "_start_ticker", failing_start)

    with caplog.at_level("CRITICAL"):
        b.check_heartbeat(MIDDAY)           # cycle 1 — must NOT raise
    assert attempts["n"] == 1               # recovery WAS attempted
    assert b._reconnect_attempts == 1
    gate1 = b._next_reconnect_monotonic
    assert gate1 > clock.t                  # backoff gate set in the future
    assert any("FAILED" in r.message for r in caplog.records)

    # within the backoff window: no hammering, no new attempt
    b.check_heartbeat(MIDDAY)
    assert attempts["n"] == 1
    assert b._reconnect_attempts == 1

    # past the gate: another attempt, and the backoff has grown
    backoff1 = gate1 - 1000.0
    clock.t = gate1 + 1
    b.check_heartbeat(MIDDAY)
    assert attempts["n"] == 2               # loop is NOT frozen — still trying
    assert b._reconnect_attempts == 2
    backoff2 = b._next_reconnect_monotonic - clock.t
    assert backoff2 > backoff1              # exponential backoff


def test_feed_recovery_resets_backoff(monkeypatch):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=True)
    b.last_tick_monotonic = clock.t - 120
    b._reconnect_attempts = 4               # mid-recovery
    b._next_reconnect_monotonic = clock.t + 50

    # a tick arrives on the ticker thread -> recovered
    b._ws_on_ticks(None, [])
    assert b._reconnect_attempts == 0
    assert b._next_reconnect_monotonic == 0.0
    assert b.last_tick_monotonic == clock.t


def test_nudge_escalates_to_restart_after_repeated_failures(monkeypatch):
    """A socket that stays 'connected' but silent escalates from nudge to a
    full restart once the nudge budget is exhausted — no permanent wedge."""
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=True)
    b.last_tick_monotonic = clock.t - 120
    started = []
    monkeypatch.setattr(b, "_start_ticker", lambda: started.append(True))

    kinds = []
    for _ in range(zmod._WATCHDOG_NUDGE_ESCALATE + 1):
        kt.connected = True                 # the nudge never revives the feed
        b.check_heartbeat(MIDDAY)
        kinds.append(kt.closed[-1][0])
        clock.t = b._next_reconnect_monotonic + 1   # step past each backoff

    assert kinds[:zmod._WATCHDOG_NUDGE_ESCALATE] == \
        ["nudge"] * zmod._WATCHDOG_NUDGE_ESCALATE
    assert kinds[-1] == "full"              # escalated to a fresh restart
    assert started == [True]


# ---------------------------------------------------------------------------
# Bug 3 — grace window after the open / after connect (no false trigger)
# ---------------------------------------------------------------------------

def test_no_false_trigger_in_grace_window_after_open(monkeypatch):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=True)
    # exactly the production shape: last tick was a pre-open tick 40s ago,
    # silence already exceeds WS_WATCHDOG_SECS
    b.last_tick_monotonic = clock.t - 40

    # 20s into the session (< 60s grace): the pre-open lull must NOT fire it
    just_after_open = datetime(2026, 6, 12, 9, 15, 20, tzinfo=IST)
    b.check_heartbeat(just_after_open)
    assert kt.closed == []
    assert reactor.calls == []

    # well past the grace window: a real drought now arms the watchdog
    past_grace = datetime(2026, 6, 12, 9, 16, 30, tzinfo=IST)   # open + 90s
    b.check_heartbeat(past_grace)
    assert kt.closed != []


def test_no_false_trigger_right_after_connect(monkeypatch):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    clock = FakeClock(5000.0)
    monkeypatch.setattr(zmod.time_mod, "monotonic", clock.monotonic)
    b, kt = make_broker(connected=True)
    b.last_tick_monotonic = clock.t - 120
    b._connected_monotonic = clock.t - 10   # connected only 10s ago

    b.check_heartbeat(MIDDAY)               # inside the connect grace
    assert kt.closed == []

    # once the connection has had its grace, a drought arms the watchdog
    b._connected_monotonic = clock.t - (b.settings.ws_watchdog_grace_secs + 5)
    b.check_heartbeat(MIDDAY)
    assert kt.closed != []


def test_no_reconnect_outside_market_hours(monkeypatch):
    reactor = FakeReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    b, kt = make_broker(connected=True)
    b.last_tick_monotonic = time_mod.monotonic() - 120

    b.check_heartbeat(datetime(2026, 6, 12, 16, 0, tzinfo=IST))
    assert kt.closed == []


# ---------------------------------------------------------------------------
# Same bug family as M5 on the SHUTDOWN path: stop_ticker must use a valid
# close code and run on the reactor thread (it previously did close(reason=...)
# with a bare reason, inline on the engine thread).
# ---------------------------------------------------------------------------

def test_stop_ticker_uses_valid_code_via_reactor(monkeypatch):
    reactor = DeferredReactor()             # records, does NOT execute
    monkeypatch.setattr(zmod, "reactor", reactor)
    b, kt = make_broker(connected=True)

    b.stop_ticker()
    assert b._ticker is None                # detached so a second call is a no-op
    assert kt.closed == []                  # not closed inline on the engine thread
    assert len(reactor.calls) == 1          # teardown marshalled onto the reactor
    fn, fargs = reactor.calls[0]
    fn(*fargs)                              # run as the reactor thread would
    assert kt.retry_stopped is True
    assert ("full", 1000, "shutdown") in kt.closed


def test_stop_ticker_noop_when_no_ticker(monkeypatch):
    reactor = DeferredReactor()
    monkeypatch.setattr(zmod, "reactor", reactor)
    b, _ = make_broker(connected=True)
    b._ticker = None
    b.stop_ticker()                         # must not raise
    assert reactor.calls == []
