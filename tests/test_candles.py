"""Tick→candle construction: exchange-timestamp bucketing, cumulative-volume
diffing (with reset/None guards), ORB boundary inclusivity, out-of-order
rejection, zero-tick synthesis, 5m aggregation, freak-tick filtering."""

from datetime import datetime

import pytest

from brokers.base import Tick
from config import IST, Settings
from data_handler import DataHandler

TOKEN = 101


def ts(h, m, s):
    return datetime(2026, 6, 12, h, m, s, tzinfo=IST)


def tick(h, m, s, ltp, cum=None, last_qty=0, token=TOKEN):
    return Tick(instrument_token=token, ltp=ltp, exchange_ts=ts(h, m, s),
                volume_cum=cum, last_qty=last_qty)


@pytest.fixture
def dh():
    # freak filter effectively off (50%) so price moves in these tests don't
    # interfere; the filter has its own dedicated tests below
    return DataHandler(Settings(freak_tick_pct=0.5))


# ---------------------------------------------------------------------------
# Bucketing by exchange timestamp
# ---------------------------------------------------------------------------

def test_bucketing_by_exchange_timestamp(dh):
    dh.on_tick(tick(9, 15, 1, 100.0))
    dh.on_tick(tick(9, 15, 30, 101.5))
    dh.on_tick(tick(9, 15, 59, 99.5))
    assert dh.get_candles(TOKEN) == []          # bucket still open
    dh.on_tick(tick(9, 16, 2, 100.5))           # first tick of next bucket finalizes
    candles = dh.get_candles(TOKEN)
    assert len(candles) == 1
    c = candles[0]
    assert c.start == ts(9, 15, 0)
    assert (c.open, c.high, c.low, c.close) == (100.0, 101.5, 99.5, 99.5)


def test_candle_close_callback_fires(dh):
    seen = []
    dh.add_on_candle_close(lambda token, candle, tf: seen.append((token, tf, candle.start)))
    dh.on_tick(tick(9, 15, 1, 100.0))
    dh.on_tick(tick(9, 16, 1, 100.5))
    assert seen == [(TOKEN, "1m", ts(9, 15, 0))]


# ---------------------------------------------------------------------------
# Cumulative-volume diffing
# ---------------------------------------------------------------------------

def test_per_candle_volume_is_cumulative_diff(dh):
    # baseline: first tick cum=5000 with last_qty=200 → day baseline 4800
    dh.on_tick(tick(9, 15, 1, 100.0, cum=5000, last_qty=200))
    dh.on_tick(tick(9, 15, 40, 100.5, cum=6000, last_qty=300))
    dh.on_tick(tick(9, 16, 5, 100.4, cum=6400, last_qty=100))   # finalizes 09:15
    dh.on_tick(tick(9, 17, 5, 100.6, cum=6500, last_qty=50))    # finalizes 09:16
    c1, c2 = dh.get_candles(TOKEN)
    assert c1.volume == 6000 - 4800  # NOT last_qty summation (which would be 500)
    assert c2.volume == 6400 - 6000


def test_volume_reset_guard(dh):
    dh.on_tick(tick(9, 15, 1, 100.0, cum=5000, last_qty=5000))
    dh.on_tick(tick(9, 16, 1, 100.2, cum=200))   # cum went BACKWARDS (reset)
    dh.on_tick(tick(9, 17, 1, 100.1, cum=900))
    dh.on_tick(tick(9, 18, 1, 100.3, cum=1500))
    c1, c2, c3 = dh.get_candles(TOKEN)
    assert c1.volume == 5000                     # baseline 0, cum 5000
    assert c2.volume == 0                        # 200 < 5000: guarded, never negative
    assert c3.volume == 900 - 200                # diffing resumes from the reset value


def test_volume_none_guard_index_style(dh):
    # index spot ticks carry no volume at all
    dh.on_tick(tick(9, 15, 1, 22000.0, cum=None))
    dh.on_tick(tick(9, 15, 30, 22010.0, cum=None))
    dh.on_tick(tick(9, 16, 1, 22005.0, cum=None))
    (c1,) = dh.get_candles(TOKEN)
    assert c1.volume == 0
    assert dh.get_vwap(TOKEN) is None  # VWAP undefined without volume


def test_volume_none_mixed_with_values(dh):
    dh.on_tick(tick(9, 15, 1, 100.0, cum=1000, last_qty=1000))
    dh.on_tick(tick(9, 15, 30, 100.1, cum=None))  # None must not clobber cum
    dh.on_tick(tick(9, 15, 50, 100.2, cum=1600))
    dh.on_tick(tick(9, 16, 1, 100.3, cum=1700))
    (c1,) = dh.get_candles(TOKEN)
    assert c1.volume == 1600 - 0  # baseline = 1000 - 1000 = 0


# ---------------------------------------------------------------------------
# ORB boundary inclusivity: 09:29:59 in, 09:30:00 out
# ---------------------------------------------------------------------------

def test_orb_boundaries_inclusive_exclusive(dh):
    dh.on_tick(tick(9, 15, 0, 100.0))
    dh.on_tick(tick(9, 29, 59, 110.0))   # last second of the range window: IN
    assert dh.get_opening_range(TOKEN) is None   # not locked yet
    dh.on_tick(tick(9, 30, 0, 120.0))    # first second outside: OUT
    dh.on_tick(tick(9, 31, 0, 121.0))    # finalizes the 09:30 candle → lock
    orb = dh.get_opening_range(TOKEN)
    assert orb is not None
    assert orb.high == 110.0   # includes 09:29:59
    assert orb.low == 100.0
    assert orb.high < 120.0    # excludes 09:30:00


def test_orb_none_when_no_data_in_window(dh):
    # first tick only after 09:30 → no range existed; instrument must be skipped
    dh.on_tick(tick(9, 32, 0, 100.0))
    dh.on_tick(tick(9, 33, 0, 100.5))
    assert dh.orb_locked(TOKEN) is True
    assert dh.get_opening_range(TOKEN) is None


# ---------------------------------------------------------------------------
# Out-of-order ticks
# ---------------------------------------------------------------------------

def test_out_of_order_tick_dropped(dh):
    dh.on_tick(tick(9, 15, 1, 100.0))
    dh.on_tick(tick(9, 16, 1, 101.0))
    dh.on_tick(tick(9, 15, 30, 101.5))   # older than current bucket → dropped
    dh.on_tick(tick(9, 17, 1, 102.0))
    c1, c2 = dh.get_candles(TOKEN)
    assert c1.high == 100.0              # 101.5 never entered any candle
    assert c2.high == 101.0
    assert dh.dropped_out_of_order == 1


def test_same_bucket_late_tick_accepted(dh):
    dh.on_tick(tick(9, 15, 40, 100.0))
    dh.on_tick(tick(9, 15, 20, 99.0))    # earlier second, same minute: fine
    dh.on_tick(tick(9, 16, 1, 100.0))
    (c1,) = dh.get_candles(TOKEN)
    assert c1.low == 99.0


# ---------------------------------------------------------------------------
# Zero-tick minute synthesis
# ---------------------------------------------------------------------------

def test_zero_tick_minutes_synthesized(dh):
    dh.on_tick(tick(9, 15, 10, 100.0))
    dh.on_tick(tick(9, 18, 10, 102.0))   # 09:16 and 09:17 had no ticks
    dh.on_tick(tick(9, 19, 10, 103.0))
    candles = dh.get_candles(TOKEN)
    assert [c.start for c in candles] == [ts(9, 15, 0), ts(9, 16, 0),
                                          ts(9, 17, 0), ts(9, 18, 0)]
    for synth in candles[1:3]:
        assert synth.synthetic
        assert (synth.open, synth.high, synth.low, synth.close) == (100.0,) * 4
        assert synth.volume == 0


def test_clock_flush_closes_quiet_candle(dh):
    dh.on_tick(tick(9, 15, 10, 100.0))
    dh.flush(ts(9, 16, 4))               # within 5s grace → still open
    assert dh.get_candles(TOKEN) == []
    dh.flush(ts(9, 16, 6))               # past grace → finalized by the clock
    (c1,) = dh.get_candles(TOKEN)
    assert c1.close == 100.0
    # prolonged silence: flush synthesizes the empty minutes too
    dh.flush(ts(9, 19, 6))
    candles = dh.get_candles(TOKEN)
    assert [c.start for c in candles] == [ts(9, 15, 0), ts(9, 16, 0),
                                          ts(9, 17, 0), ts(9, 18, 0)]
    assert all(c.synthetic for c in candles[1:])


# ---------------------------------------------------------------------------
# 5m aggregation from finalized 1m candles
# ---------------------------------------------------------------------------

def test_5m_aggregation(dh):
    prices = [100.0, 101.0, 99.0, 102.0, 101.5]
    cums = [1000, 2000, 3500, 4000, 6000]
    for i, (p, cv) in enumerate(zip(prices, cums)):
        dh.on_tick(tick(9, 15 + i, 0, p, cum=cv, last_qty=cv if i == 0 else 0))
    assert dh.get_candles(TOKEN, "5m") == []     # 09:19 not finalized yet
    dh.on_tick(tick(9, 20, 1, 103.0, cum=6500))  # finalizes 09:19 → 5m emits
    fives = dh.get_candles(TOKEN, "5m")
    assert len(fives) == 1
    f = fives[0]
    assert f.start == ts(9, 15, 0)
    assert f.duration_secs == 300
    assert f.open == 100.0          # first 1m open
    assert f.high == 102.0          # max of 1m highs
    assert f.low == 99.0            # min of 1m lows
    assert f.close == 101.5         # last 1m close
    # volume: baseline 0 (first cum==last_qty), candle vols sum to last cum
    assert f.volume == 6000


def test_5m_callback_timeframe(dh):
    seen = []
    dh.add_on_candle_close(lambda token, candle, tf: seen.append(tf))
    for i in range(6):
        dh.on_tick(tick(9, 15 + i, 0, 100.0 + i))
    assert seen.count("1m") == 5
    assert seen.count("5m") == 1


# ---------------------------------------------------------------------------
# Freak-tick rejection (3% threshold; needs its own settings)
# ---------------------------------------------------------------------------

def test_freak_tick_rejected_without_confirmation():
    dh = DataHandler(Settings(freak_tick_pct=0.03))
    dh.on_tick(tick(9, 15, 1, 100.0))
    dh.on_tick(tick(9, 15, 10, 130.0))   # +30% — held pending confirmation
    dh.on_tick(tick(9, 15, 20, 100.3))   # back to normal → freak discarded
    dh.on_tick(tick(9, 16, 1, 100.2))
    (c1,) = dh.get_candles(TOKEN)
    assert c1.high == 100.3
    assert dh.rejected_freak == 1


def test_freak_tick_accepted_when_confirmed():
    dh = DataHandler(Settings(freak_tick_pct=0.03))
    dh.on_tick(tick(9, 15, 1, 100.0))
    dh.on_tick(tick(9, 15, 10, 130.0))   # held...
    dh.on_tick(tick(9, 15, 20, 130.5))   # confirmed: genuine fast move
    dh.on_tick(tick(9, 16, 1, 130.4))
    (c1,) = dh.get_candles(TOKEN)
    assert c1.high == 130.5
    assert dh.rejected_freak == 0


# ---------------------------------------------------------------------------
# Naive timestamps are bugs
# ---------------------------------------------------------------------------

def test_naive_tick_timestamp_rejected(dh):
    with pytest.raises(ValueError, match="naive"):
        Tick(instrument_token=TOKEN, ltp=100.0,
             exchange_ts=datetime(2026, 6, 12, 9, 15, 0))
