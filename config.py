"""Environment loading, frozen settings, market timings, and the market calendar.

Everything time-related in this system is timezone-aware IST. The gate
functions in this module are the single source of truth for session phase
decisions (ORB window, entry window, square-off, shutdown); they raise
immediately if handed a naive datetime, because a naive datetime anywhere in
this codebase is a bug by definition (spec §0.6).
"""

from __future__ import annotations

import csv
import json
import logging
import os
from dataclasses import dataclass, fields
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

logger = logging.getLogger("orb.config")

IST = ZoneInfo("Asia/Kolkata")

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
STATE_DIR = PROJECT_ROOT / "state"
LOGS_DIR = PROJECT_ROOT / "logs"
HOLIDAY_CSV = DATA_DIR / "nse_holidays.csv"
TOKEN_FILE = STATE_DIR / "kite_token.json"

# The bot trades intraday leverage only — never carries positions overnight.
PRODUCT = "MIS"

# ---------------------------------------------------------------------------
# Market timings (IST). See spec §3. Entries cannot begin before 09:30 because
# the 15-minute opening range does not exist until then; 09:15-09:30 is the
# range-building window.
# ---------------------------------------------------------------------------
CONNECT_TIME = time(9, 10)       # init websocket, subscribe watchlist
MARKET_OPEN = time(9, 15)        # tick capture / opening range begins
ORB_LOCK_TIME = time(9, 30)      # opening range locked; entries open
ENTRY_CUTOFF = time(14, 45)      # hard cutoff: no new entries from here on
SQUARE_OFF_TIME = time(15, 15)   # hard auto square-off of everything
SQUARE_OFF_ALERT = time(15, 18)  # loud alerts if not flat by here
SHUTDOWN_TIME = time(15, 20)     # verify flat, EOD summary, exit
MARKET_CLOSE = time(15, 30)


def ensure_aware(dt: datetime) -> datetime:
    """Reject naive datetimes loudly and normalize aware ones to IST."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"naive datetime encountered: {dt!r} — this is a bug")
    return dt.astimezone(IST)


def now_ist() -> datetime:
    return datetime.now(IST)


def _t(now: datetime | None) -> time:
    return ensure_aware(now if now is not None else now_ist()).time()


def in_orb_window(now: datetime | None = None) -> bool:
    """09:15:00 <= t < 09:30:00 — the opening-range construction window."""
    return MARKET_OPEN <= _t(now) < ORB_LOCK_TIME


def entries_allowed(now: datetime | None = None) -> bool:
    """09:30:00 <= t < 14:45:00 — the only window in which new entries may
    be initiated. 14:45:00 itself is already past the cutoff."""
    return ORB_LOCK_TIME <= _t(now) < ENTRY_CUTOFF


def square_off_due(now: datetime | None = None) -> bool:
    return _t(now) >= SQUARE_OFF_TIME


def square_off_alert_due(now: datetime | None = None) -> bool:
    return _t(now) >= SQUARE_OFF_ALERT


def shutdown_due(now: datetime | None = None) -> bool:
    return _t(now) >= SHUTDOWN_TIME


def in_market_hours(now: datetime | None = None) -> bool:
    return MARKET_OPEN <= _t(now) < MARKET_CLOSE


def tag_prefix(d: date) -> str:
    """Per-day order tag prefix, e.g. ORB1206. Full tags append a 3-digit
    sequence (ORB1206001) — 10 chars, comfortably under Kite's ~20-char cap."""
    return f"ORB{d.strftime('%d%m')}"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _env_str(key: str, default: str) -> str:
    v = os.environ.get(key, "")
    return v.strip() if v.strip() else default


def _env_bool(key: str, default: bool) -> bool:
    v = os.environ.get(key, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def _env_float(key: str, default: float) -> float:
    v = os.environ.get(key, "").strip()
    return float(v) if v else default


def _env_int(key: str, default: int) -> int:
    v = os.environ.get(key, "").strip()
    return int(v) if v else default


def _env_list(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    v = os.environ.get(key, "").strip()
    if not v:
        return default
    return tuple(s.strip().upper() for s in v.split(",") if s.strip())


@dataclass(frozen=True)
class Settings:
    """Frozen, validated runtime configuration. Build via Settings.from_env()
    in production; construct directly (all fields have defaults) in tests."""

    # mode & broker
    mode: str = "paper"
    live_trading: bool = False
    broker_name: str = "zerodha"

    # credentials (paper mode runs with these blank)
    kite_api_key: str = ""
    kite_api_secret: str = ""
    kite_access_token: str = ""

    # capital & risk
    capital_override: float | None = None
    risk_per_trade: float = 0.01
    daily_loss_limit: float = 0.03
    max_trades_per_day: int = 6
    max_concurrent_positions: int = 3
    max_position_value: float = 2_000_000.0
    cost_per_trade_est: float = 60.0
    margin_rate: float = 0.20
    margin_headroom: float = 0.90

    # watchlist
    watchlist: tuple[str, ...] = (
        "RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK",
        "BHARTIARTL", "INFY", "TCS", "LT", "BAJFINANCE",
        "MARUTI", "TMPV", "TATASTEEL", "HINDALCO", "ITC",
    )
    index_underlyings: tuple[str, ...] = ("NIFTY", "BANKNIFTY")
    enable_index_options: bool = False
    # refuse to start if fewer than this many watchlist equities resolve against
    # the instrument dump (guards against a silent universe shrink from a
    # delisting/rename/typo). 0 = disabled (log a warning but start anyway).
    watchlist_min_resolved: int = 0

    # strategy — RSI(14) on the 5-minute timeframe, 70/30 bands
    rsi_length: int = 14
    rsi_overbought: float = 70.0
    rsi_oversold: float = 30.0
    target_r: float = 2.0
    trail_activation_r: float = 1.0
    max_sl_pct: float = 0.015
    min_sl_pct: float = 0.001
    orb_min_range_pct: float = 0.001
    orb_max_range_pct: float = 0.03
    allow_reentry: bool = False
    # signal-quality entry filters (SIGNAL-1). All default 0.0 = OFF/permissive,
    # so behavior is unchanged until deliberately enabled per A/B test. A
    # breakout must clear EVERY enabled gate. UNBACKTESTED — validate via replay.
    breakout_min_margin_pct: float = 0.0   # min close-beyond-ORB as fraction of price (e.g. 0.0015)
    breakout_min_range_frac: float = 0.0   # ... as fraction of the ORB range (e.g. 0.25)
    breakout_volume_mult: float = 0.0      # breakout-bar vol >= mult x ORB-window avg 1m vol (e.g. 1.5)
    breakout_min_body_frac: float = 0.0    # favorable close position within the bar range (e.g. 0.66)

    # order behavior
    entry_order_style: str = "marketable_limit"  # or "market" (equities only)
    entry_limit_offset_ticks: int = 5
    sl_protection_offset_ticks: int = 20
    equity_use_slm: bool = True
    cat_stop_pct: float = 0.40
    delta_est: float = 0.50
    entry_fill_timeout_secs: int = 45
    squareoff_escalation_secs: int = 20

    # data hygiene
    freak_tick_pct: float = 0.03
    candle_flush_grace_secs: int = 5
    ws_watchdog_secs: int = 30
    # grace after the open / after a (re)connect before the no-tick watchdog
    # arms: ticks lag 09:15:00 and the pre-open feed is naturally quiet, so the
    # last pre-open tick must not be read as a market-hours drought at the open.
    ws_watchdog_grace_secs: int = 60

    # paper mode
    paper_slippage_ticks: int = 1
    paper_capital: float = 500_000.0

    # safety & ops
    panic_squareoff: bool = True
    reconcile_adopt: bool = True
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if self.mode not in ("paper", "live"):
            raise ValueError(f"MODE must be 'paper' or 'live', got {self.mode!r}")
        if self.entry_order_style not in ("marketable_limit", "market"):
            raise ValueError(f"bad ENTRY_ORDER_STYLE {self.entry_order_style!r}")
        if not (0 < self.risk_per_trade <= 0.05):
            raise ValueError("RISK_PER_TRADE out of sane range (0, 0.05]")
        if not (0 < self.daily_loss_limit <= 0.10):
            raise ValueError("DAILY_LOSS_LIMIT out of sane range (0, 0.10]")
        if self.min_sl_pct >= self.max_sl_pct:
            raise ValueError("MIN_SL_PCT must be < MAX_SL_PCT")

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
        cap = os.environ.get("CAPITAL_OVERRIDE", "").strip()
        return cls(
            mode=_env_str("MODE", "paper").lower(),
            live_trading=_env_bool("LIVE_TRADING", False),
            broker_name=_env_str("BROKER", "zerodha").lower(),
            kite_api_key=_env_str("KITE_API_KEY", ""),
            kite_api_secret=_env_str("KITE_API_SECRET", ""),
            kite_access_token=_env_str("KITE_ACCESS_TOKEN", ""),
            capital_override=float(cap) if cap else None,
            risk_per_trade=_env_float("RISK_PER_TRADE", 0.01),
            daily_loss_limit=_env_float("DAILY_LOSS_LIMIT", 0.03),
            max_trades_per_day=_env_int("MAX_TRADES_PER_DAY", 6),
            max_concurrent_positions=_env_int("MAX_CONCURRENT_POSITIONS", 3),
            max_position_value=_env_float("MAX_POSITION_VALUE", 2_000_000.0),
            cost_per_trade_est=_env_float("COST_PER_TRADE_EST", 60.0),
            margin_rate=_env_float("MARGIN_RATE", 0.20),
            margin_headroom=_env_float("MARGIN_HEADROOM", 0.90),
            watchlist=_env_list("WATCHLIST", cls.watchlist),
            index_underlyings=_env_list("INDEX_UNDERLYINGS", ("NIFTY", "BANKNIFTY")),
            enable_index_options=_env_bool("ENABLE_INDEX_OPTIONS", False),
            watchlist_min_resolved=_env_int("WATCHLIST_MIN_RESOLVED", 0),
            rsi_length=_env_int("RSI_LENGTH", 14),
            rsi_overbought=_env_float("RSI_OVERBOUGHT", 70.0),
            rsi_oversold=_env_float("RSI_OVERSOLD", 30.0),
            target_r=_env_float("TARGET_R", 2.0),
            trail_activation_r=_env_float("TRAIL_ACTIVATION_R", 1.0),
            max_sl_pct=_env_float("MAX_SL_PCT", 0.015),
            min_sl_pct=_env_float("MIN_SL_PCT", 0.001),
            orb_min_range_pct=_env_float("ORB_MIN_RANGE_PCT", 0.001),
            orb_max_range_pct=_env_float("ORB_MAX_RANGE_PCT", 0.03),
            allow_reentry=_env_bool("ALLOW_REENTRY", False),
            breakout_min_margin_pct=_env_float("BREAKOUT_MIN_MARGIN_PCT", 0.0),
            breakout_min_range_frac=_env_float("BREAKOUT_MIN_RANGE_FRAC", 0.0),
            breakout_volume_mult=_env_float("BREAKOUT_VOLUME_MULT", 0.0),
            breakout_min_body_frac=_env_float("BREAKOUT_MIN_BODY_FRAC", 0.0),
            entry_order_style=_env_str("ENTRY_ORDER_STYLE", "marketable_limit").lower(),
            entry_limit_offset_ticks=_env_int("ENTRY_LIMIT_OFFSET_TICKS", 5),
            sl_protection_offset_ticks=_env_int("SL_PROTECTION_OFFSET_TICKS", 20),
            equity_use_slm=_env_bool("EQUITY_USE_SLM", True),
            cat_stop_pct=_env_float("CAT_STOP_PCT", 0.40),
            delta_est=_env_float("DELTA_EST", 0.50),
            entry_fill_timeout_secs=_env_int("ENTRY_FILL_TIMEOUT_SECS", 45),
            squareoff_escalation_secs=_env_int("SQUAREOFF_ESCALATION_SECS", 20),
            freak_tick_pct=_env_float("FREAK_TICK_PCT", 0.03),
            candle_flush_grace_secs=_env_int("CANDLE_FLUSH_GRACE_SECS", 5),
            ws_watchdog_secs=_env_int("WS_WATCHDOG_SECS", 30),
            ws_watchdog_grace_secs=_env_int("WS_WATCHDOG_GRACE_SECS", 60),
            paper_slippage_ticks=_env_int("PAPER_SLIPPAGE_TICKS", 1),
            paper_capital=_env_float("PAPER_CAPITAL", 500_000.0),
            panic_squareoff=_env_bool("PANIC_SQUAREOFF", True),
            reconcile_adopt=_env_bool("RECONCILE_ADOPT", True),
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        )

    def describe(self) -> str:
        """Loggable one-line summary with credentials redacted."""
        redact = {"kite_api_key", "kite_api_secret", "kite_access_token"}
        parts = []
        for f in fields(self):
            v = "***" if f.name in redact and getattr(self, f.name) else getattr(self, f.name)
            parts.append(f"{f.name}={v}")
        return " ".join(parts)


def ensure_runtime_dirs() -> None:
    for d in (STATE_DIR, LOGS_DIR, DATA_DIR):
        d.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, payload: dict, indent: int = 1) -> None:
    """Crash-safe JSON write shared by the state files (REVIEW N2/N6): the
    full payload goes to a temp file in the SAME directory (os.replace is
    atomic only within one filesystem), is flushed + fsync'd, then replaces
    the target — a process death mid-write leaves the previous file intact."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=indent)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Market calendar
# ---------------------------------------------------------------------------

class MarketCalendar:
    """Weekend + NSE-holiday gate, driven by an editable CSV
    (data/nse_holidays.csv, columns: date,description, ISO dates).

    The CSV ships with placeholder dates — the operator must keep it in sync
    with the official NSE holiday list (see README). If the file holds no
    future dates we keep running but warn loudly that it looks stale.
    """

    def __init__(self, csv_path: Path | None = None) -> None:
        self.csv_path = csv_path or HOLIDAY_CSV
        self.holidays: dict[date, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.csv_path.exists():
            logger.warning("holiday calendar %s missing — weekend gate only", self.csv_path)
            return
        with open(self.csv_path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                raw = (row.get("date") or "").strip()
                if not raw or raw.startswith("#"):
                    continue
                try:
                    self.holidays[date.fromisoformat(raw)] = (row.get("description") or "").strip()
                except ValueError:
                    logger.warning("holiday calendar: skipping unparseable row %r", row)

    def looks_stale(self, today: date) -> bool:
        return not any(h >= today for h in self.holidays)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def check(self, d: date) -> tuple[bool, str]:
        """(ok, reason). Callers must refuse to run when ok is False."""
        if d.weekday() >= 5:
            return False, f"{d} is a weekend ({d.strftime('%A')})"
        if d in self.holidays:
            return False, f"{d} is an NSE holiday: {self.holidays[d] or 'unnamed'}"
        if self.looks_stale(d):
            logger.warning(
                "holiday calendar %s has no dates on/after %s — it looks STALE; "
                "update it from the official NSE holiday list before trusting today",
                self.csv_path, d,
            )
        return True, "trading day"
