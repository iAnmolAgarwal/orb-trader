"""Download + cache the instrument master (NSE equities + NFO derivatives).

Run once each morning after generate_token.py. Every lot size, tick size,
strike and expiry the system uses at runtime comes ONLY from these cached
dumps — never hardcoded (contract specs and weekly-expiry availability change;
spec §5.2).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from config import STATE_DIR, Settings, ensure_runtime_dirs  # noqa: E402

COLUMNS = ["instrument_token", "tradingsymbol", "name", "instrument_type",
           "expiry", "strike", "lot_size", "tick_size", "exchange"]


def main() -> int:
    settings = Settings.from_env()
    ensure_runtime_dirs()
    try:
        from brokers.zerodha import ZerodhaBroker
        broker = ZerodhaBroker(settings)
        broker.connect()
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 1
    for exchange in ("NSE", "NFO"):
        rows = broker.get_instruments(exchange)
        df = pd.DataFrame(rows)
        df = df[[c for c in COLUMNS if c in df.columns]]
        out = STATE_DIR / f"instruments_{exchange}.csv"
        df.to_csv(out, index=False)
        print(f"OK: {len(df)} {exchange} instruments -> {out}")
    print("Instrument cache ready. Refresh it every trading morning.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
