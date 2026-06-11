"""Regression tests for the adversarial money-path review (see REVIEW.md).

Each test class maps to one finding ID and reproduces the exact scenario the
finding describes before asserting the fixed behavior.
"""

from datetime import timedelta

import pytest

from brokers.base import OrderStatus, OrderType, Side
from config import Settings
from journal import TradeJournal
from order_manager import OrderManager
from risk_manager import RiskManager
from tests.test_order_manager import (EQ_TOKEN, FUT_TOKEN, NOW, OPT_TOKEN,
                                      TODAY, MockBroker, _om2, candle,
                                      eq_signal, eq_tick, fut_tick, opt_signal)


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
# C3 — partially-filled SL/exit orders cancelled mid-swap must shrink the
# remaining exit quantity, never re-place the full size (reverse-position bug)
# ---------------------------------------------------------------------------

class TestC3QuantityDrift:
    def test_sl_partial_fill_inside_target_swap_shrinks_exit(self, env):
        """Option cat-stop (stop-limit) partially fills; the target swap
        cancels it; the already-placed exit must shrink to the remainder."""
        broker, _, _, om = env
        trade = om.handle_signal(opt_signal(), NOW)        # 5 lots * 75 = 375
        broker.fill(trade.entry_order_id, 100.0)
        cat_id = trade.sl_order_id

        broker.ltp[OPT_TOKEN] = 80.0
        om.on_tick(fut_tick(22_100.0))                     # target on futures
        exit_op = broker.places()[2]
        exit_id = exit_op[1]
        assert exit_op[3] == 375                           # placed before the report

        # the cancel "succeeded", but 100 had already filled at the exchange
        broker.emit(cat_id, status=OrderStatus.CANCELLED, filled_qty=100, avg=60.0)
        assert trade.qty_open == 275
        assert ("modify", exit_id, None, None, 275) in broker.ops
        assert broker.orders[exit_id].qty == 275

        broker.fill(exit_id, 80.0)                         # fills the remainder
        assert trade.state == "JOURNALED"
        blended = (100 * 60.0 + 275 * 80.0) / 375
        assert trade.exit_avg == pytest.approx(blended)
        assert trade.pnl == pytest.approx((blended - 100.0) * 375)

    def test_escalation_replaces_only_the_remainder(self, env):
        """Square-off escalation cancels a partially-filled exit; the re-placed
        exit must cover only what is still open (was: full qty -> oversell)."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)

        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)
        exit1 = broker.places()[2][1]

        om.on_clock(t0 + timedelta(seconds=21))            # escalation kicks in
        exit2 = broker.places()[3][1]
        # the cancelled exit then reports it had partially filled
        broker.emit(exit1, status=OrderStatus.CANCELLED, filled_qty=500, avg=499.0)
        assert trade.qty_open == 1500
        assert broker.orders[exit2].qty == 1500

        broker.fill(exit2, 499.0)
        assert trade.state == "JOURNALED"
        assert trade.pnl == pytest.approx((499.0 - 500.0) * 2000)
        assert trade.exit_filled == 2000

    def test_late_report_with_fills_on_both_exits_keeps_totals_right(self, env):
        """The working exit already has its own partial fills when the old
        exit's late report arrives: the modify must target qty_open PLUS the
        working order's own fills (Kite's quantity is the order TOTAL)."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)
        exit1 = broker.places()[2][1]
        om.on_clock(t0 + timedelta(seconds=21))
        exit2 = broker.places()[3][1]

        broker.emit(exit2, status=OrderStatus.OPEN, filled_qty=200, avg=499.0)
        broker.emit(exit1, status=OrderStatus.CANCELLED, filled_qty=500, avg=499.0)
        assert trade.qty_open == 1300
        assert broker.orders[exit2].qty == 1500    # 1300 open + 200 own fills

        broker.fill(exit2, 499.0)                  # completes at total 1500
        assert trade.state == "JOURNALED"
        assert trade.exit_filled == 2000
        assert trade.pnl == pytest.approx((499.0 - 500.0) * 2000)

    def test_sl_fill_during_swap_gap_cancels_working_exit(self, env):
        """Target swap raced: the SL filled the WHOLE position before the
        cancel landed. The working exit must be cancelled, not left to flip
        the position, and the trade finalizes as a stop, not a target."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        sl_id = trade.sl_order_id

        om.on_tick(eq_tick(510.10))                        # target -> swap starts
        exit_id = broker.places()[2][1]
        # SL reports COMPLETE for the full position (filled inside the gap)
        broker.emit(sl_id, status=OrderStatus.COMPLETE, filled_qty=2000, avg=495.0)
        assert ("cancel", exit_id) in broker.ops
        assert trade.state == "JOURNALED"
        assert trade.exit_reason == "SL_HIT"
        assert trade.pnl == pytest.approx((495.0 - 500.0) * 2000)
        # exactly one round trip recorded — no double finalize
        assert om.eod_summary()["trades"] == 1

    def test_entry_topup_while_exiting_grows_exit_order(self, env):
        """Late entry fills arriving after the exit was placed must grow the
        exit order so the whole position is closed."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        entry_id = trade.entry_order_id
        broker.emit(entry_id, status=OrderStatus.OPEN, filled_qty=800, avg=500.0)
        sl_id = trade.sl_order_id

        om.on_tick(eq_tick(510.10))                        # target with 800 filled
        exit_id = broker.places()[2][1]
        assert broker.orders[exit_id].qty == 800
        # remainder cancel raced: another 400 shares filled before it landed
        broker.emit(entry_id, status=OrderStatus.CANCELLED, filled_qty=1200,
                    avg=500.0)
        assert trade.qty_filled == 1200
        assert broker.orders[exit_id].qty == 1200

        broker.fill(exit_id, 510.0)
        assert trade.state == "JOURNALED"
        assert trade.pnl == pytest.approx((510.0 - 500.0) * 1200)
        assert sl_id  # silence unused warning; SL was cancelled by the swap


# ---------------------------------------------------------------------------
# C2 — a hard SL that gets REJECTED (RMS/price band) or CANCELLED externally
# leaves the position naked; equities have NO software stop fallback
# ---------------------------------------------------------------------------

class TestC2NakedSL:
    def test_sl_rejected_exits_position_immediately(self, env):
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        sl_id = trade.sl_order_id
        assert trade.state == "MANAGING"

        broker.emit(sl_id, status=OrderStatus.REJECTED)
        assert trade.state == "EXIT_PENDING"
        exit_op = broker.places()[-1]
        assert (exit_op[2], exit_op[3], exit_op[4]) == (Side.SELL, 2000,
                                                        OrderType.LIMIT)
        broker.fill(exit_op[1], 499.0)
        assert trade.state == "JOURNALED"
        assert trade.exit_reason == "SL_REJECTED"

    def test_sl_cancelled_externally_is_replaced(self, env):
        """Operator fat-fingers the SL away in the Kite app: the bot must
        re-arm crash protection, exactly like startup reconciliation does."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        old_sl = trade.sl_order_id

        broker.cancelled(old_sl)                # CANCELLED update, NOT ours
        assert trade.state == "MANAGING"
        assert trade.sl_order_id is not None and trade.sl_order_id != old_sl
        new_sl = broker.places()[-1]
        assert (new_sl[3], new_sl[4], new_sl[6]) == (2000, OrderType.SL_M, 495.0)

    def test_own_swap_cancel_does_not_replace_sl(self, env):
        """The target swap's own cancel must NOT trigger the re-arm path."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        sl_id = trade.sl_order_id

        om.on_tick(eq_tick(510.10))             # swap: cancel SL, place exit
        n_places = len(broker.places())
        broker.emit(sl_id, status=OrderStatus.CANCELLED)   # broker confirms
        assert len(broker.places()) == n_places            # no new SL
        assert trade.state == "EXIT_PENDING"


# ---------------------------------------------------------------------------
# C6 — square-off on an unfilled entry: a cancel is only a request receipt.
# Aborting immediately turned an in-flight fill into an untracked naked
# position (terminal trades ignore all further updates).
# ---------------------------------------------------------------------------

class TestC6AbortRace:
    def test_cancel_success_then_fill_is_adopted_and_exited(self, env):
        """Cancel 'succeeds' (request accepted) but the fill had already won
        the race at the exchange: the trade must adopt the fill and exit it,
        not sit ABORTED while the position rides."""
        broker, risk, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        assert trade.state == "ENTRY_PLACED"

        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)
        assert ("cancel", trade.entry_order_id) in broker.ops
        assert trade.state != "ABORTED"          # cancel receipt != no fill

        broker.fill(trade.entry_order_id, 500.0)  # the fill wins the race
        assert trade.qty_filled == 2000
        # square-off is active: straight to a marketable exit, no resting SL
        exit_op = broker.places()[-1]
        assert (exit_op[2], exit_op[3], exit_op[4]) == (Side.SELL, 2000,
                                                        OrderType.LIMIT)
        assert trade.state == "EXIT_PENDING"
        broker.fill(exit_op[1], 499.5)
        assert trade.state == "JOURNALED"
        assert trade.exit_reason == "TIME_SQUAREOFF"
        assert risk.trades_taken == 1            # never wrongly refunded

    def test_cancel_raced_terminal_defers_to_update(self, env):
        """cancel_order raising (order already terminal) must not abort —
        the authoritative entry update decides."""
        broker, risk, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        # simulate 'already terminal at the broker' so the cancel raises
        broker.orders[trade.entry_order_id].status = OrderStatus.COMPLETE

        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)
        assert trade.state == "ENTRY_PLACED"     # deferred, not ABORTED

        broker.emit(trade.entry_order_id, status=OrderStatus.COMPLETE,
                    filled_qty=2000, avg=500.0)
        assert trade.state == "EXIT_PENDING"     # adopted and exiting
        assert risk.trades_taken == 1

    def test_confirmed_cancel_with_no_fill_still_aborts(self, env):
        """The authoritative CANCELLED update with zero fill must still abort
        and refund — deferral never strands a dead trade."""
        broker, risk, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)
        broker.cancelled(trade.entry_order_id)   # broker confirms: no fill
        assert trade.state == "ABORTED"
        assert risk.trades_taken == 0


# ---------------------------------------------------------------------------
# C4 — crash windows: reconciliation only adopted state == MANAGING. A crash
# between entry placement and SL placement (ENTRY_PLACED / ENTRY_FILLED /
# SL_PLACED) or during an exit (EXIT_PENDING) left fills made while we were
# down without protection, and completed exits unfinalized.
# ---------------------------------------------------------------------------

class TestC4CrashWindows:
    def test_entry_filled_while_down_gets_protective_sl(self, env, tmp_path):
        from brokers.base import Position
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        assert trade.state == "ENTRY_PLACED"     # persisted; process "dies" here

        # while down: the entry filled at the exchange
        entry = broker.orders[trade.entry_order_id]
        entry.status = OrderStatus.COMPLETE
        entry.filled_qty = 2000
        entry.avg_fill_price = 500.0
        broker.positions = [Position("RELIANCE", "NSE", 2000, 500.0,
                                     tag=trade.trade_id)]

        om2 = _om2(broker, tmp_path)
        n_places = len(broker.places())
        om2.reconcile_startup(NOW)

        adopted = om2.trades[trade.trade_id]
        assert adopted.state == "MANAGING"
        assert adopted.qty_filled == 2000
        new_orders = broker.places()[n_places:]
        assert len(new_orders) == 1              # exactly one new order: the SL
        assert (new_orders[0][3], new_orders[0][4], new_orders[0][6]) == (
            2000, OrderType.SL_M, 495.0)
        assert adopted.sl_order_id == new_orders[0][1]

    def test_exit_completed_while_down_is_finalized(self, env, tmp_path):
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        om.on_tick(eq_tick(510.10))              # target -> exit placed
        assert trade.state == "EXIT_PENDING"     # process "dies" here
        exit_id = trade.exit_order_id

        # while down: the exit filled
        broker.orders[exit_id].status = OrderStatus.COMPLETE
        broker.orders[exit_id].filled_qty = 2000
        broker.orders[exit_id].avg_fill_price = 510.0
        broker.positions = []

        om2 = _om2(broker, tmp_path)
        om2.reconcile_startup(NOW)
        t = om2.trades[trade.trade_id]
        assert t.state == "JOURNALED"
        assert t.exit_reason == "TARGET_HIT"
        assert t.pnl == pytest.approx((510.0 - 500.0) * 2000)
        assert om2.is_flat()


# ---------------------------------------------------------------------------
# C5 — Kite postbacks are best-effort: a missed COMPLETE stranded the trade
# forever (escalation "assuming fill" never finalized; EXIT_PENDING all day).
# The clock now polls the order book as a reconciliation backstop.
# ---------------------------------------------------------------------------

class TestC5PollBackstop:
    def test_missed_exit_complete_is_picked_up_by_poll(self, env):
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        om.on_tick(eq_tick(510.10))
        exit_id = trade.exit_order_id

        # the postback is LOST: the book knows, the websocket never said
        broker.orders[exit_id].status = OrderStatus.COMPLETE
        broker.orders[exit_id].filled_qty = 2000
        broker.orders[exit_id].avg_fill_price = 510.0

        om.on_clock(NOW + timedelta(seconds=1))
        assert trade.state == "JOURNALED"
        assert trade.pnl == pytest.approx((510.0 - 500.0) * 2000)

    def test_missed_sl_fill_is_picked_up_by_poll(self, env):
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        sl_id = trade.sl_order_id
        broker.orders[sl_id].status = OrderStatus.COMPLETE
        broker.orders[sl_id].filled_qty = 2000
        broker.orders[sl_id].avg_fill_price = 494.9

        om.on_clock(NOW + timedelta(seconds=1))
        assert trade.state == "JOURNALED"
        assert trade.exit_reason == "SL_HIT"

    def test_stray_working_order_with_live_tag_is_cancelled(self, env):
        """A late-landing duplicate (ambiguous placement that 'failed' but
        reached the exchange) carries our tag but is unknown to the index —
        the poll must kill it before it can double-fill."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)

        stray = broker.place_order("RELIANCE", "NSE", Side.SELL, 2000,
                                   OrderType.LIMIT, price=499.0,
                                   tag=trade.trade_id)
        om.on_clock(NOW + timedelta(seconds=1))
        assert ("cancel", stray) in broker.ops
        assert trade.state == "MANAGING"         # the real trade is untouched

    def test_poll_is_throttled(self, env):
        broker, _, _, om = env
        om.handle_signal(eq_signal(), NOW)
        om.on_clock(NOW + timedelta(seconds=1))
        n_after_first = sum(1 for op in broker.ops if op[0] == "place")
        calls = {"n": 0}
        orig = broker.get_orders
        broker.get_orders = lambda: calls.__setitem__("n", calls["n"] + 1) or orig()
        om.on_clock(NOW + timedelta(seconds=2))   # within ORDER_POLL_SECS
        assert calls["n"] == 0
        om.on_clock(NOW + timedelta(seconds=7))   # past the interval
        assert calls["n"] == 1
        assert sum(1 for op in broker.ops if op[0] == "place") == n_after_first


# ---------------------------------------------------------------------------
# M2 — a COMPLETE update carrying average_price=0 produced
# pnl = (0 - entry) * qty: a phantom seven-figure loss that tripped the
# kill switch and wrote a lockout file for the whole day.
# ---------------------------------------------------------------------------

class TestM2MissingAveragePrice:
    def test_exit_complete_with_zero_avg_uses_ltp_not_zero(self, env):
        broker, risk, journal, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)
        broker.ltp[EQ_TOKEN] = 510.10
        om.on_tick(eq_tick(510.10))
        exit_id = trade.exit_order_id

        broker.emit(exit_id, status=OrderStatus.COMPLETE, filled_qty=2000,
                    avg=0.0)                       # broker sent no price
        assert trade.state == "JOURNALED"
        assert trade.exit_avg == pytest.approx(510.10)
        assert trade.pnl == pytest.approx((510.10 - 500.0) * 2000)
        assert not risk.tripped                    # no phantom kill switch

    def test_entry_fill_with_zero_avg_uses_ltp_for_cat_stop(self, env):
        broker, _, _, om = env
        trade = om.handle_signal(opt_signal(), NOW)
        broker.fill(trade.entry_order_id, 0.0)     # fill with missing avg
        assert trade.entry_avg == pytest.approx(100.0)   # option LTP
        # catastrophe trigger derived from LTP, not from zero
        assert trade.cat_trigger == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# M3 — escalation aggression multiplied the limit offset without bound: a
# cheap option's sell price went to zero/negative after a few attempts and
# every re-placement was rejected — never flat until the 15:25 hammer.
# ---------------------------------------------------------------------------

class TestM3PriceClamp:
    def test_escalated_sell_price_never_goes_nonpositive(self, env):
        broker, _, _, om = env
        broker.ltp[OPT_TOKEN] = 5.0                 # cheap option premium
        for aggression in (1, 5, 50, 500):
            px = om._marketable_price(OPT_TOKEN, Side.SELL, 0.05, 5.0,
                                      aggression)
            assert px >= 0.05, f"aggression {aggression} produced {px}"
        # the clamp still prices THROUGH the touch (marketable)
        assert om._marketable_price(OPT_TOKEN, Side.SELL, 0.05, 5.0, 50) < 5.0

    def test_escalated_buy_price_stays_near_the_touch(self, env):
        broker, _, _, om = env
        broker.ltp[EQ_TOKEN] = 500.0
        px = om._marketable_price(EQ_TOKEN, Side.BUY, 0.05, 500.0, 1000)
        assert px <= 500.0 * 1.11                   # ~band-safe, not 500+250

    def test_normal_aggression_prices_unchanged(self, env):
        broker, _, _, om = env
        broker.ltp[EQ_TOKEN] = 500.0
        assert om._marketable_price(EQ_TOKEN, Side.SELL, 0.05, 500.0, 1) == 499.75
        assert om._marketable_price(EQ_TOKEN, Side.SELL, 0.05, 500.0, 2) == 499.50


# ---------------------------------------------------------------------------
# M1 — process_square_off only iterated EXIT_PENDING trades: anything stuck
# pre-exit (an SL cancel that raced or failed when square-off started) was
# never retried and stayed open until the 15:25 emergency hammer.
# ---------------------------------------------------------------------------

class TestM1SquareOffStuckTrades:
    def test_stuck_managing_trade_is_retried(self, env):
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)

        orig_cancel = broker.cancel_order
        calls = {"n": 0}

        def flaky_cancel(order_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("transient network error")
            return orig_cancel(order_id)

        broker.cancel_order = flaky_cancel
        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)
        assert trade.state == "MANAGING"         # first attempt failed
        assert trade.exit_order_id is None

        om.on_clock(t0 + timedelta(seconds=1))   # escalation pass retries
        assert trade.state == "EXIT_PENDING"
        assert trade.exit_order_id is not None
        broker.fill(trade.exit_order_id, 499.5)
        assert trade.state == "JOURNALED"
        assert trade.exit_reason == "TIME_SQUAREOFF"

    def test_retry_is_paced_by_escalation_interval(self, env):
        """The retry must not hammer the broker every 0.25s clock pass."""
        broker, _, _, om = env
        trade = om.handle_signal(eq_signal(), NOW)
        broker.fill(trade.entry_order_id, 500.0)

        calls = {"n": 0}

        def dead_cancel(order_id):
            calls["n"] += 1
            raise ConnectionError("network down")

        broker.cancel_order = dead_cancel
        t0 = NOW.replace(hour=15, minute=15, second=0)
        om.start_square_off("TIME_SQUAREOFF", t0)          # attempt 1
        om.process_square_off(t0 + timedelta(seconds=1))   # prompt first retry
        assert calls["n"] == 2
        om.process_square_off(t0 + timedelta(seconds=5))   # inside the interval
        om.process_square_off(t0 + timedelta(seconds=10))
        assert calls["n"] == 2                             # paced, not hammered
        om.process_square_off(t0 + timedelta(seconds=21))  # interval elapsed
        assert calls["n"] == 3
        assert trade.state == "MANAGING"                   # still down, still trying
