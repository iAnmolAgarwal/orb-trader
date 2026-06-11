"""Wilder RSI and session VWAP against hand-computed references.

The RSI expectations below were computed BY HAND with the textbook Wilder
method (worked arithmetic shown in the comments), independently of the code
under test. The fixture is the classic 33-close sample popularized by the
StockCharts RSI article, whose published first RSI value (70.53) our manual
seed computation reproduces — a useful external cross-check.
"""

import pytest

from data_handler import Candle, SessionVWAP
from strategy import WilderRSI
from datetime import datetime, timedelta
from config import IST


# ---------------------------------------------------------------------------
# Wilder RSI
# ---------------------------------------------------------------------------

CLOSES = [
    44.3389, 44.0902, 44.1497, 43.6124, 44.3278, 44.8264, 45.0955,
    45.4245, 45.8433, 46.0826, 45.8931, 46.0328, 45.6140, 46.2820,
    46.2820, 46.0028, 46.0328, 46.4116, 46.2222, 45.6439, 46.2122,
    46.2521, 45.7137, 46.4515, 45.7835, 45.3548, 44.0288, 44.1783,
    44.2181, 44.5672, 43.4205, 42.6628, 43.1314,
]

# Manual seed computation. The 14 changes (close[i] - close[i-1]) over
# closes[0..14] are:
#   -0.2487, +0.0595, -0.5373, +0.7154, +0.4986, +0.2691, +0.3290,
#   +0.4188, +0.2393, -0.1895, +0.1397, -0.4188, +0.6680,  0.0000
# sum(gains)  = 0.0595+0.7154+0.4986+0.2691+0.3290+0.4188+0.2393+0.1397+0.6680
#             = 3.3374        → avg_gain = 3.3374/14 = 0.2383857
# sum(losses) = 0.2487+0.5373+0.1895+0.4188
#             = 1.3943        → avg_loss = 1.3943/14 = 0.0995929
# RS  = 0.2383857/0.0995929 = 2.3936034
# RSI = 100 - 100/(1+RS)    = 100 - 100/3.3936034 = 70.5328   (published: 70.53)
#
# Second value — close[15] = 46.0028, change = 46.0028 - 46.2820 = -0.2792:
#   avg_gain = (0.2383857*13 + 0     )/14 = 3.0990141/14 = 0.2213582
#   avg_loss = (0.0995929*13 + 0.2792)/14 = 1.5739077/14 = 0.1124220
#   RS = 0.2213582/0.1124220 = 1.9690102
#   RSI = 100 - 100/(1 + 1.9690102) = 100 - 100/2.9690102 = 66.3186
#
# The remaining expectations continue the identical recursion carrying full
# float precision (no intermediate rounding), rounded to 4dp for comparison.
EXPECTED_RSI = [
    70.5328, 66.3186, 66.5498, 69.4063, 66.3552, 57.9749, 62.9296,
    63.2571, 56.0593, 62.3771, 54.7076, 50.4228, 39.9898, 41.4605,
    41.8689, 45.4632, 37.3040, 33.0795, 37.7730,
]


def test_rsi_matches_hand_computed_reference():
    rsi = WilderRSI(14)
    values = []
    for close in CLOSES:
        v = rsi.update(close)
        if v is not None:
            values.append(round(v, 4))
    assert values == pytest.approx(EXPECTED_RSI, abs=1e-4)


def test_rsi_warmup_returns_none():
    rsi = WilderRSI(14)
    # 14 changes need 15 closes; the first 14 closes must all yield None
    for close in CLOSES[:14]:
        assert rsi.update(close) is None
        assert not rsi.ready
    assert rsi.update(CLOSES[14]) == pytest.approx(70.5328, abs=1e-4)
    assert rsi.ready


def test_rsi_seeding_equals_streaming():
    streamed = WilderRSI(14)
    for c in CLOSES:
        streamed.update(c)
    seeded = WilderRSI(14)
    seeded.seed(CLOSES[:20])  # "previous session"
    for c in CLOSES[20:]:     # "live bars"
        seeded.update(c)
    assert seeded.value == pytest.approx(streamed.value, abs=1e-12)


def test_rsi_all_gains_is_100_and_flat_is_neutral():
    up = WilderRSI(3)
    for c in [1, 2, 3, 4, 5]:
        v = up.update(c)
    assert v == 100.0
    flat = WilderRSI(3)
    for c in [5, 5, 5, 5, 5]:
        v = flat.update(c)
    assert v == 50.0


# ---------------------------------------------------------------------------
# Session VWAP
# ---------------------------------------------------------------------------

def _candle(i: int, h: float, l: float, c: float, v: int) -> Candle:
    start = datetime(2026, 6, 12, 9, 15, tzinfo=IST) + timedelta(minutes=i)
    return Candle(token=1, start=start, open=c, high=h, low=l, close=c, volume=v)


def test_vwap_manual_cumulative():
    # Manual computation, typical price TP = (H+L+C)/3:
    # c1: H=102, L=98,  C=100 → TP=100; V=1000 → cumPV=100000,  cumV=1000
    #     VWAP = 100000/1000 = 100.0
    # c2: H=104, L=100, C=102 → TP=102; V=500  → cumPV=151000,  cumV=1500
    #     VWAP = 151000/1500 = 100.666666...
    # c3: H=101, L=99,  C=100 → TP=100; V=2000 → cumPV=351000,  cumV=3500
    #     VWAP = 351000/3500 = 100.285714...
    # c4: H=106, L=102, C=104 → TP=104; V=1000 → cumPV=455000,  cumV=4500
    #     VWAP = 455000/4500 = 101.111111...
    vwap = SessionVWAP()
    assert vwap.value is None
    assert vwap.update(_candle(0, 102, 98, 100, 1000)) == pytest.approx(100.0)
    assert vwap.update(_candle(1, 104, 100, 102, 500)) == pytest.approx(100.6666667)
    assert vwap.update(_candle(2, 101, 99, 100, 2000)) == pytest.approx(100.2857143)
    assert vwap.update(_candle(3, 106, 102, 104, 1000)) == pytest.approx(101.1111111)


def test_vwap_ignores_zero_volume_candles():
    vwap = SessionVWAP()
    vwap.update(_candle(0, 102, 98, 100, 1000))
    before = vwap.value
    # synthetic zero-tick minute must not move VWAP
    vwap.update(_candle(1, 100, 100, 100, 0))
    assert vwap.value == before


def test_vwap_excludes_premarket_candles():
    vwap = SessionVWAP()
    pre = Candle(token=1, start=datetime(2026, 6, 12, 9, 7, tzinfo=IST),
                 open=99, high=99, low=99, close=99, volume=500)
    vwap.update(pre)
    assert vwap.value is None  # session VWAP accumulates from 09:15 only
