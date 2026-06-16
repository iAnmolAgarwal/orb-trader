"""Synthetic bracket lifecycle against a scriptable MockBroker: full bracket,
trailing (activates at 1R, never loosens), target-cancels-SL-first ordering,
partial fills, square-off escalation, reconciliation."""

import itertools
from datetime import date, datetime, timedelta

import pytest

from brokers.base import (BaseBroker, Order, OrderStatus, OrderType, Position,
                          Side, Tick)
from config import IST, Settings
from data_handler import Candle
from journal import TradeJournal
from order_manager import OrderManager
from risk_manager import RiskManager
from strategy import Signal

TODAY = date(2026, 6, 12)
NOW = datetime(2026, 6, 12, 10, 0, 0, tzinfo=IST)
EQ_TOKEN, FUT_TOKEN, OPT_TOKEN = 1, 2, 3


class MockBroker(BaseBroker):
    """Scriptable broker: records every operation in order; fills happen only
    when the test calls .fill()."""

    def __init__(self):
        self.ops = []                       # ("place"|"modify"|"cancel", ...)
        self.orders: dict[str, Order] = {}
        self.ltp: dict[int, float] = {}
        self.positions: list[Position] = []
        self.cb = None
        self._seq = itertools.count(1)

    def connect(self): pass

    def get_margins(self): return {"available_cash": 1_000_000.0}

    def get_ltp(self, tokens): return {t: self.ltp[t] for t in tokens if t in self.ltp}

    def get_instruments(self, exchange): return []

    def place_order(self, symbol, exchange, side, qty, order_type, price=None,
                    trigger_price=None, product="MIS", tag=""):
        oid = f"M{next(self._seq)}"
        status = (OrderStatus.TRIGGER_PENDING
                  if order_type in (OrderType.SL, OrderType.SL_M)
                  else OrderStatus.OPEN)
        self.orders[oid] = Order(oid, symbol, exchange, side, qty, order_type,
                                 price, trigger_price, product, tag, status)
        self.ops.append(("place", oid, side, qty, order_type, price, trigger_price))
        return oid

    def modify_order(self, order_id, price=None, trigger_price=None, qty=None):
        o = self.orders[order_id]
        if o.status.is_terminal:
            raise ValueError(f"{order_id} is terminal")
        if price is not None:
            o.price = price
        if trigger_price is not None:
            o.trigger_price = trigger_price
        if qty is not None:
            o.qty = qty
        self.ops.append(("modify", order_id, price, trigger_price, qty))

    def cancel_order(self, order_id):
        o = self.orders[order_id]
        if o.status.is_terminal:
            raise ValueError(f"{order_id} is terminal")
        o.status = OrderStatus.CANCELLED
        self.ops.append(("cancel", order_id))

    def get_orders(self): return [o.copy() for o in self.orders.values()]

    def get_positions(self): return list(self.positions)

    def subscribe(self, tokens, on_tick): pass

    def set_order_update_callback(self, cb): self.cb = cb

    def square_off_all(self, tag_prefix): return []

    # -- test drivers --------------------------------------------------------

    def emit(self, order_id, status=None, filled_qty=None, avg=None):
        o = self.orders[order_id]
        if status is not None:
            o.status = status
        if filled_qty is not None:
            o.filled_qty = filled_qty
        if avg is not None:
            o.avg_fill_price = avg
        o.placed_at = NOW
        self.cb(o.copy())

    def fill(self, order_id, price, qty=None):
        o = self.orders[order_id]
        self.emit(order_id, status=OrderStatus.COMPLETE,
                  filled_qty=qty if qty is not None else o.qty, avg=price)

    def cancelled(self, order_id):
        self.emit(order_id, status=OrderStatus.CANCELLED)

    def places(self):
        return [op for op in self.ops if op[0] == "place"]

    def modifies(self):
        return [op for op in self.ops if op[0] == "modify"]


def eq_signal(entry=500.0, sl=495.0):
    r = abs(entry - sl)
    return Signal(side="LONG", kind="EQUITY", signal_token=EQ_TOKEN,
                  signal_symbol="RELIANCE", entry_ref=entry, stop_loss=sl,
                  target=entry + 2 * r, r_value=r,
                  execution_symbol="RELIANCE", execution_exchange="NSE",
                  execution_token=EQ_TOKEN, lot_size=1, tick_size=0.05)


def opt_signal():
    return Signal(side="LONG", kind="INDEX_OPTION", signal_token=FUT_TOKEN,
                  signal_symbol="NIFTY26JUNFUT", entry_ref=22_000.0,
                  stop_loss=21_950.0, target=22_100.0, r_value=50.0,
                  execution_symbol="NIFTY26JUN22000CE", execution_exchange="NFO",
                  execution_token=OPT_TOKEN, lot_size=75, tick_size=0.05,
                  option_premium_est=100.0, underlying="NIFTY")


def fut_tick(ltp, at=NOW):
    return Tick(instrument_token=FUT_TOKEN, ltp=ltp, exchange_ts=at)


def eq_tick(ltp, at=NOW):
    return Tick(instrument_token=EQ_TOKEN, ltp=ltp, exchange_ts=at)


def candle(close, token=EQ_TOKEN):
    return Candle(token=token, start=NOW, open=close, high=close,
                  low=close, close=close, volume=100)


@pytest.fixture
def env(tmp_path):
    broker = MockBroker()
    broker.ltp = {EQ_TOKEN: 500.0, FUT_TOKEN: 22_000.0, OPT_TOKEN: 100.0}
    risk = RiskManager(Settings(), capital=1_000_000.0, today=TODAY,
                       state_dir=tmp_path)
    journal = TradeJournal(tmp_path / "journal.csv")
    om = OrderManager(Settings(), broker, risk, journal, today=TODAY,
                      state_dir=tmp_path)
    broker.set_order_update_callback(om.on_order_update)
    return broker, risk, journal, om


# ---------------------------------------------------------------------------
# Full bracket lifecycle (target path) + OCO-in-software ordering
# ---------------------------------------------------------------------------

def test_full_bracket_lifecycle_target_path(env):
    broker, risk, journal, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    assert trade is not None and trade.state == "ENTRY_PLACED"

    # entry: marketable LIMIT BUY through the touch (500 + 5*0.05)
    _, entry_id, side, qty, otype, price, _trig = broker.places()[0]
    assert (side, qty, otype, price) == (Side.BUY, 2000, OrderType.LIMIT, 500.25)

    broker.fill(entry_id, 500.0)
    # hard SL rests at the broker the moment the entry fills
    assert trade.state == "MANAGING"
    _, sl_id, sl_side, sl_qty, sl_type, _p, sl_trig = broker.places()[1]
    assert (sl_side, sl_qty, sl_type, sl_trig) == (Side.SELL, 2000, OrderType.SL_M, 495.0)

    # target crossed on tick → SL cancelled FIRST, then the exit placed
    om.on_tick(eq_tick(510.10))
    cancel_idx = broker.ops.index(("cancel", sl_id))
    exit_op = broker.places()[2]
    exit_idx = broker.ops.index(exit_op)
    assert cancel_idx < exit_idx, "SL must be cancelled before the exit exists"
    assert exit_op[2] == Side.SELL and exit_op[4] == OrderType.LIMIT

    broker.fill(exit_op[1], 510.0)
    assert trade.state == "JOURNALED"
    assert trade.exit_reason == "TARGET_HIT"
    assert trade.pnl == pytest.approx((510.0 - 500.0) * 2000)
    assert risk.realized_pnl == pytest.approx(20_000 - 60)  # cost estimate debited
    assert om.is_flat()
    rows = journal.rows()
    assert len(rows) == 1
    assert rows[0]["exit_reason"] == "TARGET_HIT"
    assert float(rows[0]["r_multiple"]) == pytest.approx(2.0)


def test_sl_hit_path(env):
    broker, risk, journal, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)
    broker.fill(trade.sl_order_id, 494.9)   # stop-market slips a touch
    assert trade.state == "JOURNALED"
    assert trade.exit_reason == "SL_HIT"
    assert trade.pnl == pytest.approx((494.9 - 500.0) * 2000)


# ---------------------------------------------------------------------------
# Trailing: activates only at +1R, monotonic, never loosens
# ---------------------------------------------------------------------------

def test_trailing_activates_only_at_1R_and_never_loosens(env):
    broker, _, _, om = env
    trade = om.handle_signal(eq_signal(), NOW)   # entry 500, SL 495, R=5
    broker.fill(trade.entry_order_id, 500.0)
    sl_id = trade.sl_order_id

    om.on_candle_close(EQ_TOKEN, candle(504.99), "1m")   # +0.998R: nothing
    assert broker.modifies() == []
    assert trade.sl_level == 495.0

    om.on_candle_close(EQ_TOKEN, candle(505.00), "1m")   # exactly +1R → breakeven
    om.on_candle_close(EQ_TOKEN, candle(507.00), "1m")   # ratchet to 502
    om.on_candle_close(EQ_TOKEN, candle(506.00), "1m")   # pullback: must NOT loosen
    om.on_candle_close(EQ_TOKEN, candle(508.00), "1m")   # ratchet to 503

    triggers = [op[3] for op in broker.modifies() if op[1] == sl_id]
    assert triggers == [500.0, 502.0, 503.0]
    assert triggers == sorted(triggers), "trail must only ever tighten"
    assert trade.sl_level == 503.0
    assert broker.orders[sl_id].trigger_price == 503.0


def test_trailing_ignores_5m_candles(env):
    broker, _, _, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)
    om.on_candle_close(EQ_TOKEN, candle(507.0), "5m")
    assert broker.modifies() == []


# ---------------------------------------------------------------------------
# Partial fills
# ---------------------------------------------------------------------------

def test_partial_fill_sl_quantity_tracking(env):
    broker, _, _, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    entry_id = trade.entry_order_id

    broker.emit(entry_id, status=OrderStatus.OPEN, filled_qty=800, avg=500.0)
    sl = broker.orders[trade.sl_order_id]
    assert sl.qty == 800                       # SL covers only what's filled

    broker.emit(entry_id, status=OrderStatus.COMPLETE, filled_qty=2000, avg=500.1)
    assert broker.orders[trade.sl_order_id].qty == 2000
    assert trade.qty_filled == 2000
    assert trade.entry_avg == pytest.approx(500.1)


def test_partial_fill_remainder_cancelled_on_timeout(env):
    broker, _, _, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    entry_id = trade.entry_order_id
    broker.emit(entry_id, status=OrderStatus.OPEN, filled_qty=800, avg=500.0)

    om.on_clock(NOW + timedelta(seconds=46))   # past ENTRY_FILL_TIMEOUT_SECS=45
    assert ("cancel", entry_id) in broker.ops
    broker.cancelled(entry_id)                 # broker confirms
    assert trade.state == "MANAGING"           # keeps managing the 800 filled
    assert trade.qty_filled == 800
    assert broker.orders[trade.sl_order_id].qty == 800


def test_zero_fill_timeout_aborts_and_refunds(env):
    broker, risk, _, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    assert risk.trades_taken == 1 and risk.margin_used > 0
    om.on_clock(NOW + timedelta(seconds=46))
    broker.cancelled(trade.entry_order_id)
    assert trade.state == "ABORTED"
    assert risk.trades_taken == 0
    assert risk.margin_used == 0.0
    assert om.is_flat()


# ---------------------------------------------------------------------------
# Square-off escalation
# ---------------------------------------------------------------------------

def test_square_off_escalates_until_flat(env):
    broker, _, journal, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)
    sl_id = trade.sl_order_id

    t0 = NOW.replace(hour=15, minute=15, second=0)
    om.start_square_off("TIME_SQUAREOFF", t0)
    assert ("cancel", sl_id) in broker.ops     # resting SL pulled first
    exit1 = broker.places()[2]
    assert exit1[2] == Side.SELL and exit1[5] == pytest.approx(499.75)  # ltp - 5 ticks

    # no fill within SQUAREOFF_ESCALATION_SECS → cancel & re-place more aggressively
    om.on_clock(t0 + timedelta(seconds=21))
    assert ("cancel", exit1[1]) in broker.ops
    exit2 = broker.places()[3]
    assert exit2[5] < exit1[5]                 # strictly more aggressive sell price
    assert exit2[5] == pytest.approx(499.50)   # ltp - 2*5 ticks

    broker.fill(exit2[1], 499.5)
    assert trade.state == "JOURNALED"
    assert trade.exit_reason == "TIME_SQUAREOFF"
    assert om.is_flat()
    assert journal.rows()[0]["exit_reason"] == "TIME_SQUAREOFF"


def test_entry_rejection_logged_loudly_with_reason(env, caplog):
    """An F&O-ban / RMS reject of an entry must surface at WARNING with the
    broker's reason — not vanish into an INFO line — so 'why didn't we trade X'
    is answerable from the log."""
    broker, risk, journal, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    entry_id = trade.entry_order_id
    broker.orders[entry_id].status_message = "RMS: security in ban period"
    with caplog.at_level("WARNING", logger="orb.orders"):
        broker.emit(entry_id, status=OrderStatus.REJECTED, filled_qty=0)
    assert trade.state == "ABORTED"
    recs = [r for r in caplog.records if "REJECTED" in r.getMessage()]
    assert recs, "entry rejection must be logged at >= WARNING"
    assert recs[0].levelname == "WARNING"
    assert "ban period" in recs[0].getMessage()


def test_square_off_alert_when_not_flat(env, caplog):
    broker, _, _, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)
    t0 = NOW.replace(hour=15, minute=15, second=0)
    om.start_square_off("TIME_SQUAREOFF", t0)
    with caplog.at_level("CRITICAL", logger="orb.orders"):
        om.process_square_off(NOW.replace(hour=15, minute=18, second=1))
    assert any("NOT FLAT" in r.message for r in caplog.records)


def test_signals_ignored_during_square_off(env):
    broker, _, _, om = env
    om.start_square_off("TIME_SQUAREOFF", NOW.replace(hour=15, minute=15))
    assert om.handle_signal(eq_signal(), NOW) is None


# ---------------------------------------------------------------------------
# Index options: catastrophe stop + software underlying SL
# ---------------------------------------------------------------------------

def test_option_catastrophe_stop_and_underlying_exit(env):
    broker, _, _, om = env
    trade = om.handle_signal(opt_signal(), NOW)
    # entry: BUY 5 lots * 75 of the CE as marketable limit
    entry = broker.places()[0]
    assert (entry[2], entry[3]) == (Side.BUY, 375)
    broker.fill(entry[1], 100.0)

    # catastrophe stop rests on the PREMIUM: trigger 100*(1-0.40)=60, SL type
    cat = broker.places()[1]
    assert cat[4] == OrderType.SL
    assert cat[6] == pytest.approx(60.0)       # trigger
    assert cat[5] == pytest.approx(59.0)       # limit = trigger - 20 ticks
    assert trade.cat_trigger == pytest.approx(60.0)

    # underlying futures crosses the strategy SL → cancel cat stop, exit option
    broker.ltp[OPT_TOKEN] = 80.0
    om.on_tick(fut_tick(21_949.0))
    assert ("cancel", cat[1]) in broker.ops
    exit_op = broker.places()[2]
    assert exit_op[2] == Side.SELL
    broker.fill(exit_op[1], 79.75)
    assert trade.exit_reason == "SL_HIT"
    assert trade.pnl == pytest.approx((79.75 - 100.0) * 375)


def test_option_premium_catastrophe_fill_reason(env):
    broker, _, _, om = env
    trade = om.handle_signal(opt_signal(), NOW)
    broker.fill(trade.entry_order_id, 100.0)
    broker.fill(trade.sl_order_id, 59.5)       # cat stop filled at the broker
    assert trade.exit_reason == "CATASTROPHE"


# ---------------------------------------------------------------------------
# Startup reconciliation
# ---------------------------------------------------------------------------

def _managed_trade(env):
    broker, risk, journal, om = env
    trade = om.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)
    assert trade.state == "MANAGING"
    return broker, om, trade


def _om2(broker, tmp_path):
    risk2 = RiskManager(Settings(), capital=1_000_000.0, today=TODAY,
                        state_dir=tmp_path / "risk2")
    om2 = OrderManager(Settings(), broker, risk2,
                       TradeJournal(tmp_path / "journal2.csv"),
                       today=TODAY, state_dir=tmp_path)
    broker.set_order_update_callback(om2.on_order_update)
    return om2


def test_reconcile_adopts_live_trade(env, tmp_path):
    broker, om, trade = _managed_trade(env)
    broker.positions = [Position("RELIANCE", "NSE", 2000, 500.0, tag=trade.trade_id)]
    om2 = _om2(broker, tmp_path)
    n_places = len(broker.places())
    om2.reconcile_startup(NOW)
    assert om2.open_trade_count() == 1
    assert len(broker.places()) == n_places          # nothing new placed
    adopted = om2.trades[trade.trade_id]
    assert adopted.state == "MANAGING"
    assert adopted.sl_order_id == trade.sl_order_id  # resumes the same SL


def test_reconcile_replaces_missing_sl(env, tmp_path):
    broker, om, trade = _managed_trade(env)
    broker.positions = [Position("RELIANCE", "NSE", 2000, 500.0, tag=trade.trade_id)]
    broker.cancel_order(trade.sl_order_id)           # SL vanished while down
    om2 = _om2(broker, tmp_path)
    om2.reconcile_startup(NOW)
    new_sl = broker.places()[-1]
    assert new_sl[4] == OrderType.SL_M and new_sl[6] == 495.0
    assert om2.trades[trade.trade_id].state == "MANAGING"


def test_reconcile_finalizes_trade_closed_while_down(env, tmp_path):
    broker, om, trade = _managed_trade(env)
    broker.positions = []                            # SL filled while we were down
    om2 = _om2(broker, tmp_path)
    om2.reconcile_startup(NOW)
    t = om2.trades[trade.trade_id]
    assert t.state == "JOURNALED"
    assert t.exit_reason == "SL_HIT"
    assert om2.is_flat()


def test_reconcile_flattens_orphan_tagged_position(env, tmp_path, caplog):
    broker, _, _, om = env
    orphan_dir = tmp_path / "fresh"
    orphan_dir.mkdir()
    broker.positions = [Position("XYZ", "NSE", 100, 50.0, tag="ORB1206042")]
    om2 = OrderManager(Settings(), broker,
                       RiskManager(Settings(), capital=1_000_000.0, today=TODAY,
                                   state_dir=orphan_dir),
                       TradeJournal(orphan_dir / "j.csv"),
                       today=TODAY, state_dir=orphan_dir)
    with caplog.at_level("CRITICAL", logger="orb.orders"):
        om2.reconcile_startup(NOW)
    flatten = broker.places()[-1]
    assert (flatten[2], flatten[3], flatten[4]) == (Side.SELL, 100, OrderType.MARKET)
    assert any("ORPHANED" in r.message for r in caplog.records)
