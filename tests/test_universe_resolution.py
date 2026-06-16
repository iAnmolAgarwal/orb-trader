"""Universe resolution must make a silent shrink impossible to miss
(PREFLIGHT Part A): a watchlist symbol that fails to resolve (delisting,
rename like TATAMOTORS->TMPV, typo, F&O ban) used to be a lone WARNING that
quietly reduced the traded set. Now it emits a loud summary, and an operator
can set a hard floor (WATCHLIST_MIN_RESOLVED) that refuses to start."""

from datetime import datetime

import pytest

from config import IST, Settings
from data_handler import InstrumentStore
from main import UniverseError, resolve_universe

TODAY = datetime(2026, 6, 16, tzinfo=IST).date()


def make_store(symbols):
    rows = [{
        "instrument_token": i, "tradingsymbol": s, "name": s,
        "instrument_type": "EQ", "expiry": "", "strike": 0,
        "lot_size": 1, "tick_size": 0.05, "exchange": "NSE",
    } for i, s in enumerate(symbols, start=1)]
    return InstrumentStore(rows)


class StubStrategy:
    def __init__(self):
        self.tracked = []

    def track_equity(self, meta):
        self.tracked.append(meta.symbol)

    def track_index_future(self, underlying, fut):
        pass


class StubBroker:           # deliberately NOT a PaperBroker
    pass


class StubEngine:
    def __init__(self):
        self.strategy = StubStrategy()
        self.broker = StubBroker()


def settings_with(watchlist, min_resolved=0):
    return Settings(watchlist=tuple(watchlist), enable_index_options=False,
                    watchlist_min_resolved=min_resolved)


def test_all_resolve_logs_clean_summary(caplog):
    eng = StubEngine()
    store = make_store(["RELIANCE", "INFY", "TCS"])
    s = settings_with(["RELIANCE", "INFY", "TCS"])
    with caplog.at_level("INFO"):
        tokens = resolve_universe(eng, store, s, TODAY)
    assert len(tokens) == 3
    assert eng.strategy.tracked == ["RELIANCE", "INFY", "TCS"]
    assert any("all 3 equities resolved" in r.message for r in caplog.records)


def test_skipped_symbol_warns_loudly_and_shrinks(caplog):
    eng = StubEngine()
    store = make_store(["RELIANCE", "INFY"])          # TMPV missing from dump
    s = settings_with(["RELIANCE", "TMPV", "INFY"])
    with caplog.at_level("WARNING"):
        tokens = resolve_universe(eng, store, s, TODAY)
    assert len(tokens) == 2                            # silent shrink, but now loud
    shrink = [r for r in caplog.records if "WATCHLIST SHRANK" in r.message]
    assert shrink and "TMPV" in shrink[0].message
    assert shrink[0].levelname == "WARNING"


def test_strict_mode_refuses_below_floor():
    eng = StubEngine()
    store = make_store(["RELIANCE", "INFY"])           # only 2 of 4 resolve
    s = settings_with(["RELIANCE", "INFY", "GONE1", "GONE2"], min_resolved=3)
    with pytest.raises(UniverseError) as exc:
        resolve_universe(eng, store, s, TODAY)
    assert "below" in str(exc.value) and "GONE1" in str(exc.value)


def test_strict_mode_passes_exactly_at_floor():
    eng = StubEngine()
    store = make_store(["RELIANCE", "INFY"])
    s = settings_with(["RELIANCE", "INFY", "GONE1"], min_resolved=2)
    tokens = resolve_universe(eng, store, s, TODAY)    # 2 >= 2, no raise
    assert len(tokens) == 2


def test_floor_zero_is_disabled_by_default():
    eng = StubEngine()
    store = make_store([])                             # nothing resolves
    s = settings_with(["GONE1", "GONE2"])              # min_resolved default 0
    tokens = resolve_universe(eng, store, s, TODAY)    # no floor -> no raise
    assert tokens == []
