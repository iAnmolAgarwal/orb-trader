"""Exact-quantity sizing cases, rejection paths, margin/value caps, and
option lot flooring."""

from datetime import datetime

import pytest

from config import IST, Settings
from risk_manager import Rejection, RiskManager, SizedOrderPlan
from strategy import Signal

NOW = datetime(2026, 6, 12, 10, 0, 0, tzinfo=IST)  # comfortably inside entry window


def eq_signal(entry, sl, side="LONG", tick=0.05):
    return Signal(side=side, kind="EQUITY", signal_token=1, signal_symbol="TEST",
                  entry_ref=entry, stop_loss=sl,
                  target=entry + 2 * (entry - sl), r_value=abs(entry - sl),
                  execution_symbol="TEST", execution_exchange="NSE",
                  execution_token=1, lot_size=1, tick_size=tick)


def opt_signal(entry, sl, premium, lot_size=75, side="LONG"):
    return Signal(side=side, kind="INDEX_OPTION", signal_token=2,
                  signal_symbol="NIFTYFUT", entry_ref=entry, stop_loss=sl,
                  target=entry + 2 * (entry - sl), r_value=abs(entry - sl),
                  execution_symbol="NIFTY26JUN22000CE", execution_exchange="NFO",
                  execution_token=3, lot_size=lot_size, tick_size=0.05,
                  option_premium_est=premium, underlying="NIFTY")


def rm(capital=1_000_000.0, today=None, state_dir=None, **over):
    settings = Settings(**over)
    return RiskManager(settings, capital=capital,
                       today=NOW.date() if today is None else today,
                       state_dir=state_dir)


# ---------------------------------------------------------------------------
# Equity sizing
# ---------------------------------------------------------------------------

def test_exact_equity_quantity(tmp_path):
    # risk = 1,000,000 * 1% = 10,000; per-share risk = 500-495 = 5.00
    # qty = floor(10,000 / 5) = 2,000; margin = 2,000*500*0.20 = 200,000
    plan = rm(state_dir=tmp_path).approve(eq_signal(500.0, 495.0), NOW)
    assert isinstance(plan, SizedOrderPlan)
    assert plan.qty == 2000
    assert plan.lots == 0
    assert plan.est_margin == pytest.approx(200_000.0)
    assert plan.risk_amount == pytest.approx(10_000.0)


def test_sl_distance_below_one_tick_rejected(tmp_path):
    # 0.02 rounds to 0.00 at tick 0.05
    result = rm(state_dir=tmp_path).approve(eq_signal(500.0, 499.98), NOW)
    assert isinstance(result, Rejection)
    assert "tick" in result.reason


def test_sl_distance_below_min_pct_rejected(tmp_path):
    # 0.10 < MIN_SL_PCT (0.1%) * 500 = 0.50
    result = rm(state_dir=tmp_path).approve(eq_signal(500.0, 499.90), NOW)
    assert isinstance(result, Rejection)
    assert "MIN_SL_PCT" in result.reason


def test_margin_cap_binds_before_risk_cap(tmp_path):
    # capital 10,000, risk 5% = 500; per-share risk 1.00 → risk qty 500
    # margin/share = 100*0.20 = 20; available = 10,000*0.9 = 9,000
    # margin cap qty = floor(9,000/20) = 450 < 500 → margin binds first
    plan = rm(capital=10_000.0, state_dir=tmp_path,
              risk_per_trade=0.05).approve(eq_signal(100.0, 99.0), NOW)
    assert isinstance(plan, SizedOrderPlan)
    assert plan.qty == 450
    assert "margin cap" in plan.notes
    assert plan.est_margin == pytest.approx(9_000.0)


def test_max_position_value_caps_quantity(tmp_path):
    # risk qty would be 10,000; value cap = floor(10,000 / 100) = 100
    plan = rm(state_dir=tmp_path,
              max_position_value=10_000.0).approve(eq_signal(100.0, 99.0), NOW)
    assert isinstance(plan, SizedOrderPlan)
    assert plan.qty == 100
    assert "MAX_POSITION_VALUE" in plan.notes


def test_zero_quantity_rejected(tmp_path):
    # risk = 1,000 * 1% = 10; per-share risk 100 → qty floors to 0
    result = rm(capital=1_000.0, state_dir=tmp_path).approve(
        eq_signal(5_000.0, 4_900.0), NOW)
    assert isinstance(result, Rejection)
    assert "zero" in result.reason


# ---------------------------------------------------------------------------
# Option sizing — delta-approximation, lots floor, premium-outlay cap
# ---------------------------------------------------------------------------

def test_option_lots_floored_never_rounded_up(tmp_path):
    # risk 10,000; underlying SL distance 50 × delta 0.5 = 25/unit
    # per-lot loss = 25 * 75 = 1,875 → 10,000/1,875 = 5.33 → 5 lots (NOT 6)
    plan = rm(state_dir=tmp_path).approve(opt_signal(22_000.0, 21_950.0, premium=100.0), NOW)
    assert isinstance(plan, SizedOrderPlan)
    assert plan.lots == 5
    assert plan.qty == 5 * 75
    assert plan.est_margin == pytest.approx(5 * 100.0 * 75)  # premium outlay


def test_option_below_one_lot_rejected(tmp_path):
    # risk = 100,000 * 1% = 1,000 < per-lot loss 1,875 → 0 lots
    result = rm(capital=100_000.0, state_dir=tmp_path).approve(
        opt_signal(22_000.0, 21_950.0, premium=100.0), NOW)
    assert isinstance(result, Rejection)
    assert "lot" in result.reason


def test_option_premium_outlay_cap(tmp_path):
    # capital 200,000, risk 5% = 10,000 → risk lots 5
    # premium 800 → per-lot outlay 60,000; available 180,000 → cash cap 3 lots
    plan = rm(capital=200_000.0, state_dir=tmp_path,
              risk_per_trade=0.05).approve(opt_signal(22_000.0, 21_950.0, premium=800.0), NOW)
    assert isinstance(plan, SizedOrderPlan)
    assert plan.lots == 3
    assert plan.qty == 3 * 75
    assert "premium-outlay cap" in plan.notes


def test_option_without_premium_rejected(tmp_path):
    result = rm(state_dir=tmp_path).approve(
        opt_signal(22_000.0, 21_950.0, premium=0.0), NOW)
    assert isinstance(result, Rejection)


# ---------------------------------------------------------------------------
# Defense-in-depth gates in approve()
# ---------------------------------------------------------------------------

def test_entry_cutoff_enforced_as_final_defense(tmp_path):
    late = NOW.replace(hour=14, minute=45, second=0)
    result = rm(state_dir=tmp_path).approve(eq_signal(500.0, 495.0), late)
    assert isinstance(result, Rejection)
    assert "entry window" in result.reason
    early = NOW.replace(hour=9, minute=29, second=59)
    assert isinstance(rm(state_dir=tmp_path).approve(eq_signal(500.0, 495.0), early),
                      Rejection)


def test_max_trades_per_day(tmp_path):
    mgr = rm(state_dir=tmp_path, max_trades_per_day=2)
    assert isinstance(mgr.approve(eq_signal(500.0, 495.0), NOW), SizedOrderPlan)
    assert isinstance(mgr.approve(eq_signal(500.0, 495.0), NOW), SizedOrderPlan)
    third = mgr.approve(eq_signal(500.0, 495.0), NOW)
    assert isinstance(third, Rejection)
    assert "MAX_TRADES_PER_DAY" in third.reason


def test_max_concurrent_positions(tmp_path):
    mgr = rm(state_dir=tmp_path, max_concurrent_positions=3)
    result = mgr.approve(eq_signal(500.0, 495.0), NOW, open_positions=3)
    assert isinstance(result, Rejection)
    assert "MAX_CONCURRENT_POSITIONS" in result.reason


def test_refund_unfilled_releases_slot_and_margin(tmp_path):
    mgr = rm(state_dir=tmp_path, max_trades_per_day=1)
    plan = mgr.approve(eq_signal(500.0, 495.0), NOW)
    assert isinstance(plan, SizedOrderPlan)
    assert isinstance(mgr.approve(eq_signal(500.0, 495.0), NOW), Rejection)
    mgr.refund_unfilled(plan)
    assert mgr.margin_used == 0.0
    assert isinstance(mgr.approve(eq_signal(500.0, 495.0), NOW), SizedOrderPlan)
