"""Strategy rules under scripted candle sequences: breakout+VWAP+RSI signal,
each filter blocking, time gating, one-trade-per-side, re-entry, ORB sanity
filter, the options translation, and the anti-lookahead guarantee (no signal
from a forming candle — proven against the real DataHandler)."""

from datetime import datetime

import pytest

from brokers.base import InstrumentMeta, Tick
from config import IST, Settings
from data_handler import Candle, DataHandler, OpeningRange
from strategy import Signal, Strategy

TOKEN = 1
FUT_TOKEN = 2
OPT_TOKEN = 3
TODAY = datetime(2026, 6, 12, tzinfo=IST).date()


def ts(h, m, s=0):
    return datetime(2026, 6, 12, h, m, s, tzinfo=IST)


def c1m(h, m, close, token=TOKEN):
    return Candle(token=token, start=ts(h, m), open=close, high=close,
                  low=close, close=close, volume=1000)


class StubDH:
    """Hand-settable VWAP/ORB source so candle sequences can be scripted."""

    def __init__(self):
        self.vwap = {}
        self.orb = {}
        self.locked = set()

    def get_vwap(self, token): return self.vwap.get(token)

    def get_opening_range(self, token): return self.orb.get(token)

    def orb_locked(self, token): return token in self.locked


class Sink:
    def __init__(self, accept=True):
        self.accept = accept
        self.calls = []

    def __call__(self, signal, eval_time):
        self.calls.append((signal, eval_time))
        return object() if self.accept else None


def make_strategy(accept=True, store=None, ltp=None, **settings_over):
    settings = Settings(**{"max_sl_pct": 0.05, **settings_over})
    dh = StubDH()
    sink = Sink(accept)
    strat = Strategy(settings, dh, store, sink,
                     ltp_lookup=ltp or (lambda token: None), today=TODAY)
    strat.track_equity(InstrumentMeta(token=TOKEN, symbol="TEST", exchange="NSE"))
    strat.mark_rsi_unavailable(TOKEN)
    dh.locked.add(TOKEN)
    dh.orb[TOKEN] = OpeningRange(high=101.0, low=99.0, n_candles=15)
    dh.vwap[TOKEN] = 100.0
    return strat, dh, sink


# ---------------------------------------------------------------------------
# Core entry rules
# ---------------------------------------------------------------------------

def test_long_breakout_vwap_rsi_ok_emits_signal():
    strat, dh, sink = make_strategy()
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert len(sink.calls) == 1
    sig, eval_time = sink.calls[0]
    assert sig.side == "LONG" and sig.kind == "EQUITY"
    assert sig.entry_ref == 101.6
    assert sig.stop_loss == 99.0            # opposite ORB boundary (cap not binding)
    assert sig.r_value == pytest.approx(2.6)
    assert sig.target == pytest.approx(101.6 + 2 * 2.6)
    assert eval_time == ts(10, 1)           # the candle's CLOSE time


def test_short_breakdown_emits_signal():
    strat, dh, sink = make_strategy()
    strat.on_candle_close(TOKEN, c1m(10, 0, 98.4), "1m")
    (sig, _), = sink.calls
    assert sig.side == "SHORT"
    assert sig.stop_loss == 101.0
    assert sig.target == pytest.approx(98.4 - 2 * 2.6)


def test_close_inside_range_no_signal():
    strat, dh, sink = make_strategy()
    strat.on_candle_close(TOKEN, c1m(10, 0, 100.9), "1m")  # below orb_high
    assert sink.calls == []


def test_max_sl_pct_cap_is_the_sl_when_it_binds():
    strat, dh, sink = make_strategy(max_sl_pct=0.015)
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    (sig, _), = sink.calls
    # capped: 101.6 - 0.015*101.6 = 100.076 → tick-rounded to 100.10
    assert sig.stop_loss == pytest.approx(100.10)
    assert sig.r_value == pytest.approx(1.50)
    assert sig.target == pytest.approx(101.6 + 3.0)


def test_vwap_wrong_side_blocks_both_directions():
    strat, dh, sink = make_strategy()
    dh.vwap[TOKEN] = 102.0
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")  # breakout but < VWAP
    assert sink.calls == []
    dh.vwap[TOKEN] = 97.0
    strat.on_candle_close(TOKEN, c1m(10, 1, 98.4), "1m")   # breakdown but > VWAP
    assert sink.calls == []


def test_vwap_unavailable_blocks():
    strat, dh, sink = make_strategy()
    del dh.vwap[TOKEN]
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert sink.calls == []


def test_signal_log_carries_breakout_bar_ohlcv_and_margin(caplog):
    """Signal-layer forensics (SIGNAL-2): every generated signal must log the
    breakout bar's O/H/L/V and the breakout margin so signal quality (volume
    conviction, wick rejection, margin) is auditable post-hoc."""
    strat, dh, sink = make_strategy()
    bar = Candle(token=TOKEN, start=ts(10, 0), open=101.20, high=101.80,
                 low=101.00, close=101.60, volume=5000)
    with caplog.at_level("INFO", logger="orb.strategy"):
        strat.on_candle_close(TOKEN, bar, "1m")
    assert len(sink.calls) == 1
    msg = next(r.getMessage() for r in caplog.records if "SIGNAL LONG" in r.getMessage())
    for token in ("bar O101.20", "H101.80", "L101.00", "V5000", "margin +0.60"):
        assert token in msg, f"missing {token!r} in: {msg}"


def _bar(close, h=None, l=None, o=None, vol=1000, m=0):
    o = close if o is None else o
    h = close if h is None else h
    l = close if l is None else l
    return Candle(token=TOKEN, start=ts(10, m), open=o, high=h, low=l,
                  close=close, volume=vol)


# ---------------------------------------------------------------------------
# Signal-quality entry filters (SIGNAL-1) — all default OFF (existing tests
# above prove default behavior is unchanged); each gate blocks when enabled.
# ---------------------------------------------------------------------------

def test_breakout_margin_pct_filter_blocks_thin_breakout():
    strat, dh, sink = make_strategy(breakout_min_margin_pct=0.001)  # 0.1%
    strat.on_candle_close(TOKEN, _bar(101.05, m=0), "1m")   # margin 0.05/101.05=0.05% < 0.1%
    assert sink.calls == []
    strat.on_candle_close(TOKEN, _bar(101.60, m=1), "1m")   # margin 0.59% >= 0.1%
    assert len(sink.calls) == 1


def test_breakout_range_frac_filter_blocks_shallow_breakout():
    strat, dh, sink = make_strategy(breakout_min_range_frac=0.25)  # ORB range = 2.0
    strat.on_candle_close(TOKEN, _bar(101.30, m=0), "1m")   # margin 0.30 < 0.25*2.0=0.50
    assert sink.calls == []
    strat.on_candle_close(TOKEN, _bar(101.60, m=1), "1m")   # margin 0.60 >= 0.50
    assert len(sink.calls) == 1


def test_volume_filter_blocks_low_volume_breakout():
    strat, dh, sink = make_strategy(breakout_volume_mult=1.5)
    dh.orb[TOKEN] = OpeningRange(high=101.0, low=99.0, n_candles=15, avg_volume=10000)
    strat.on_candle_close(TOKEN, _bar(101.60, vol=5000, m=0), "1m")    # 5000 < 1.5*10000
    assert sink.calls == []
    strat.on_candle_close(TOKEN, _bar(101.70, vol=20000, m=1), "1m")   # 20000 >= 15000
    assert len(sink.calls) == 1


def test_body_filter_blocks_wick_rejection():
    strat, dh, sink = make_strategy(breakout_min_body_frac=0.66)
    # breakout bar closes near its low with a big upper wick → rejection
    strat.on_candle_close(TOKEN, _bar(101.55, h=102.0, l=101.50, o=101.6, m=0), "1m")
    assert sink.calls == []                              # body frac 0.10 < 0.66
    # decisive bar: closes near its high
    strat.on_candle_close(TOKEN, _bar(101.60, h=101.70, l=101.0, o=101.1, m=1), "1m")
    assert len(sink.calls) == 1                          # body frac 0.86 >= 0.66


def test_synthetic_candle_never_triggers_entry():
    """A feed gap synthesizes zero-volume 1m candles that repeat the last real
    close (data_handler._synthesize). Acting on one would open a position at a
    stale price with no fresh tick confirmation — entries must require a real,
    volume-bearing candle (trailing is already guarded the same way)."""
    strat, dh, sink = make_strategy()
    # arm with a real, inside-range candle (locks ORB, emits nothing)
    strat.on_candle_close(TOKEN, c1m(10, 0, 100.0), "1m")
    assert sink.calls == []
    assert strat._tracked[TOKEN].state == "ARMED"
    # a synthetic breakout candle must NOT enter
    synth = Candle(token=TOKEN, start=ts(10, 1), open=101.6, high=101.6,
                   low=101.6, close=101.6, volume=0, synthetic=True)
    strat.on_candle_close(TOKEN, synth, "1m")
    assert sink.calls == []
    # control: an identical REAL candle DOES enter — the synthetic flag is the
    # only difference
    strat.on_candle_close(TOKEN, c1m(10, 2, 101.6), "1m")
    assert len(sink.calls) == 1


# ---------------------------------------------------------------------------
# RSI filter at the exact bands
# ---------------------------------------------------------------------------

def _force_rsi(strat, value):
    strat._tracked[TOKEN].rsi_suppressed = False
    strat._tracked[TOKEN].rsi._value = value


def test_rsi_blocks_long_at_70():
    strat, dh, sink = make_strategy()
    _force_rsi(strat, 70.0)
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert sink.calls == []                  # needs RSI < 70, 70 is NOT < 70
    _force_rsi(strat, 69.99)
    strat.on_candle_close(TOKEN, c1m(10, 1, 101.7), "1m")
    assert len(sink.calls) == 1


def test_rsi_blocks_short_at_30():
    strat, dh, sink = make_strategy()
    _force_rsi(strat, 30.0)
    strat.on_candle_close(TOKEN, c1m(10, 0, 98.4), "1m")
    assert sink.calls == []                  # needs RSI > 30, 30 is NOT > 30
    _force_rsi(strat, 30.01)
    strat.on_candle_close(TOKEN, c1m(10, 1, 98.3), "1m")
    assert len(sink.calls) == 1


def test_unwarmed_unsuppressed_rsi_blocks_conservatively():
    strat, dh, sink = make_strategy()
    strat._tracked[TOKEN].rsi_suppressed = False   # warmup neither done nor waived
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert sink.calls == []


def test_rsi_updates_only_on_5m_closes():
    strat, dh, sink = make_strategy()
    t = strat._tracked[TOKEN]
    for i in range(20):
        strat.on_candle_close(TOKEN, c1m(10, i, 100.0 + i), "1m")
    assert t.rsi.value is None               # 1m candles never feed RSI(5m)
    for i in range(16):
        h, m = divmod(5 * i, 60)
        strat.on_candle_close(TOKEN, Candle(token=TOKEN, start=ts(10 + h, m),
                                            open=1, high=1, low=1,
                                            close=100.0 + i, volume=1,
                                            duration_secs=300), "5m")
    assert t.rsi.value is not None


# ---------------------------------------------------------------------------
# Time gating: entries only in [09:30, 14:45) at evaluation time
# ---------------------------------------------------------------------------

def test_entry_gated_at_cutoff():
    strat, dh, sink = make_strategy()
    # candle 14:44–14:45 evaluates AT 14:45:00 → past the hard cutoff
    strat.on_candle_close(TOKEN, c1m(14, 44, 101.6), "1m")
    assert sink.calls == []
    # candle 14:43–14:44 evaluates at 14:44:00 → last permissible entry
    strat.on_candle_close(TOKEN, c1m(14, 43, 101.6), "1m")
    assert len(sink.calls) == 1


def test_no_entries_before_range_locks():
    settings = Settings(max_sl_pct=0.05)
    dh = StubDH()                      # orb NOT locked
    sink = Sink()
    strat = Strategy(settings, dh, None, sink, today=TODAY)
    strat.track_equity(InstrumentMeta(token=TOKEN, symbol="TEST", exchange="NSE"))
    strat.mark_rsi_unavailable(TOKEN)
    dh.vwap[TOKEN] = 100.0
    strat.on_candle_close(TOKEN, c1m(9, 20, 105.0), "1m")  # huge move, range building
    assert sink.calls == []
    assert strat._tracked[TOKEN].state == "BUILDING_RANGE"


# ---------------------------------------------------------------------------
# Per-side daily limits & re-entry
# ---------------------------------------------------------------------------

def test_one_trade_per_side_per_day():
    strat, dh, sink = make_strategy()
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    assert len(sink.calls) == 1
    strat.on_candle_close(TOKEN, c1m(10, 1, 102.0), "1m")  # in position: no signal
    assert len(sink.calls) == 1
    strat.on_trade_closed(TOKEN, "LONG", "TARGET_HIT")
    strat.on_candle_close(TOKEN, c1m(10, 30, 102.5), "1m")  # long already used
    assert len(sink.calls) == 1
    strat.on_candle_close(TOKEN, c1m(11, 0, 98.0), "1m")    # short side still free
    assert len(sink.calls) == 2
    assert sink.calls[1][0].side == "SHORT"
    strat.on_trade_closed(TOKEN, "SHORT", "TARGET_HIT")
    assert strat._tracked[TOKEN].state == "DONE_DAY"
    strat.on_candle_close(TOKEN, c1m(11, 30, 103.0), "1m")
    assert len(sink.calls) == 2


def test_single_reentry_after_stop_out_when_enabled():
    strat, dh, sink = make_strategy(allow_reentry=True)
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat.on_trade_closed(TOKEN, "LONG", "SL_HIT")          # stopped out
    strat.on_candle_close(TOKEN, c1m(10, 5, 101.8), "1m")   # exactly one re-entry
    assert len(sink.calls) == 2
    strat.on_trade_closed(TOKEN, "LONG", "SL_HIT")
    strat.on_candle_close(TOKEN, c1m(10, 10, 102.0), "1m")  # never a third
    assert len(sink.calls) == 2


def test_no_reentry_after_target_exit_even_when_enabled():
    strat, dh, sink = make_strategy(allow_reentry=True)
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat.on_trade_closed(TOKEN, "LONG", "TARGET_HIT")      # not a stop-out
    strat.on_candle_close(TOKEN, c1m(10, 5, 101.8), "1m")
    assert len(sink.calls) == 1


def test_rejected_signal_does_not_consume_the_side():
    strat, dh, sink = make_strategy(accept=False)           # risk rejects everything
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat.on_candle_close(TOKEN, c1m(10, 1, 101.7), "1m")
    assert len(sink.calls) == 2                             # keeps trying
    assert not strat._tracked[TOKEN].in_position


def test_aborted_entry_refunds_the_side():
    strat, dh, sink = make_strategy()
    strat.on_candle_close(TOKEN, c1m(10, 0, 101.6), "1m")
    strat.on_trade_closed(TOKEN, "LONG", "ABORTED")         # entry never filled
    strat.on_candle_close(TOKEN, c1m(10, 5, 101.8), "1m")
    assert len(sink.calls) == 2


# ---------------------------------------------------------------------------
# ORB sanity filter
# ---------------------------------------------------------------------------

def test_orb_too_narrow_skips_instrument():
    strat, dh, sink = make_strategy()
    dh.orb[TOKEN] = OpeningRange(high=100.05, low=100.0, n_candles=15)  # 0.05%
    strat.on_candle_close(TOKEN, c1m(10, 0, 100.5), "1m")
    assert strat._tracked[TOKEN].state == "DONE_DAY"
    strat.on_candle_close(TOKEN, c1m(10, 1, 105.0), "1m")
    assert sink.calls == []


def test_orb_too_wide_skips_instrument():
    strat, dh, sink = make_strategy()
    dh.orb[TOKEN] = OpeningRange(high=110.0, low=100.0, n_candles=15)   # ~9.5%
    strat.on_candle_close(TOKEN, c1m(10, 0, 105.0), "1m")
    assert strat._tracked[TOKEN].state == "DONE_DAY"
    assert sink.calls == []


# ---------------------------------------------------------------------------
# Index options translation
# ---------------------------------------------------------------------------

class StubStore:
    def __init__(self, opt_meta):
        self.opt_meta = opt_meta
        self.last_request = None

    def atm_option(self, underlying, ref_price, opt_type, today):
        self.last_request = (underlying, ref_price, opt_type, today)
        return self.opt_meta

    def by_token(self, token):
        raise KeyError(token)


def test_index_signal_executes_in_atm_option():
    opt = InstrumentMeta(token=OPT_TOKEN, symbol="NIFTY26JUN22050CE",
                         exchange="NFO", tick_size=0.05, lot_size=75,
                         instrument_type="CE", expiry="2026-06-25",
                         strike=22050.0, name="NIFTY")
    store = StubStore(opt)
    settings = Settings()
    dh = StubDH()
    sink = Sink()
    strat = Strategy(settings, dh, store, sink,
                     ltp_lookup=lambda token: 123.45 if token == OPT_TOKEN else None,
                     today=TODAY)
    fut = InstrumentMeta(token=FUT_TOKEN, symbol="NIFTY26JUNFUT", exchange="NFO",
                         instrument_type="FUT", name="NIFTY")
    strat.track_index_future("NIFTY", fut)
    strat.mark_rsi_unavailable(FUT_TOKEN)
    dh.locked.add(FUT_TOKEN)
    dh.orb[FUT_TOKEN] = OpeningRange(high=22_050.0, low=21_980.0, n_candles=15)
    dh.vwap[FUT_TOKEN] = 22_000.0

    strat.on_candle_close(FUT_TOKEN, c1m(10, 0, 22_060.0, token=FUT_TOKEN), "1m")
    (sig, _), = sink.calls
    assert sig.kind == "INDEX_OPTION"
    assert sig.signal_token == FUT_TOKEN          # levels live on the futures
    assert sig.stop_loss == pytest.approx(21_980.0)
    assert sig.target == pytest.approx(22_060.0 + 2 * 80.0)
    assert sig.execution_symbol == "NIFTY26JUN22050CE"
    assert sig.execution_token == OPT_TOKEN
    assert sig.lot_size == 75
    assert sig.option_premium_est == pytest.approx(123.45)
    assert store.last_request == ("NIFTY", 22_060.0, "CE", TODAY)


# ---------------------------------------------------------------------------
# Anti-lookahead: a forming candle can never produce a signal
# ---------------------------------------------------------------------------

def test_no_signal_from_forming_candle_real_pipeline():
    settings = Settings(freak_tick_pct=0.5, max_sl_pct=0.05)
    dh = DataHandler(settings)
    sink = Sink()
    strat = Strategy(settings, dh, None, sink, today=TODAY)
    strat.track_equity(InstrumentMeta(token=TOKEN, symbol="TEST", exchange="NSE"))
    strat.mark_rsi_unavailable(TOKEN)
    dh.add_on_candle_close(strat.on_candle_close)

    def push(h, m, s, ltp, cum):
        dh.on_tick(Tick(instrument_token=TOKEN, ltp=ltp, exchange_ts=ts(h, m, s),
                        volume_cum=cum, last_qty=1000 if cum == 1000 else 0))

    # opening range 09:15–09:29: high 101, low 99 (VWAP ≈ 100)
    push(9, 15, 0, 100.0, 1000)
    push(9, 20, 0, 101.0, 2000)
    push(9, 25, 0, 99.0, 3000)
    push(9, 29, 30, 100.0, 4000)

    # 09:30 candle FORMS a breakout above 101 — must produce nothing yet
    push(9, 30, 5, 101.5, 5000)
    push(9, 30, 40, 101.8, 6000)
    assert sink.calls == [], "signal taken from a forming candle (lookahead!)"

    # the first tick of 09:31 finalizes the 09:30 candle → now, and only now
    push(9, 31, 1, 101.9, 7000)
    assert len(sink.calls) == 1
    sig, eval_time = sink.calls[0]
    assert sig.side == "LONG"
    assert sig.entry_ref == 101.8            # the FINALIZED close, not the last tick
    assert eval_time == ts(9, 31)
