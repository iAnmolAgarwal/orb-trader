"""Logging setup (rotating file + concise console, ISO-8601 IST timestamps)
and the append-only trade journal CSV."""

from __future__ import annotations

import csv
import logging
import logging.handlers
from datetime import datetime
from pathlib import Path

from config import IST, LOGS_DIR, ensure_runtime_dirs

JOURNAL_COLUMNS = [
    "date", "symbol", "side", "qty", "lots",
    "entry_time", "entry_price", "initial_sl",
    "exit_time", "exit_price", "exit_reason",
    "pnl_rupees", "r_multiple",
    "entry_order_id", "sl_order_id", "exit_order_id", "tag",
]

_configured = False


class ISTFormatter(logging.Formatter):
    """ISO-8601 timestamps in IST regardless of host timezone."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created, IST).isoformat(timespec="milliseconds")


def setup_logging(settings, log_dir: Path | None = None) -> None:
    """Root logger: RotatingFileHandler (10 MB x 5 backups) + concise console.
    Modules log through child loggers ('orb.<module>'). Idempotent."""
    global _configured
    if _configured:
        return
    ensure_runtime_dirs()
    log_dir = log_dir or LOGS_DIR
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "orb_trader.log", maxBytes=10 * 1024 * 1024, backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(getattr(logging, settings.log_level, logging.INFO))
    file_handler.setFormatter(ISTFormatter(
        "%(asctime)s %(levelname)-8s %(name)s %(message)s"))
    root.addHandler(file_handler)

    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(ISTFormatter("%(asctime)s %(levelname)-5s %(message)s"))
    root.addHandler(console)

    # third-party chatter stays out of the console
    for noisy in ("urllib3", "twisted", "autobahn", "kiteconnect"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True


class TradeJournal:
    """Append-only CSV, one row per completed round-trip trade."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or LOGS_DIR / "trade_journal.csv"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, **fields) -> None:
        unknown = set(fields) - set(JOURNAL_COLUMNS)
        if unknown:
            raise ValueError(f"unknown journal fields: {sorted(unknown)}")
        is_new = not self.path.exists()
        with open(self.path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=JOURNAL_COLUMNS)
            if is_new:
                writer.writeheader()
            writer.writerow({col: fields.get(col, "") for col in JOURNAL_COLUMNS})

    def rows(self) -> list[dict]:
        if not self.path.exists():
            return []
        with open(self.path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
