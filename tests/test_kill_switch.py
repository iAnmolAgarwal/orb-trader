"""Daily kill-switch: trips exactly once at -3% realized, writes the lockout
file, blocks a same-day restart, clears only on a new calendar date."""

from datetime import date, datetime, timedelta

import pytest

from config import IST, Settings
from risk_manager import (LockedOutError, Rejection, RiskManager, SizedOrderPlan,
                          check_lockout, lockout_path)
from strategy import Signal

TODAY = date(2026, 6, 12)
NOW = datetime(2026, 6, 12, 10, 0, 0, tzinfo=IST)
CAPITAL = 100_000.0  # 3% daily floor = -3,000; cost estimate 60/trade


def signal():
    return Signal(side="LONG", kind="EQUITY", signal_token=1, signal_symbol="TEST",
                  entry_ref=500.0, stop_loss=495.0, target=510.0, r_value=5.0,
                  execution_symbol="TEST", execution_exchange="NSE",
                  execution_token=1, lot_size=1, tick_size=0.05)


@pytest.fixture
def kills():
    return []


@pytest.fixture
def mgr(tmp_path, kills):
    return RiskManager(Settings(), capital=CAPITAL, today=TODAY,
                       state_dir=tmp_path, on_kill=kills.append)


def test_trips_exactly_once_on_crossing(mgr, kills, tmp_path):
    mgr.record_trade_closed(-1500.0, est_margin=0.0)   # realized -1,560
    assert not mgr.tripped and kills == []
    mgr.record_trade_closed(-1500.0, est_margin=0.0)   # realized -3,120 ≤ -3,000
    assert mgr.tripped
    assert len(kills) == 1
    assert lockout_path(tmp_path, TODAY).exists()
    # further losses must NOT re-fire the switch
    mgr.record_trade_closed(-500.0, est_margin=0.0)
    mgr.record_trade_closed(-5000.0, est_margin=0.0)
    assert len(kills) == 1


def test_profitable_day_never_trips(mgr, kills):
    for _ in range(10):
        mgr.record_trade_closed(+500.0, est_margin=0.0)
    assert not mgr.tripped and kills == []


def test_cost_estimate_is_debited(mgr):
    # gross -2,950 alone would not breach -3,000, but 60 of costs tips it over
    mgr.record_trade_closed(-2950.0, est_margin=0.0)
    assert mgr.realized_pnl == pytest.approx(-3010.0)
    assert mgr.tripped


def test_tripped_switch_rejects_new_signals(mgr):
    mgr.record_trade_closed(-4000.0, est_margin=0.0)
    result = mgr.approve(signal(), NOW)
    assert isinstance(result, Rejection)
    assert "kill switch" in result.reason


def test_lockout_blocks_same_day_restart(mgr, tmp_path):
    mgr.record_trade_closed(-4000.0, est_margin=0.0)
    record = check_lockout(TODAY, tmp_path)
    assert record is not None
    assert record["date"] == TODAY.isoformat()
    assert record["realized_pnl"] == pytest.approx(-4060.0)
    with pytest.raises(LockedOutError, match="refusing to trade"):
        RiskManager(Settings(), capital=CAPITAL, today=TODAY, state_dir=tmp_path)


def test_new_calendar_date_clears_lockout(mgr, tmp_path):
    mgr.record_trade_closed(-4000.0, est_margin=0.0)
    tomorrow = TODAY + timedelta(days=1)
    assert check_lockout(tomorrow, tmp_path) is None
    fresh = RiskManager(Settings(), capital=CAPITAL, today=tomorrow,
                        state_dir=tmp_path)  # must NOT raise
    assert not fresh.tripped
    plan = fresh.approve(signal(), NOW + timedelta(days=1))
    assert isinstance(plan, SizedOrderPlan)


def test_kill_callback_exception_does_not_break_lockout(tmp_path):
    def bad_callback(record):
        raise RuntimeError("boom")
    mgr = RiskManager(Settings(), capital=CAPITAL, today=TODAY,
                      state_dir=tmp_path, on_kill=bad_callback)
    mgr.record_trade_closed(-4000.0, est_margin=0.0)  # must not raise
    assert mgr.tripped
    assert lockout_path(tmp_path, TODAY).exists()
