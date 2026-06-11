"""Integration: synthetic full-session tick files through the REAL pipeline
(DataHandler → Strategy → RiskManager → OrderManager → PaperBroker).

Asserts the Definition of Done bullets: the normal session ends flat with a
consistent journal; the losing session trips the kill switch, locks out, and
a same-day restart refuses to trade; --live refuses without the env flag."""

import pytest

import main as main_mod
from config import Settings
from risk_manager import check_lockout
from scripts.replay import (REPLAY_DATE, generate_killswitch, generate_normal,
                            run_replay)


def test_normal_session_ends_flat_with_consistent_journal(tmp_path):
    tick_file = generate_normal(tmp_path / "normal.jsonl")
    state = tmp_path / "state"
    code, engine = run_replay(Settings(), tick_file, state_dir=state,
                              journal_path=tmp_path / "journal.csv")
    assert code == 0
    assert engine.kill_record is None
    assert engine.om.is_flat()
    assert engine.broker.is_flat()

    rows = engine.om.journal.rows()
    assert len(rows) == 3
    by_symbol = {r["symbol"]: r for r in rows}
    assert by_symbol["ALPHA"]["exit_reason"] == "TARGET_HIT"
    assert by_symbol["BETA"]["exit_reason"] == "SL_HIT"
    assert by_symbol["DELTA"]["exit_reason"] == "TIME_SQUAREOFF"
    assert "GAMMA" not in by_symbol            # never left its range

    for r in rows:
        # journal-row consistency: recompute PnL from its own fields
        recomputed = ((float(r["exit_price"]) - float(r["entry_price"]))
                      * int(r["qty"]))         # all longs in this scenario
        assert recomputed == pytest.approx(float(r["pnl_rupees"]), abs=0.01)
        assert r["side"] == "LONG"
        assert r["tag"].startswith("ORB")
        assert r["entry_order_id"]
        assert r["sl_order_id"] or r["exit_order_id"]
        assert r["entry_time"] and r["exit_time"]
    assert float(by_symbol["ALPHA"]["pnl_rupees"]) > 0
    assert float(by_symbol["BETA"]["pnl_rupees"]) < 0
    assert float(by_symbol["ALPHA"]["r_multiple"]) >= 1.5   # ~2R winner

    # risk ledger reconciles with the simulated exchange: gross minus the
    # per-trade cost estimate
    assert engine.risk.realized_pnl == pytest.approx(
        engine.broker.day_realized_pnl - 3 * Settings().cost_per_trade_est,
        abs=0.01)
    # and the kill switch never came near firing
    assert check_lockout(REPLAY_DATE, state) is None
    summary = engine.om.eod_summary()
    assert summary["flat"] is True
    assert summary["trades"] == 3


def test_killswitch_session_locks_out_and_restart_refuses(tmp_path):
    tick_file = generate_killswitch(tmp_path / "kill.jsonl")
    state = tmp_path / "state"
    code, engine = run_replay(Settings(), tick_file, state_dir=state,
                              journal_path=tmp_path / "journal.csv")
    assert code == 2
    assert engine.risk.tripped
    assert engine.om.is_flat() and engine.broker.is_flat()

    rows = engine.om.journal.rows()
    assert len(rows) == 3
    assert all(r["exit_reason"] == "SL_HIT" for r in rows)
    assert all(float(r["pnl_rupees"]) < 0 for r in rows)

    lock = check_lockout(REPLAY_DATE, state)
    assert lock is not None
    assert float(lock["realized_pnl"]) <= -0.03 * 100_000.0
    assert lock["date"] == REPLAY_DATE.isoformat()

    # the same-day restart must refuse to trade outright
    code2, engine2 = run_replay(Settings(), tick_file, state_dir=state,
                                journal_path=tmp_path / "journal2.csv")
    assert code2 == 3
    assert engine2 is None
    assert not (tmp_path / "journal2.csv").exists()  # nothing traded


def test_live_flag_refused_without_env_flag(monkeypatch):
    monkeypatch.delenv("LIVE_TRADING", raising=False)
    monkeypatch.delenv("MODE", raising=False)
    assert main_mod.main(["--live"]) == 3
