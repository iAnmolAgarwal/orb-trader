"""Read-only live-feed smoke test.

Connects the Kite websocket and prints incoming ticks for a few seconds, then
exits cleanly. Places NO orders, writes NO state, takes NO PID lock — it only
proves (a) today's access token is valid and (b) the feed is delivering ticks.
Safe to run any time the market is open, while the bot is NOT running.

    venv/bin/python scripts/feed_smoke.py [SECONDS]   # default 20
"""

from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import IST, STATE_DIR, Settings  # noqa: E402
from data_handler import InstrumentStore  # noqa: E402
from journal import setup_logging  # noqa: E402


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    secs = int(argv[0]) if argv else 20

    settings = Settings.from_env()
    setup_logging(settings)
    if not settings.kite_api_key:
        print("KITE_API_KEY missing from .env — cannot test the live feed")
        return 1

    store = InstrumentStore.from_csv(STATE_DIR / "instruments_NSE.csv")
    symbols = list(settings.watchlist[:3]) or ["RELIANCE"]
    tokens, resolved = [], []
    for s in symbols:
        try:
            tokens.append(store.equity(s).token)
            resolved.append(s)
        except KeyError:
            print(f"  (skip {s}: not in instrument dump)")
    if not tokens:
        print("no resolvable watchlist tokens — aborting")
        return 1

    # imported here so the module loads even without kiteconnect installed
    from brokers.zerodha import ZerodhaBroker
    broker = ZerodhaBroker(settings)
    broker.connect()  # validates today's token — raises loudly if expired/rejected

    count = {"n": 0}
    last: dict[int, float] = {}

    def on_tick(t) -> None:           # fires on the ticker thread
        count["n"] += 1
        last[t.instrument_token] = t.ltp

    broker.subscribe(tokens, on_tick)
    print(f"subscribed {resolved} {tokens}; collecting ticks for {secs}s "
          f"(now {datetime.now(IST).strftime('%H:%M:%S')} IST)")
    try:
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            time.sleep(1.0)
            print(f"  ticks={count['n']:6d}  last_ltp={last}")
    finally:
        broker.stop_ticker()

    print(f"\nDONE: {count['n']} ticks in {secs}s.")
    if count["n"] == 0:
        print("WARNING: zero ticks. Check (1) today's token is valid, (2) the "
              "market is in continuous session, (3) the subscription. A brief "
              "lull is normal, but liquid names should not be silent for 20s.")
        return 2
    print("Live feed is working.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
