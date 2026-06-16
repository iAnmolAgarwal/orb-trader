"""run-real replay: a recording from scripts/record_ticks.py must drive the
pipeline using the RECORDED universe + date + cached dump (not the synthetic
UNIVERSE/REPLAY_DATE that scripts/replay.py `run` uses). Hermetic: the
instrument-store loader is monkeypatched so the test doesn't depend on
state/."""

import json

import pytest

import main as main_mod
from config import Settings
from data_handler import InstrumentStore
from scripts.replay import run_real_replay

TOKEN = 738561  # RELIANCE's real Kite token


def _store():
    return InstrumentStore([{
        "instrument_token": TOKEN, "tradingsymbol": "RELIANCE", "name": "RELIANCE",
        "instrument_type": "EQ", "expiry": "", "strike": 0,
        "lot_size": 1, "tick_size": 0.05, "exchange": "NSE",
    }])


def _write_recording(path):
    rows = [{"type": "meta", "real": True, "date": "2026-06-16",
             "capital": 200000.0, "symbols": {"RELIANCE": TOKEN}}]
    vol = 1000
    # ORB-window ticks (09:15–09:29) then a couple post-open ticks
    for m, px in [(15, 100.0), (20, 101.0), (25, 99.0), (29, 100.0),
                  (31, 100.0), (32, 100.0)]:
        vol += 500
        rows.append({"token": TOKEN, "ts": f"2026-06-16T09:{m:02d}:00+05:30",
                     "ltp": px, "cum": vol, "lq": 1})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_run_real_replay_uses_recorded_universe_and_date(tmp_path, monkeypatch):
    monkeypatch.setattr(main_mod, "load_instrument_store", _store)
    rec = tmp_path / "rec.jsonl"
    _write_recording(rec)

    code, engine = run_real_replay(Settings(), rec, state_dir=tmp_path)

    assert engine is not None
    assert code == 0
    # the RECORDED token is tracked — not the synthetic ALPHA/BETA universe
    assert TOKEN in engine.strategy._tracked
    assert engine.om.eod_summary()["flat"] is True


def test_run_real_replay_refuses_recording_without_symbols(tmp_path, monkeypatch):
    monkeypatch.setattr(main_mod, "load_instrument_store", _store)
    rec = tmp_path / "empty.jsonl"
    rec.write_text(json.dumps({"type": "meta", "real": True,
                               "date": "2026-06-16", "symbols": {}}) + "\n")
    code, engine = run_real_replay(Settings(), rec, state_dir=tmp_path)
    assert code == 3 and engine is None
