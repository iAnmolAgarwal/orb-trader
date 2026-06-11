# PLAN.md — ORB-Trader Build Plan

Written first, per spec §13.1. This records the build order, the module dependency
graph, and the decisions I intend to make where the spec leaves room. Final
decisions and their rationale are also recorded in `README.md → Assumptions &
Approximations`.

## 1. Environment facts (verified before planning)

- Python **3.13.4** (Framework build) — satisfies "3.11+".
- PyPI reachable; `venv` + pinned `requirements.txt` will be used.
- **pandas-ta decision (spec §1):** `pandas-ta`'s published build requires
  `numpy<2`, and NumPy 1.x has **no wheels for Python 3.13** — a real conflict
  in this environment. Additionally, `pandas-ta`'s RSI uses an EWM-form RMA
  (no SMA seed), which does **not** match a classic hand-computed Wilder RSI
  to 4 decimal places in the seed region that §12's fixture covers. Per the
  spec's explicit fallback, RSI (Wilder, SMA-seeded) and session VWAP are
  implemented **natively** as small pure functions (`strategy.py` /
  `data_handler.py`). `pandas-ta` is therefore *not* a dependency.

## 2. Module dependency graph (arrows point at dependencies)

```
main.py ──► config, broker(factory), data_handler, strategy, risk_manager,
            order_manager, journal
strategy.py ──► config, data_handler (candles/VWAP/ORB), brokers.base (types)
order_manager.py ──► config, brokers.base, risk_manager, journal
risk_manager.py ──► config, brokers.base (types)
data_handler.py ──► config, brokers.base (Tick)
broker.py (factory) ──► brokers.paper, brokers.zerodha (lazy)
brokers/zerodha.py ──► kiteconnect   ◄── ONLY importer of kiteconnect
brokers/paper.py ──► brokers.base
journal.py ──► config
scripts/* ──► broker / brokers.zerodha helpers (never kiteconnect directly)
```

Structural guarantees:
- `kiteconnect` is imported **only** in `brokers/zerodha.py` (enforced by
  `tests/test_architecture.py`). `scripts/generate_token.py` goes through
  helper functions exported by `brokers/zerodha.py`.
- `OrderManager` takes `RiskManager` as a constructor dependency and is the
  only component that calls `broker.place_order` for trades; every signal
  passes `RiskManager.approve()` structurally before any order exists.

## 3. Build order (bottom-up, tests alongside each step)

1. Scaffold: dirs, `.gitignore`, `.env.example`, `requirements.txt`, venv,
   pip install, import smoke check. `git init`, first commit.
2. `config.py` (+ `MarketCalendar`, IST time-gate helpers) + `data/nse_holidays.csv`
   → `tests/test_time_rules.py`.
3. `brokers/base.py` (dataclasses + `BaseBroker` ABC) + `brokers/paper.py`
   + `broker.py` factory.
4. `data_handler.py` (CandleBuilder, opening range, session VWAP,
   `InstrumentStore`) + `WilderRSI` in `strategy.py`
   → `tests/test_candles.py`, `tests/test_indicators.py`.
5. `journal.py` (logging setup + trade journal CSV).
6. `risk_manager.py` → `tests/test_position_sizing.py`, `tests/test_kill_switch.py`.
7. `order_manager.py` → `tests/test_order_manager.py` (MockBroker).
8. `strategy.py` (full ORB state machine) → `tests/test_strategy.py`.
9. `brokers/zerodha.py` → `tests/test_architecture.py`.
10. `main.py` (engine, clocks, event loop, EOD).
11. `scripts/` (`generate_token.py`, `fetch_instruments.py`, `replay.py`
    with synthetic-session generators).
12. Integration: `tests/test_replay_integration.py` (normal session ends flat
    + journal consistent; losing session trips kill-switch; same-day restart
    refused). Full suite green → `README.md` → final commit.

Commit after each numbered step with a meaningful message.

## 4. Key design decisions (made up front, to keep modules consistent)

- **Event model:** single `queue.Queue` of events drained by the main loop.
  Network threads (KiteTicker) only normalize + enqueue. In paper/replay mode
  the engine dispatches each tick to `PaperBroker.process_tick` (fills) →
  `DataHandler.on_tick` (candles) → `OrderManager.on_tick` (software target /
  underlying-SL monitoring) → clock checks. Deterministic and thread-safe.
- **Clock:** `WallClock` (live/paper) vs `SimClock` (replay; advances with
  tick exchange timestamps). All gating functions take an aware-IST `now` and
  raise on naive datetimes. Time actions fire from the clock each loop
  iteration, never from tick arrival alone, and never via long `sleep()`.
- **Candles:** 1-minute candles bucketed by exchange timestamp are the single
  source of truth; 5-minute and the 09:15:00–09:29:59 opening range aggregate
  from finalized 1m candles. Per-candle volume = diff of day-cumulative
  volume, guarded `max(0, now−prev)` with None/reset handling. Zero-tick
  minutes synthesize OHLC=prev-close/vol-0 candles (keeps RSI continuous).
- **Entry window:** evaluations only on finalized 1m closes; a candle is
  entry-eligible iff `candle.start >= 09:30:00` and evaluation time
  `< 14:45:00`. RiskManager re-checks the cutoff as defense in depth.
- **Bracket synthesis:** hard SL rests at the broker the moment entry fills;
  target is software-managed (on target cross: cancel SL **first**, then place
  marketable exit). Never SL + target resting simultaneously (no exchange OCO
  with `variety="regular"`; both could fill in a fast market).
- **Index options:** signals/levels/trailing computed on current-month index
  **futures** (spot has no volume → no VWAP); execution in nearest-expiry ATM
  CE/PE resolved from the instrument dump. Broker-resting order for options is
  the **premium catastrophe stop** (entry_premium × (1 − 40%)); underlying
  SL/target/trail are software-monitored on futures ticks → option exited with
  marketable limit. Sizing uses `underlying_SL_distance × DELTA_EST (0.5)`.
- **Kill switch:** realized PnL (incl. per-trade cost estimate) ≤ −3% ×
  day-capital trips exactly once → cancel-all, square-off, stop ticker, write
  `state/lockout_YYYYMMDD.json`, exit. Startup refuses to trade if today's
  lockout file exists; resets only by calendar date.
- **Paper fills:** market/marketable-limit fill on the next tick ± configured
  slippage (in ticks); SL (stop-limit) triggers on trigger-cross and fills only
  if price is within the limit band (a gapping market can leave it unfilled —
  square-off escalation handles that); SL-M fills at trigger-cross ± slippage.
- **Replay scenarios use equities only.** The options execution path is fully
  unit-tested with mocks; simulating a believable option premium stream in the
  synthetic replay file would test the simulator, not the bot. Documented in
  README → Assumptions.
- **Journal:** append-only CSV at `logs/trade_journal.csv` (logs/ is
  gitignored); rotating logs in `logs/orb_trader.log`.
- **Tags:** `ORB<ddmm><seq>` (≤ 20 chars, alphanumeric) on every order;
  startup reconciliation adopts tagged positions with a matching state file,
  flattens tagged orphans loudly (policy configurable).

## 5. Open decisions to settle during the build

- Exact pinned versions: taken from `pip freeze` after install (latest stable
  at build time).
- NSE holiday seed list for 2026: placeholder values, clearly marked in
  `data/nse_holidays.csv` + README instruction to maintain it.
- Paper-mode capital default if `CAPITAL_OVERRIDE` unset and broker margins
  unavailable: ₹5,00,000 (conservative; logged at startup).
