"""Tick-replay harness: synthetic full-session scenario generators + a runner
that pushes a tick file through the REAL pipeline (DataHandler → Strategy →
RiskManager → OrderManager) against the PaperBroker with a simulated clock.

Tick file format: JSON Lines. First line is a meta record
  {"type": "meta", "capital": ..., "description": ...}
then one tick per line:
  {"token": 9001, "ts": "2026-06-12T09:15:00+05:30", "ltp": 100.0,
   "cum": 1500, "lq": 500}

Scenarios (equities only — the options execution path is unit-tested with
mocks; a synthetic option-premium stream would test the simulator, not the
bot — see README → Assumptions):

  normal     — ALPHA hits its 2R target, BETA stops out, GAMMA never breaks
               out, DELTA breaks out late and is force-closed by the 15:15
               square-off. Session must end flat with a consistent journal.
  killswitch — three staggered breakouts all crash through their stops;
               cumulative realized PnL breaches -3% on the third loss, the
               kill switch trips, the day locks out (exit code 2). A same-day
               restart must refuse to trade (exit code 3).

Usage:
  python scripts/replay.py generate normal /tmp/normal.jsonl
  python scripts/replay.py generate killswitch /tmp/kill.jsonl
  python scripts/replay.py run /tmp/normal.jsonl
"""

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.base import InstrumentMeta, Tick, round_to_tick  # noqa: E402
from brokers.paper import PaperBroker  # noqa: E402
from config import IST  # noqa: E402
from data_handler import InstrumentStore  # noqa: E402
from risk_manager import LockedOutError, check_lockout  # noqa: E402

REPLAY_DATE = date(2026, 6, 12)  # a Friday
TICK_SIZE = 0.05

# synthetic universe: token, base price
UNIVERSE = {
    "ALPHA": 9001,
    "BETA": 9002,
    "GAMMA": 9003,
    "DELTA": 9004,
}


def _ts(hms: str) -> datetime:
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(REPLAY_DATE.year, REPLAY_DATE.month, REPLAY_DATE.day,
                    h, m, s, tzinfo=IST)


def _waypoint_ticks(symbol: str, waypoints: list[tuple[str, float]],
                    step_secs: int = 10, vol_per_tick: int = 500) -> list[dict]:
    """Linear interpolation between (time, price) waypoints, one tick every
    step_secs, prices tick-rounded, day-cumulative volume."""
    token = UNIVERSE[symbol]
    out: list[dict] = []
    cum = 0
    pts = [(_ts(t), p) for t, p in waypoints]
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        span = (t1 - t0).total_seconds()
        n = max(1, int(span // step_secs))
        for i in range(n):
            ts = t0 + timedelta(seconds=i * step_secs)
            price = p0 + (p1 - p0) * (i * step_secs) / span
            cum += vol_per_tick
            out.append({"token": token, "ts": ts.isoformat(),
                        "ltp": round_to_tick(price, TICK_SIZE),
                        "cum": cum, "lq": vol_per_tick})
    final_ts, final_p = pts[-1]
    cum += vol_per_tick
    out.append({"token": token, "ts": final_ts.isoformat(),
                "ltp": round_to_tick(final_p, TICK_SIZE),
                "cum": cum, "lq": vol_per_tick})
    return out


def _write(path: Path, meta: dict, *streams: list[dict]) -> Path:
    ticks = sorted((t for s in streams for t in s), key=lambda t: t["ts"])
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "meta", **meta}) + "\n")
        for t in ticks:
            fh.write(json.dumps(t) + "\n")
    return path


def generate_normal(path: Path) -> Path:
    """Ends flat: one target hit, one stop-out, one no-trade, one square-off."""
    alpha = _waypoint_ticks("ALPHA", [
        ("09:15:00", 100.0), ("09:18:00", 101.0), ("09:22:00", 99.0),
        ("09:29:50", 100.2),                       # ORB 101.00 / 99.00
        ("09:30:50", 101.6),                       # breakout candle close
        ("11:30:00", 105.2),                       # sails through the 2R target
        ("15:21:00", 105.5),
    ])
    beta = _waypoint_ticks("BETA", [
        ("09:15:00", 200.0), ("09:18:00", 202.0), ("09:22:00", 198.0),
        ("09:29:50", 200.4),                       # ORB 202.00 / 198.00
        ("09:31:50", 203.2),                       # breakout
        ("10:05:00", 203.8),                       # never reaches +1R
        ("10:40:00", 199.2),                       # crashes through capped SL
        ("15:21:00", 199.5),                       # stays above orb_low: no short
    ])
    gamma = _waypoint_ticks("GAMMA", [
        ("09:15:00", 50.0), ("09:18:00", 50.5), ("09:22:00", 49.5),
        ("09:29:50", 50.0),                        # ORB 50.50 / 49.50
        ("12:00:00", 50.3), ("15:21:00", 49.9),    # never leaves the range
    ])
    delta = _waypoint_ticks("DELTA", [
        ("09:15:00", 150.0), ("09:18:00", 151.5), ("09:22:00", 148.5),
        ("09:29:50", 150.3),                       # ORB 151.50 / 148.50
        # wide zigzag inside the range: gives RSI(5m) real average losses so
        # the late breakout doesn't read overbought (a one-way grind would
        # push RSI past 70 and the filter would — correctly — veto the entry)
        ("10:15:00", 151.2), ("11:00:00", 149.4), ("11:45:00", 151.0),
        ("12:30:00", 149.5), ("13:15:00", 150.9), ("13:50:00", 150.2),
        ("14:03:50", 151.9),                       # late breakout (~14:01 cross)
        ("15:00:00", 152.5),                       # grinds up, target far away
        ("15:21:00", 152.4),                       # 15:15 square-off closes it
    ])
    return _write(path, {"capital": 1_000_000.0, "description": "normal session"},
                  alpha, beta, gamma, delta)


def generate_killswitch(path: Path) -> Path:
    """Three staggered breakouts, all stopped out → -3% breached on loss #3."""
    ka = _waypoint_ticks("ALPHA", [
        ("09:15:00", 100.0), ("09:18:00", 101.0), ("09:22:00", 99.0),
        ("09:29:50", 100.2), ("09:30:50", 101.6),
        ("09:50:00", 101.8), ("10:10:00", 99.4), ("10:45:00", 99.5),
    ])
    kb = _waypoint_ticks("BETA", [
        ("09:15:00", 200.0), ("09:18:00", 202.0), ("09:22:00", 198.0),
        ("09:29:50", 200.4), ("09:32:50", 203.2),
        ("09:55:00", 203.6), ("10:20:00", 198.8), ("10:45:00", 199.0),
    ])
    kg = _waypoint_ticks("GAMMA", [
        ("09:15:00", 50.0), ("09:18:00", 50.5), ("09:22:00", 49.5),
        ("09:29:50", 50.0), ("09:34:50", 50.8),
        ("10:00:00", 50.9), ("10:30:00", 49.7), ("10:45:00", 49.8),
    ])
    return _write(path, {"capital": 100_000.0, "description": "kill-switch session"},
                  ka, kb, kg)


def load_tick_file(path: Path):
    """Returns (meta, list[Tick])."""
    meta: dict = {}
    ticks: list[Tick] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            if row.get("type") == "meta":
                meta = row
                continue
            ticks.append(Tick(
                instrument_token=row["token"], ltp=row["ltp"],
                exchange_ts=datetime.fromisoformat(row["ts"]),
                volume_cum=row.get("cum"), last_qty=row.get("lq", 0),
            ))
    return meta, ticks


def _replay_store() -> InstrumentStore:
    return InstrumentStore([
        {"instrument_token": tok, "tradingsymbol": sym, "name": sym,
         "instrument_type": "EQ", "expiry": "", "strike": 0,
         "lot_size": 1, "tick_size": TICK_SIZE, "exchange": "NSE"}
        for sym, tok in UNIVERSE.items()
    ])


def run_replay(settings, tick_path: Path, state_dir: Path | None = None,
               journal_path: Path | None = None):
    """Drive a tick file through the real pipeline. Returns (exit_code, engine);
    engine is None when startup was refused (lockout).

    Replays NEVER touch the live state/ directory: without an explicit
    state_dir each run gets a fresh temp dir (a replay is a simulation —
    its lockouts and trade state must not leak into real sessions)."""
    if state_dir is None:
        state_dir = Path(tempfile.mkdtemp(prefix="orb-replay-"))
        print(f"replay state dir: {state_dir}")
    if journal_path is None:
        journal_path = state_dir / "trade_journal.csv"
    # imported here: main imports this module lazily for --replay, and this
    # module needs main's builders — function-level import breaks the cycle
    from main import SimClock, build_engine, resolve_universe, warmup_rsi
    from config import MarketCalendar
    from journal import setup_logging

    setup_logging(settings)
    meta, ticks = load_tick_file(tick_path)
    replay_settings = replace(
        settings, mode="paper",
        watchlist=tuple(UNIVERSE), enable_index_options=False,
        capital_override=float(meta.get("capital") or settings.paper_capital),
    )
    today = REPLAY_DATE
    lock = check_lockout(today, state_dir)
    if lock is not None:
        print(f"REFUSED: kill-switch lockout active for {today}: "
              f"{lock.get('reason')}")
        return 3, None

    store = _replay_store()
    broker = PaperBroker(replay_settings, feed=None)
    clock = SimClock(datetime.combine(today, datetime.min.time(),
                                      tzinfo=IST).replace(hour=9, minute=0))
    try:
        engine = build_engine(replay_settings, broker, store, today, clock,
                              state_dir=state_dir, journal_path=journal_path)
    except LockedOutError as exc:
        print(f"REFUSED: {exc}")
        return 3, None
    engine.om.reconcile_startup(clock.now())
    resolve_universe(engine, store, replay_settings, today)
    warmup_rsi(engine, MarketCalendar(), today)  # no historicals → RSI suppressed
    code = engine.run_replay(iter(ticks))
    return code, engine


def run_replay_file(settings, path: str) -> int:
    code, engine = run_replay(settings, Path(path))
    if engine is not None:
        summary = engine.om.eod_summary()
        print(f"replay finished: exit_code={code} {summary}")
    return code


def run_real_replay(settings, tick_path: Path, state_dir: Path | None = None,
                    journal_path: Path | None = None):
    """Replay a REAL recording (scripts/record_ticks.py) through the pipeline,
    using the cached instrument dump, the recorded watchlist, and the recorded
    date — unlike run_replay() which is hardwired to the synthetic UNIVERSE.

    Like run_replay, it NEVER touches the live state/ directory (fresh temp dir
    unless given one). RSI warms from no historicals here → suppressed (the
    paper feed has none), matching a credentials-light replay."""
    if state_dir is None:
        state_dir = Path(tempfile.mkdtemp(prefix="orb-realreplay-"))
        print(f"replay state dir: {state_dir}")
    if journal_path is None:
        journal_path = state_dir / "trade_journal.csv"
    from main import (SimClock, build_engine, load_instrument_store,
                      resolve_universe, warmup_rsi)
    from config import MarketCalendar
    from journal import setup_logging

    setup_logging(settings)
    meta, ticks = load_tick_file(tick_path)
    if not meta.get("real"):
        print("WARNING: meta lacks real=true — is this a synthetic file? Use "
              "`run` for synthetic scenarios.")
    symbols = list((meta.get("symbols") or {}).keys())
    if not symbols:
        print("REFUSED: recording meta has no symbols")
        return 3, None
    today = date.fromisoformat(meta["date"])
    store = load_instrument_store()
    if store is None:
        print("REFUSED: no instrument dump in state/ — run fetch_instruments.py")
        return 3, None
    replay_settings = replace(
        settings, mode="paper", watchlist=tuple(symbols),
        enable_index_options=False, watchlist_min_resolved=0,
        capital_override=float(meta.get("capital") or settings.paper_capital),
    )
    lock = check_lockout(today, state_dir)
    if lock is not None:
        print(f"REFUSED: kill-switch lockout active for {today}")
        return 3, None
    broker = PaperBroker(replay_settings, feed=None)
    clock = SimClock(datetime.combine(today, datetime.min.time(),
                                      tzinfo=IST).replace(hour=9, minute=0))
    try:
        engine = build_engine(replay_settings, broker, store, today, clock,
                              state_dir=state_dir, journal_path=journal_path)
    except LockedOutError as exc:
        print(f"REFUSED: {exc}")
        return 3, None
    engine.om.reconcile_startup(clock.now())
    resolve_universe(engine, store, replay_settings, today)
    warmup_rsi(engine, MarketCalendar(), today)
    print(f"replaying {len(ticks)} real ticks for {today} "
          f"({len(symbols)} symbols)")
    code = engine.run_replay(iter(ticks))
    return code, engine


def run_real_replay_file(settings, path: str) -> int:
    code, engine = run_real_replay(settings, Path(path))
    if engine is not None:
        summary = engine.om.eod_summary()
        print(f"real replay finished: exit_code={code} {summary}")
    return code


def main() -> int:
    p = argparse.ArgumentParser(description="ORB-Trader replay harness")
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="write a synthetic scenario tick file")
    g.add_argument("scenario", choices=["normal", "killswitch"])
    g.add_argument("out", type=Path)
    r = sub.add_parser("run", help="replay a SYNTHETIC scenario tick file")
    r.add_argument("tickfile", type=Path)
    rr = sub.add_parser("run-real",
                        help="replay a REAL recording (scripts/record_ticks.py)")
    rr.add_argument("tickfile", type=Path)
    args = p.parse_args()
    if args.cmd == "generate":
        fn = generate_normal if args.scenario == "normal" else generate_killswitch
        out = fn(args.out)
        print(f"wrote {out}")
        return 0
    from config import Settings
    if args.cmd == "run-real":
        return run_real_replay_file(Settings.from_env(), args.tickfile)
    return run_replay_file(Settings.from_env(), args.tickfile)


if __name__ == "__main__":
    sys.exit(main())
