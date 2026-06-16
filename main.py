"""Orchestration: startup sequence, event loop, EOD shutdown.

Startup (spec §10): load config → market-calendar check → kill-switch lockout
check → broker init/auth → reconciliation → instrument dump load → resolve
watchlist + current-month index futures tokens → RSI warmup → connect ticker
at 09:10 → event loop.

The loop never sleeps blind: it drains the event queue with a short timeout
and runs a clock pass every iteration, so time-based actions (entry cutoff,
15:15 square-off, EOD) fire even when the feed is silent.

Exit codes: 0 clean EOD · 1 crash/safe-state · 2 kill-switch · 3 refused to
start (lockout/holiday/config) · 4 another session holds state/orb_trader.pid.
"""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import time as time_mod
from dataclasses import replace
from datetime import datetime, time, timedelta

import config
from broker import get_broker
from brokers.base import Tick
from brokers.paper import PaperBroker
from config import (CONNECT_TIME, IST, STATE_DIR, MarketCalendar, Settings,
                    ensure_runtime_dirs, shutdown_due, square_off_due)
from data_handler import DataHandler, InstrumentStore
from journal import TradeJournal, setup_logging
from order_manager import OrderManager
from pidlock import AlreadyRunningError, PidLock
from risk_manager import RiskManager, check_lockout
from strategy import Strategy

logger = logging.getLogger("orb.main")

HARD_DEADLINE = time(15, 25)  # 15:20 EOD + 5min grace → emergency hammer


class UniverseError(RuntimeError):
    """Too few watchlist symbols resolved — refuse to start (exit code 3)."""


class WallClock:
    def now(self) -> datetime:
        return datetime.now(IST)


class SimClock:
    """Replay clock: advances only with tick exchange timestamps."""

    def __init__(self, start: datetime) -> None:
        self._now = config.ensure_aware(start)

    def advance(self, ts: datetime) -> None:
        ts = config.ensure_aware(ts)
        if ts > self._now:
            self._now = ts

    def now(self) -> datetime:
        return self._now


class TradingEngine:
    def __init__(self, settings, broker, data_handler: DataHandler,
                 strategy: Strategy, risk: RiskManager, om: OrderManager,
                 clock) -> None:
        self.settings = settings
        self.broker = broker
        self.dh = data_handler
        self.strategy = strategy
        self.risk = risk
        self.om = om
        self.clock = clock
        self.q: queue.Queue = queue.Queue()
        self.kill_record: dict | None = None
        self._is_paper = isinstance(broker, PaperBroker)
        risk.on_kill = self._on_kill
        om.on_trade_closed = strategy.on_trade_closed
        om.on_trade_adopted = strategy.mark_side_taken
        if self._is_paper:
            # paper fills happen synchronously on the engine thread
            broker.set_order_update_callback(om.on_order_update)
        else:
            # live updates arrive on the ticker thread — enqueue only
            broker.set_order_update_callback(lambda o: self.q.put(("order", o)))

    # -- wiring ----------------------------------------------------------------

    def enqueue_tick(self, tick: Tick) -> None:
        """Feed-thread callback: enqueue and nothing else."""
        self.q.put(("tick", tick))

    def signal_sink(self, signal, now):
        """Strategy → risk gate → order manager; also subscribes the execution
        token (ATM option) so the paper simulator / target logic see premium
        ticks."""
        if signal.kind == "INDEX_OPTION":
            if self._is_paper:
                try:
                    self.broker.register_instruments(
                        [self.strategy.store.by_token(signal.execution_token)])
                except Exception:
                    logger.warning("could not register option meta for %s",
                                   signal.execution_symbol, exc_info=True)
            try:
                self.broker.subscribe([signal.execution_token], self.enqueue_tick)
            except Exception:
                logger.warning("could not subscribe option token %s",
                               signal.execution_token, exc_info=True)
        return self.om.handle_signal(signal, now)

    def _on_kill(self, record: dict) -> None:
        # may fire from any thread; the loop's clock pass acts on it
        self.kill_record = record

    # -- core dispatch ----------------------------------------------------------

    def _process_tick(self, tick: Tick) -> None:
        if self._is_paper:
            self.broker.process_tick(tick)  # fills BEFORE candle/strategy reactions
        self.dh.on_tick(tick)
        self.om.on_tick(tick)

    def _clock_pass(self, now: datetime) -> None:
        self.dh.flush(now)
        self.om.on_clock(now)
        if hasattr(self.broker, "check_heartbeat"):
            self.broker.check_heartbeat(now)
        feed = getattr(self.broker, "feed", None)
        if feed is not None and hasattr(feed, "check_heartbeat"):
            feed.check_heartbeat(now)
        if self.kill_record is not None and not self.om.squareoff_active:
            self.om.start_square_off("KILL_SWITCH", now)
        elif square_off_due(now) and not self.om.squareoff_active:
            self.om.start_square_off("TIME_SQUAREOFF", now)

    def _drain_queue(self, timeout: float) -> None:
        try:
            kind, payload = self.q.get(timeout=timeout)
        except queue.Empty:
            return
        while True:
            if kind == "tick":
                self._process_tick(payload)
            else:
                self.om.on_order_update(payload)
            try:
                kind, payload = self.q.get_nowait()
            except queue.Empty:
                return

    # -- session runners -----------------------------------------------------------

    def run_live(self, tokens: list[int]) -> int:
        """Paper-with-live-feed and real live sessions share this loop."""
        while self.clock.now().time() < CONNECT_TIME:
            logger.info("waiting for %s to connect the ticker (now %s)",
                        CONNECT_TIME, self.clock.now().time())
            time_mod.sleep(15)
        self.broker.subscribe(tokens, self.enqueue_tick)
        logger.info("subscribed %d tokens; entering event loop", len(tokens))
        try:
            while True:
                self._drain_queue(timeout=0.25)
                now = self.clock.now()
                self._clock_pass(now)
                if self.kill_record is not None and self.om.is_flat():
                    return self._shutdown(now, code=2)
                if shutdown_due(now):
                    if self.om.is_flat():
                        return self._shutdown(now, code=0)
                    if now.time() >= HARD_DEADLINE:
                        logger.critical("HARD DEADLINE: still not flat — "
                                        "emergency square_off_all hammer")
                        self.broker.square_off_all(self.om.tag_prefix)
                        return self._shutdown(now, code=1)
        except KeyboardInterrupt:
            logger.warning("operator interrupt — safe-state then exit")
            self._safe_state(self.clock.now())
            return 1
        except Exception:
            logger.critical("UNHANDLED EXCEPTION in event loop", exc_info=True)
            self._safe_state(self.clock.now())
            return 1

    def run_replay(self, ticks) -> int:
        """Deterministic replay: the sim clock advances with tick timestamps;
        the identical pipeline runs underneath."""
        try:
            for tick in ticks:
                self.clock.advance(tick.exchange_ts)
                self._process_tick(tick)
                self._clock_pass(self.clock.now())
                if self.kill_record is not None and self.om.is_flat():
                    return self._shutdown(self.clock.now(), code=2)
            # feed exhausted: walk the clock to shutdown so EOD logic runs
            end = self.clock.now().replace(hour=config.SHUTDOWN_TIME.hour,
                                           minute=config.SHUTDOWN_TIME.minute,
                                           second=1, microsecond=0)
            self.clock.advance(end)
            for _ in range(10):  # a few passes for square-off bookkeeping
                self._clock_pass(self.clock.now())
                if self.om.is_flat():
                    break
            code = 2 if self.kill_record is not None else 0
            return self._shutdown(self.clock.now(), code=code)
        except Exception:
            logger.critical("UNHANDLED EXCEPTION in replay", exc_info=True)
            self._safe_state(self.clock.now())
            return 1

    # -- shutdown paths ---------------------------------------------------------------

    def _safe_state(self, now: datetime) -> None:
        try:
            if not self.om.squareoff_active:
                if self.settings.panic_squareoff and self.om.open_trade_count() > 0:
                    self.om.start_square_off("PANIC", now)
                else:
                    self.broker.square_off_all(self.om.tag_prefix)
        except Exception:
            logger.critical("safe-state attempt failed", exc_info=True)
        self._stop_feed()

    def _stop_feed(self) -> None:
        for obj in (self.broker, getattr(self.broker, "feed", None)):
            if obj is not None and hasattr(obj, "stop_ticker"):
                try:
                    obj.stop_ticker()
                except Exception:
                    logger.warning("ticker stop failed", exc_info=True)

    def _shutdown(self, now: datetime, code: int) -> int:
        flat = self.om.is_flat()
        summary = self.om.eod_summary()
        if self._is_paper:
            summary["paper_day_realized"] = round(self.broker.day_realized_pnl, 2)
        summary["risk_realized_net"] = round(self.risk.realized_pnl, 2)
        level = logging.INFO if flat else logging.CRITICAL
        logger.log(level, "EOD REPORT %s | flat=%s | exit_code=%d | %s",
                   now.isoformat(), flat, code, summary)
        if self.kill_record is not None:
            logger.critical("session ended via KILL SWITCH: %s", self.kill_record)
        self._stop_feed()
        return code


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def load_instrument_store() -> InstrumentStore | None:
    paths = [STATE_DIR / "instruments_NSE.csv", STATE_DIR / "instruments_NFO.csv"]
    have = [p for p in paths if p.exists()]
    if not have:
        return None
    return InstrumentStore.from_csv(*have)


def build_engine(settings, broker, store: InstrumentStore | None, today,
                 clock, state_dir=None, journal_path=None) -> TradingEngine:
    """Wire every component. Raises LockedOutError if today is locked out."""
    margins_cash = None
    if settings.capital_override is None:
        margins_cash = broker.get_margins().get("available_cash", 0.0)
    capital = settings.capital_override or margins_cash
    logger.info("capital snapshot for the day: %.2f (%s)", capital,
                "override" if settings.capital_override else "broker margins")
    risk = RiskManager(settings, capital, today, state_dir=state_dir)
    journal = TradeJournal(journal_path)
    om = OrderManager(settings, broker, risk, journal, today, state_dir=state_dir)
    dh = DataHandler(settings)
    engine_holder: list[TradingEngine] = []

    def sink(signal, now):
        return engine_holder[0].signal_sink(signal, now)

    def ltp_lookup(token: int):
        try:
            return broker.get_ltp([token]).get(token)
        except Exception:
            logger.warning("ltp lookup failed for %s", token, exc_info=True)
            return None

    strat = Strategy(settings, dh, store, sink, ltp_lookup=ltp_lookup,
                     today=today, state_dir=state_dir or STATE_DIR)
    dh.add_on_candle_close(strat.on_candle_close)
    dh.add_on_candle_close(om.on_candle_close)
    engine = TradingEngine(settings, broker, dh, strat, risk, om, clock)
    engine_holder.append(engine)
    return engine


def resolve_universe(engine: TradingEngine, store: InstrumentStore,
                     settings, today) -> list[int]:
    """Watchlist equities + current-month index futures (signal instruments)."""
    tokens: list[int] = []
    metas = []
    resolved: list[str] = []
    skipped: list[str] = []
    for symbol in settings.watchlist:
        try:
            meta = store.equity(symbol)
        except KeyError:
            skipped.append(symbol)
            continue
        engine.strategy.track_equity(meta)
        metas.append(meta)
        tokens.append(meta.token)
        resolved.append(symbol)
    # A silent universe shrink (a delisting/rename/typo dropping a symbol with
    # only a per-line warning) is exactly the drift class that bit us — make
    # the count loud, and let an operator set a hard floor.
    requested = len(settings.watchlist)
    if skipped:
        logger.warning("WATCHLIST SHRANK: %d/%d equities resolved — %d skipped "
                       "(not in instrument dump): %s", len(resolved), requested,
                       len(skipped), ", ".join(skipped))
    else:
        logger.info("watchlist: all %d equities resolved", requested)
    if len(resolved) < settings.watchlist_min_resolved:
        raise UniverseError(
            f"only {len(resolved)}/{requested} watchlist equities resolved, "
            f"below WATCHLIST_MIN_RESOLVED={settings.watchlist_min_resolved} — "
            f"refusing to start (skipped: {', '.join(skipped) or 'none'}). "
            f"Re-run scripts/fetch_instruments.py or fix WATCHLIST.")

    index_resolved: list[str] = []
    if settings.enable_index_options:
        for underlying in settings.index_underlyings:
            try:
                fut = store.current_month_future(underlying, today)
            except KeyError:
                logger.warning("no current-month future for %s — skipped", underlying)
                continue
            engine.strategy.track_index_future(underlying, fut)
            metas.append(fut)
            tokens.append(fut.token)
            index_resolved.append(underlying)
    if isinstance(engine.broker, PaperBroker):
        engine.broker.register_instruments(metas)
    logger.info("universe resolved: %d signal instruments — %d equities%s",
                len(tokens), len(resolved),
                f" + {len(index_resolved)} index futures ({', '.join(index_resolved)})"
                if index_resolved else " (index options OFF)")
    return tokens


def warmup_rsi(engine: TradingEngine, calendar: MarketCalendar, today) -> None:
    """Seed RSI(14, 5m) from the previous session if the historical API is
    available; otherwise suppress the filter per instrument (spec §7.3)."""
    prev = today - timedelta(days=1)
    while not calendar.is_trading_day(prev):
        prev -= timedelta(days=1)
    start = datetime.combine(prev, config.MARKET_OPEN, tzinfo=IST)
    end = datetime.combine(prev, config.MARKET_CLOSE, tzinfo=IST)
    for token in engine.strategy.tracked_tokens():
        candles = None
        try:
            candles = engine.broker.get_historical_candles(token, "5minute",
                                                           start, end)
        except Exception:
            logger.warning("historical fetch raised for %s", token, exc_info=True)
        if candles:
            engine.strategy.seed_rsi(token, [c["close"] for c in candles])
        else:
            engine.strategy.mark_rsi_unavailable(token)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="ORB-Trader: NSE intraday ORB+VWAP+RSI system")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--paper", action="store_true",
                      help="paper trading against the live tick feed (default)")
    mode.add_argument("--live", action="store_true",
                      help="LIVE trading: also requires LIVE_TRADING=true in .env")
    mode.add_argument("--replay", metavar="TICKFILE",
                      help="replay a recorded/synthetic tick file through the "
                           "paper pipeline")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    settings = Settings.from_env()
    ensure_runtime_dirs()
    setup_logging(settings)

    if args.live:
        if not settings.live_trading:
            logger.critical("--live given but LIVE_TRADING is not true in .env "
                            "— refusing. BOTH are required for live trading.")
            return 3
        settings = replace(settings, mode="live")
        logger.warning("LIVE MODE ARMED: real orders will be placed.")
    else:
        settings = replace(settings, mode="paper")

    if args.replay:
        from scripts.replay import run_replay_file
        return run_replay_file(settings, args.replay)

    # single-instance guard (REVIEW N1): one live/paper session per state dir.
    # Replays (above) are state-isolated and deliberately exempt — see pidlock.py.
    pid_lock = PidLock(STATE_DIR)
    try:
        pid_lock.acquire()
    except AlreadyRunningError as exc:
        logger.critical("%s — refusing to start (exit code 4). If pid %s is "
                        "not an ORB-Trader session, remove the file manually.",
                        exc, exc.owner_pid)
        return 4
    try:
        today = datetime.now(IST).date()
        calendar = MarketCalendar()
        ok, reason = calendar.check(today)
        if not ok:
            logger.critical("not a trading day: %s — exiting", reason)
            return 3
        lock = check_lockout(today)
        if lock is not None:
            logger.critical("KILL-SWITCH LOCKOUT active: %s — refusing to trade "
                            "until the next calendar date", lock)
            return 3

        store = load_instrument_store()
        if store is None:
            logger.critical("no instrument dump in state/ — run "
                            "`python scripts/fetch_instruments.py` first "
                            "(needs Kite credentials)")
            return 3

        # broker: live -> Zerodha; paper -> PaperBroker over the live Zerodha feed
        feed = None
        if settings.mode == "paper":
            if settings.kite_api_key:
                try:
                    from brokers.zerodha import ZerodhaBroker
                    feed = ZerodhaBroker(settings)
                except RuntimeError as exc:
                    logger.critical("paper mode needs the live tick feed but Kite "
                                    "auth failed: %s", exc)
                    return 3
            else:
                logger.critical("paper mode without KITE_API_KEY has no tick "
                                "source — fill .env (read-only use) or run "
                                "--replay for offline sessions")
                return 3
        broker = get_broker(settings, feed=feed)
        broker.connect()

        engine = build_engine(settings, broker, store, today, WallClock())
        engine.om.reconcile_startup(datetime.now(IST))
        try:
            tokens = resolve_universe(engine, store, settings, today)
        except UniverseError as exc:
            logger.critical("%s", exc)
            return 3
        if not tokens:
            logger.critical("nothing to trade — universe is empty")
            return 3
        warmup_rsi(engine, calendar, today)
        return engine.run_live(tokens)
    finally:
        # every shutdown path — clean EOD, kill-switch, crash, refused start —
        # passes through here; release() never deletes a lock we don't own
        pid_lock.release()


if __name__ == "__main__":
    sys.exit(main())
