"""REVIEW.md N2 regression: the strategy's per-side daily ledgers persist to
state/ on every mutation (atomic temp+rename) and reload on startup, so a
mid-day crash/restart can never grant an extra same-side entry. The ledger is
date-scoped (a new trading date starts clean); reconciliation marks adopted
sides taken even when the ledger file is missing or corrupt — conservative by
default, never permissive."""

import logging
from datetime import date, datetime, timedelta

from brokers.base import InstrumentMeta, Position
from config import IST, Settings
from data_handler import OpeningRange
from journal import TradeJournal
from order_manager import OrderManager
from risk_manager import RiskManager
from strategy import Strategy

from test_order_manager import EQ_TOKEN, MockBroker, eq_signal
from test_strategy import Sink, StubDH, c1m, TOKEN

TODAY = date(2026, 6, 12)
NOW = datetime(2026, 6, 12, 10, 0, 0, tzinfo=IST)


def ledger_path(state_dir, d=TODAY):
    return state_dir / f"strategy_ledger_{d.strftime('%Y%m%d')}.json"


def make_strategy(state_dir, today=TODAY, track=True, **settings_over):
    settings = Settings(**{"max_sl_pct": 0.05, **settings_over})
    dh = StubDH()
    sink = Sink(True)
    strat = Strategy(settings, dh, None, sink, today=today, state_dir=state_dir)
    if track:
        _track(strat, dh)
    return strat, dh, sink


def _track(strat, dh):
    strat.track_equity(InstrumentMeta(token=TOKEN, symbol="TEST", exchange="NSE"))
    strat.mark_rsi_unavailable(TOKEN)
    dh.locked.add(TOKEN)
    dh.orb[TOKEN] = OpeningRange(high=101.0, low=99.0, n_candles=15)
    dh.vwap[TOKEN] = 100.0


# ---------------------------------------------------------------------------
# Persistence across a simulated restart
# ---------------------------------------------------------------------------

def test_taken_side_survives_restart_and_blocks_same_side(tmp_path):
    strat1, _, sink1 = make_strategy(tmp_path)
    strat1.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")     # LONG taken
    assert len(sink1.calls) == 1
    assert ledger_path(tmp_path).exists()                      # flushed on mutation
    strat1.on_trade_closed(TOKEN, "LONG", "TARGET_HIT")

    strat2, _, sink2 = make_strategy(tmp_path)                 # simulated restart
    strat2.on_candle_close(TOKEN, c1m(10, 30, 102.0), "1m")    # same side again
    assert sink2.calls == []                                   # N2: must be blocked


def test_opposite_side_still_allowed_after_restart(tmp_path):
    strat1, _, _ = make_strategy(tmp_path)
    strat1.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat1.on_trade_closed(TOKEN, "LONG", "TARGET_HIT")

    strat2, _, sink2 = make_strategy(tmp_path)
    strat2.on_candle_close(TOKEN, c1m(11, 0, 98.0), "1m")      # SHORT breakdown
    assert len(sink2.calls) == 1
    assert sink2.calls[0][0].side == "SHORT"


def test_new_trading_date_starts_clean(tmp_path):
    strat1, _, _ = make_strategy(tmp_path)
    strat1.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat1.on_trade_closed(TOKEN, "LONG", "TARGET_HIT")

    strat2, _, sink2 = make_strategy(tmp_path, today=TODAY + timedelta(days=1))
    strat2.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert len(sink2.calls) == 1                # yesterday's ledger doesn't apply


def test_reentry_counter_survives_restart(tmp_path):
    strat1, _, _ = make_strategy(tmp_path, allow_reentry=True)
    strat1.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat1.on_trade_closed(TOKEN, "LONG", "SL_HIT")            # stop-out: re-entry earned

    strat2, _, sink2 = make_strategy(tmp_path, allow_reentry=True)
    strat2.on_candle_close(TOKEN, c1m(10, 5, 101.8), "1m")     # the single re-entry
    assert len(sink2.calls) == 1
    strat2.on_trade_closed(TOKEN, "LONG", "SL_HIT")

    strat3, _, sink3 = make_strategy(tmp_path, allow_reentry=True)
    strat3.on_candle_close(TOKEN, c1m(10, 10, 102.0), "1m")    # never a third
    assert sink3.calls == []


def test_aborted_refund_persists_across_restart(tmp_path):
    strat1, _, _ = make_strategy(tmp_path)
    strat1.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat1.on_trade_closed(TOKEN, "LONG", "ABORTED")           # entry never filled

    strat2, _, sink2 = make_strategy(tmp_path)
    strat2.on_candle_close(TOKEN, c1m(10, 5, 101.8), "1m")     # side was refunded
    assert len(sink2.calls) == 1


# ---------------------------------------------------------------------------
# Reconciliation: adopted positions mark the side taken — even with no ledger
# ---------------------------------------------------------------------------

def test_adoption_blocks_side_when_ledger_missing(tmp_path):
    strat, dh, sink = make_strategy(tmp_path, track=False)
    # reconciliation runs BEFORE instruments are tracked (main.py ordering)
    strat.mark_side_taken(TOKEN, "LONG")
    _track(strat, dh)
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert sink.calls == []                                    # adopted side blocked
    strat.on_candle_close(TOKEN, c1m(11, 0, 98.0), "1m")
    assert len(sink.calls) == 1 and sink.calls[0][0].side == "SHORT"


def test_corrupt_ledger_warns_and_adoption_still_blocks(tmp_path, caplog):
    ledger_path(tmp_path).write_text("{this is not json")
    with caplog.at_level(logging.WARNING, logger="orb.strategy"):
        strat, dh, sink = make_strategy(tmp_path, track=False)
    assert any("ledger" in r.message for r in caplog.records)  # degraded, not crashed
    strat.mark_side_taken(TOKEN, "LONG")
    _track(strat, dh)
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert sink.calls == []
    strat.on_candle_close(TOKEN, c1m(11, 0, 98.0), "1m")
    assert len(sink.calls) == 1 and sink.calls[0][0].side == "SHORT"


def test_reconcile_reports_adopted_sides_to_the_strategy(tmp_path):
    broker = MockBroker()
    broker.ltp = {EQ_TOKEN: 500.0}

    def om_for(risk_dir):
        risk = RiskManager(Settings(), capital=1_000_000.0, today=TODAY,
                           state_dir=risk_dir)
        return OrderManager(Settings(), broker, risk,
                            TradeJournal(risk_dir / "j.csv"),
                            today=TODAY, state_dir=tmp_path)

    om1 = om_for(tmp_path / "r1")
    broker.set_order_update_callback(om1.on_order_update)
    trade = om1.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)                   # live MANAGING trade
    broker.positions = [Position("RELIANCE", "NSE", 2000, 500.0,
                                 tag=trade.trade_id)]

    om2 = om_for(tmp_path / "r2")                              # simulated restart
    broker.set_order_update_callback(om2.on_order_update)
    adopted = []
    om2.on_trade_adopted = lambda token, side: adopted.append((token, side))
    om2.reconcile_startup(NOW)
    assert (EQ_TOKEN, "LONG") in adopted


def test_engine_wires_adoption_callback_to_the_strategy(tmp_path):
    from main import TradingEngine, WallClock
    broker = MockBroker()
    settings = Settings()
    dh = StubDH()
    risk = RiskManager(settings, capital=1_000_000.0, today=TODAY,
                       state_dir=tmp_path)
    om = OrderManager(settings, broker, risk, TradeJournal(tmp_path / "j.csv"),
                      today=TODAY, state_dir=tmp_path)
    strat = Strategy(settings, dh, None, Sink(True), today=TODAY,
                     state_dir=tmp_path)
    TradingEngine(settings, broker, dh, strat, risk, om, WallClock())
    assert om.on_trade_adopted == strat.mark_side_taken
