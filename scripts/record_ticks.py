"""Record the live Kite feed to a JSON-Lines tick file for later replay.

Read-only w.r.t. trading (places no orders, takes no PID lock). Output is the
replay format consumed by scripts/replay.py `run-real`:

    {"type":"meta","real":true,"date":"YYYY-MM-DD","capital":...,"symbols":{...}}
    {"token":738561,"ts":"2026-06-16T11:00:01.123+05:30","ltp":1328.6,"cum":12345,"lq":4}
    ...

IMPORTANT: a faithful ORB replay needs the 09:15-09:30 window, so start this
BEFORE 09:15. Started mid-session it still records, but a replay of it will
have no opening range (hence no entries).

    venv/bin/python scripts/record_ticks.py [--until HH:MM] [--out PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import IST, MARKET_CLOSE, STATE_DIR, Settings, in_market_hours  # noqa: E402
from data_handler import InstrumentStore  # noqa: E402
from journal import setup_logging  # noqa: E402


def _parse_hhmm(s: str):
    h, m = (int(x) for x in s.split(":"))
    return h, m


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    ap = argparse.ArgumentParser(description="record the live Kite feed to JSONL")
    ap.add_argument("--until", default=None,
                    help="stop at this IST HH:MM (default: market close 15:30)")
    ap.add_argument("--out", type=Path, default=None,
                    help="output path (default state/recorded_ticks_YYYYMMDD.jsonl)")
    args = ap.parse_args(argv)

    settings = Settings.from_env()
    setup_logging(settings)
    if not settings.kite_api_key:
        print("KITE_API_KEY missing from .env — cannot record the live feed")
        return 1

    today = datetime.now(IST).date()
    if args.until:
        cutoff_h, cutoff_m = _parse_hhmm(args.until)
    else:
        cutoff_h, cutoff_m = MARKET_CLOSE.hour, MARKET_CLOSE.minute
    out = args.out or (STATE_DIR / f"recorded_ticks_{today.strftime('%Y%m%d')}.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)

    store = InstrumentStore.from_csv(STATE_DIR / "instruments_NSE.csv")
    symbols: dict[str, int] = {}
    for s in settings.watchlist:
        try:
            symbols[s] = store.equity(s).token
        except KeyError:
            print(f"  (skip {s}: not in instrument dump)")
    if not symbols:
        print("no resolvable watchlist tokens — aborting")
        return 1

    buf: deque = deque()
    lock = threading.Lock()
    count = {"n": 0}
    per: dict[int, int] = {}                      # token -> tick count
    span = {"first": None, "last": None}          # exchange-ts span
    gaps = {"n": 0}                               # 30s market-hours windows with 0 ticks

    def on_tick(t) -> None:                       # ticker thread: enqueue only
        with lock:
            buf.append({"token": t.instrument_token, "ts": t.exchange_ts.isoformat(),
                        "ltp": t.ltp, "cum": t.volume_cum, "lq": t.last_qty})
            count["n"] += 1
            per[t.instrument_token] = per.get(t.instrument_token, 0) + 1
            if span["first"] is None:
                span["first"] = t.exchange_ts
            span["last"] = t.exchange_ts

    def drain(fh, fsync=False) -> None:
        with lock:
            rows = list(buf)
            buf.clear()
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        fh.flush()
        if fsync:
            os.fsync(fh.fileno())                 # durable: survive sleep/crash

    from brokers.zerodha import ZerodhaBroker
    broker = ZerodhaBroker(settings)
    broker.connect()                              # validates today's token (loud on fail)

    with open(out, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "meta", "real": True, "date": today.isoformat(),
            "capital": settings.capital_override or settings.paper_capital,
            "symbols": symbols,
            "recorded_from": datetime.now(IST).isoformat(),
        }) + "\n")
        fh.flush(); os.fsync(fh.fileno())
        broker.subscribe(list(symbols.values()), on_tick)
        print(f"recording {len(symbols)} symbols -> {out} until "
              f"{cutoff_h:02d}:{cutoff_m:02d} IST (now "
              f"{datetime.now(IST).strftime('%H:%M:%S')})")
        loops = 0
        last_log = time.monotonic()
        last_count = 0
        try:
            while True:
                now = datetime.now(IST)
                if (now.hour, now.minute) >= (cutoff_h, cutoff_m):
                    break
                # watchdog: nudge a connected-but-silent feed (same recovery the
                # live engine drives) so the recording doesn't develop gaps
                broker.check_heartbeat(now)
                time.sleep(2.0)
                loops += 1
                drain(fh, fsync=(loops % 5 == 0))   # fsync ~every 10s
                if time.monotonic() - last_log >= 30:
                    delta = count["n"] - last_count
                    if in_market_hours(now) and delta == 0:
                        gaps["n"] += 1
                        print(f"  {now.strftime('%H:%M:%S')}  ticks={count['n']} "
                              f"(+0)  *** NO TICKS in last 30s — possible gap ***")
                    else:
                        print(f"  {now.strftime('%H:%M:%S')}  ticks={count['n']} (+{delta})")
                    last_log = time.monotonic(); last_count = count["n"]
        finally:
            broker.stop_ticker()
            time.sleep(0.5)
            drain(fh, fsync=True)

    with lock:
        nsym = len(per); lo = min(per.values()) if per else 0
        hi = max(per.values()) if per else 0
        f, l = span["first"], span["last"]
    print(f"\nDONE: {count['n']} ticks -> {out}")
    print(f"  symbols with data: {nsym}/{len(symbols)} | per-symbol min/max: {lo}/{hi}")
    print(f"  exchange-ts span: {f} -> {l}")
    print(f"  30s no-tick windows in market hours (possible gaps): {gaps['n']}")
    if count["n"] == 0:
        return 2
    if nsym < len(symbols) or gaps["n"] > 0:
        print("  WARNING: recording may be incomplete — review before backtesting.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
