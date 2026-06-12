"""Clock-gating functions at exact boundary instants (freezegun) and
holiday/weekend refusal via MarketCalendar.

freezegun freezes UTC; IST = UTC+05:30, so e.g. 09:30:00 IST == 04:00:00 UTC.
2026-06-12 is a Friday.
"""

from datetime import datetime

import pytest
from freezegun import freeze_time

import config
from config import IST, MarketCalendar


def ist(h, m, s):
    return datetime(2026, 6, 12, h, m, s, tzinfo=IST)


# ---------------------------------------------------------------------------
# Explicit-argument boundary checks (aware IST datetimes)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("hms,expected", [
    ((9, 14, 59), False),
    ((9, 15, 0), True),    # opening-range window opens
    ((9, 29, 59), True),   # last second inside the range window
    ((9, 30, 0), False),   # range locked; no longer "building"
])
def test_orb_window_boundaries(hms, expected):
    assert config.in_orb_window(ist(*hms)) is expected


@pytest.mark.parametrize("hms,expected", [
    ((9, 29, 59), False),  # range not locked yet — no entries
    ((9, 30, 0), True),    # entries open exactly at lock
    ((14, 44, 59), True),  # last instant entries are allowed
    ((14, 45, 0), False),  # hard cutoff is exclusive
])
def test_entry_window_boundaries(hms, expected):
    assert config.entries_allowed(ist(*hms)) is expected


@pytest.mark.parametrize("hms,expected", [
    ((15, 14, 59), False),
    ((15, 15, 0), True),
])
def test_square_off_boundary(hms, expected):
    assert config.square_off_due(ist(*hms)) is expected


@pytest.mark.parametrize("hms,expected", [
    ((15, 17, 59), False),
    ((15, 18, 0), True),
])
def test_square_off_alert_boundary(hms, expected):
    assert config.square_off_alert_due(ist(*hms)) is expected


@pytest.mark.parametrize("hms,expected", [
    ((15, 19, 59), False),
    ((15, 20, 0), True),
])
def test_shutdown_boundary(hms, expected):
    assert config.shutdown_due(ist(*hms)) is expected


# ---------------------------------------------------------------------------
# freezegun: the no-argument path (functions read the frozen wall clock)
# ---------------------------------------------------------------------------

@freeze_time("2026-06-12 04:00:00")  # 09:30:00 IST
def test_frozen_entry_open_instant():
    assert config.entries_allowed() is True
    assert config.in_orb_window() is False


@freeze_time("2026-06-12 03:59:59")  # 09:29:59 IST
def test_frozen_last_orb_second():
    assert config.in_orb_window() is True
    assert config.entries_allowed() is False


@freeze_time("2026-06-12 09:15:00")  # 14:45:00 IST
def test_frozen_entry_cutoff_instant():
    assert config.entries_allowed() is False
    assert config.square_off_due() is False


@freeze_time("2026-06-12 09:45:00")  # 15:15:00 IST
def test_frozen_square_off_instant():
    assert config.square_off_due() is True
    assert config.shutdown_due() is False


@freeze_time("2026-06-12 09:50:00")  # 15:20:00 IST
def test_frozen_shutdown_instant():
    assert config.shutdown_due() is True


# ---------------------------------------------------------------------------
# Naive datetimes are bugs
# ---------------------------------------------------------------------------

def test_naive_datetime_rejected():
    with pytest.raises(ValueError, match="naive"):
        config.entries_allowed(datetime(2026, 6, 12, 10, 0, 0))
    with pytest.raises(ValueError, match="naive"):
        config.ensure_aware(datetime(2026, 6, 12, 10, 0, 0))


def test_aware_non_ist_normalized():
    from zoneinfo import ZoneInfo
    # 04:00 UTC == 09:30 IST: entry window just opened
    utc = datetime(2026, 6, 12, 4, 0, 0, tzinfo=ZoneInfo("UTC"))
    assert config.entries_allowed(utc) is True


# ---------------------------------------------------------------------------
# MarketCalendar
# ---------------------------------------------------------------------------

@pytest.fixture
def calendar(tmp_path):
    p = tmp_path / "holidays.csv"
    p.write_text(
        "date,description\n"
        "2026-06-11,Test Holiday Thursday\n"
        "2026-12-25,Christmas\n"
    )
    return MarketCalendar(p)


def test_weekend_refused(calendar):
    ok, reason = calendar.check(datetime(2026, 6, 13, tzinfo=IST).date())  # Saturday
    assert not ok and "weekend" in reason
    ok, reason = calendar.check(datetime(2026, 6, 14, tzinfo=IST).date())  # Sunday
    assert not ok and "weekend" in reason


def test_holiday_refused(calendar):
    ok, reason = calendar.check(datetime(2026, 6, 11, tzinfo=IST).date())
    assert not ok and "holiday" in reason


def test_trading_day_allowed(calendar):
    ok, _ = calendar.check(datetime(2026, 6, 12, tzinfo=IST).date())  # Friday
    assert ok


def test_stale_calendar_warns(tmp_path, caplog):
    p = tmp_path / "holidays.csv"
    p.write_text("date,description\n2020-01-01,Ancient History\n")
    cal = MarketCalendar(p)
    with caplog.at_level("WARNING", logger="orb.config"):
        ok, _ = cal.check(datetime(2026, 6, 12, tzinfo=IST).date())
    assert ok  # still allowed to run...
    assert any("STALE" in r.message for r in caplog.records)  # ...but loudly warned


def test_missing_calendar_tolerated(tmp_path):
    cal = MarketCalendar(tmp_path / "nope.csv")
    ok, _ = cal.check(datetime(2026, 6, 12, tzinfo=IST).date())
    assert ok


def test_shipped_holiday_csv_parses_and_is_current():
    cal = MarketCalendar()              # the real data/nse_holidays.csv
    assert cal.holidays, "shipped calendar parsed to nothing"
    # at least one trading holiday on/after the suite's anchor date — the
    # startup staleness warning must never fire for the shipped file
    assert not cal.looks_stale(datetime(2026, 6, 12, tzinfo=IST).date())
