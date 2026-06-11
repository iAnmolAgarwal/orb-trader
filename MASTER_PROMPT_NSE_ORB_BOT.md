# MASTER PROMPT — Build "ORB-Trader": A Modular Intraday Trading System for NSE Equities & Index Options (NFO)

You are operating as a senior quantitative developer and systems architect. Build, test, and document a complete, production-grade intraday trading system in this (empty) project directory. Work autonomously end-to-end: do not pause to ask questions. Where this spec is ambiguous, make a conservative, well-reasoned decision and record it in `README.md → Assumptions & Approximations`. Do not declare the build complete until every item in §14 (Definition of Done) is satisfied.

---

## 0. Non-Negotiable Guardrails (read before writing any code)

1. **Paper mode is the default.** Live order placement requires BOTH `LIVE_TRADING=true` in `.env` AND an explicit `--live` CLI flag. Every other invocation runs the identical pipeline against a `PaperBroker`.
2. **Never place a real order during this build.** If real API keys happen to exist in `.env`, you may only call read-only endpoints (profile, margins, instruments, LTP) for smoke verification. All order-path development and testing uses mocks and the `PaperBroker`.
3. **No secrets in code or git.** All credentials load via `python-dotenv` from `.env`. Provide `.env.example`. `.gitignore` must cover `.env`, `state/`, `logs/`, and any token files.
4. **Never invent broker API signatures.** Use the official `kiteconnect` package (`KiteConnect` for REST, `KiteTicker` for the WebSocket). If unsure of a method's signature or return shape, inspect the installed package source/docstrings (`inspect.signature`, `help()`) instead of guessing.
5. **Do not automate the Zerodha login/2FA flow.** Access tokens are generated each morning via a human-in-the-loop helper script (§5.2). Automating TOTP/login scraping violates broker terms — do not implement it even as an "option."
6. **All datetimes are timezone-aware IST** via `zoneinfo.ZoneInfo("Asia/Kolkata")`. A naive datetime anywhere in the codebase is a bug.
7. **Crash-safe by design.** On every startup, reconcile state from the broker (open orders/positions carrying this bot's order tag) before doing anything else. Never assume a clean slate.
8. **The risk module is a hard gate.** No order may reach any broker implementation without passing `RiskManager.approve()`. Enforce this structurally (the order manager takes the risk manager as a dependency), not by convention.

---

## 1. Tech Stack & Environment

- Python **3.11+**, local `venv`.
- `requirements.txt` with pinned versions:
  - `kiteconnect` (latest stable), `pandas`, `python-dotenv`, `pytest`, `pytest-mock`, `freezegun` (for clock tests).
  - `pandas-ta` for indicators — **known issue:** the published `pandas-ta` build imports `numpy.NaN`, which breaks on NumPy ≥ 2.0. Resolve by pinning a compatible `numpy<2`, or, if any conflict arises in this environment, implement RSI (Wilder) and VWAP natively in `strategy.py`/`data_handler.py` — they are small, pure functions. Either way, the unit tests in §12 are the source of truth for correctness. Record whichever path you took in the README.
- Do **not** add a raw `websockets` client for Zerodha. Kite's tick feed is a proprietary binary protocol already handled by the official `KiteTicker`. Our own broker-agnostic streaming interface (§5.1) sits *above* it — that is where the modularity lives.
- Use stdlib `logging` with `RotatingFileHandler` (§11). No print statements outside `scripts/`.

---

## 2. Repository Layout

```
orb-trader/
├── .env.example
├── .gitignore
├── requirements.txt
├── README.md
├── PLAN.md                  # your build plan, written first
├── config.py                # env loading, constants, market timings, watchlist
├── broker.py                # broker factory/facade: get_broker(mode) -> BaseBroker
├── brokers/
│   ├── __init__.py
│   ├── base.py              # BaseBroker ABC + shared dataclasses (Tick, Order, Position, Fill)
│   ├── zerodha.py           # Kite Connect implementation (REST + KiteTicker adapter)
│   └── paper.py             # PaperBroker: simulated fills against the live/replayed tick stream
├── data_handler.py          # tick ingestion, 1m/5m candle construction, VWAP engine
├── strategy.py              # ORB state machine, VWAP/RSI confirmation, signal generation
├── risk_manager.py          # position sizing, daily kill-switch, approval gate
├── order_manager.py         # synthetic bracket lifecycle, OCO logic, trailing stop
├── journal.py               # trade journal CSV + logging setup
├── main.py                  # orchestration / event loop
├── scripts/
│   ├── generate_token.py    # morning access-token helper (human in the loop)
│   ├── fetch_instruments.py # download + cache instrument master
│   └── replay.py            # tick-replay harness for integration testing
├── data/
│   └── nse_holidays.csv     # editable holiday calendar (seed with placeholder + README note to update)
├── state/                   # runtime JSON state (gitignored)
├── logs/                    # gitignored
└── tests/
```

Design note: the requested `broker.py` exists as a thin **factory/facade** so that strategy, risk, and order code import only `broker.get_broker()` and the `BaseBroker` interface. Swapping Zerodha for Upstox or Angel One later means adding one new adapter file in `brokers/` and changing one config value — zero changes in `strategy.py`, `risk_manager.py`, or `order_manager.py`. Enforce this with an import-linting check in tests (no module outside `brokers/` may import `kiteconnect`).

---

## 3. Market Clock & Time Rules (all IST)

| Time | Action |
|---|---|
| Pre-market (manual) | Operator runs `scripts/generate_token.py` (Kite access tokens expire daily and are flushed early morning — assume a fresh token is required every trading day) |
| 09:10 | Initialize WebSocket, authenticate, subscribe watchlist tokens |
| 09:15 | Begin tick capture; opening-range construction starts |
| 09:30 | First 15-min candle finalized → ORB high/low locked → **entries open** |
| 14:45 | Hard cutoff: no new entries (exits/trailing continue) |
| 15:15 | Hard auto square-off of all open positions + cancel all open orders |
| 15:20 | Verify flat, write EOD summary, graceful shutdown |

**Spec reconciliation (deliberate):** entries cannot logically begin at 09:15 because a 15-minute opening range does not exist until 09:30. 09:15–09:30 is the scanning/range-building window; the first eligible entry signal is on the close of the first 1-minute candle at/after 09:30. Implement exactly this.

Additional clock rules:
- A `MarketCalendar` class: refuse to run on weekends and on dates listed in `data/nse_holidays.csv`; log a clear warning if the calendar file looks stale (no future dates).
- Never schedule with long blind `sleep()` calls. The main loop consumes ticks and checks a market-clock object each iteration; time-based actions (entry cutoff, square-off) trigger from the clock, not from tick arrival, so they fire even if the feed goes quiet.
- Zerodha's own RMS force-closes leftover MIS positions in the final minutes of the session and levies a per-position charge — our 15:15 square-off exists precisely to finish *before* that. The 15:15 routine must escalate (re-place at progressively more aggressive marketable limit prices) until `positions()` confirms flat, with loud log alerts if not flat by 15:18.

---

## 4. `config.py`

Loads `.env`; exposes a frozen config object. Include at minimum:

- `MODE` (paper/live), `LIVE_TRADING` flag, broker name.
- `CAPITAL_OVERRIDE` (if unset, fetch available equity cash from the broker margins endpoint at startup and snapshot it for the day).
- `RISK_PER_TRADE = 0.01`, `DAILY_LOSS_LIMIT = 0.03`, `MAX_TRADES_PER_DAY`, `MAX_CONCURRENT_POSITIONS`.
- All timings from §3 as `time` constants; ORB window definition; RSI length 14 on 5-minute timeframe with overbought 70 / oversold 30; trail activation at 1R; default target 2R (configurable).
- `WATCHLIST`: a configurable list of liquid NSE equity symbols, plus `INDEX_UNDERLYINGS = ["NIFTY", "BANKNIFTY"]`. Note in comments that KiteTicker has a per-connection subscription cap (~3,000 tokens) — keep the watchlist modest.
- Order behavior knobs: entry order style (marketable limit by default, with tick-offset buffer), SL protection offset for option stop-limit orders, freak-tick rejection threshold, paper-mode slippage assumption.
- `PRODUCT = "MIS"` everywhere. The bot trades intraday leverage only.

---

## 5. Broker Layer

### 5.1 `brokers/base.py`
Dataclasses: `Tick(instrument_token, ltp, exchange_ts, volume_cum, last_qty)`, `Order`, `Position`, `Fill`. ABC `BaseBroker` with: `connect()`, `get_margins()`, `get_ltp(tokens)`, `get_instruments(exchange)`, `place_order(...) -> order_id`, `modify_order(...)`, `cancel_order(...)`, `get_orders()`, `get_positions()`, `subscribe(tokens, on_tick)`, `set_order_update_callback(cb)`, `square_off_all(tag)`. Document each method's contract precisely — adapters for other brokers will be written against these docstrings.

### 5.2 `brokers/zerodha.py` — implementation realities (encode all of these)
- **Auth:** read `KITE_API_KEY`, `KITE_API_SECRET`, and the day's `KITE_ACCESS_TOKEN` from env/token file. If the token is missing or rejected, raise an actionable error pointing the operator to `scripts/generate_token.py`. That script prints the Kite login URL, the operator logs in in a browser, pastes back the `request_token`, and the script exchanges it (`generate_session`) and writes the access token to the token file. No 2FA automation.
- **Bracket/Cover orders are discontinued at Zerodha.** Do not attempt the `bo`/`co` varieties. The bracket behavior is synthesized in `order_manager.py` (§9) with `variety="regular"` orders.
- **Stop orders:** for equities, the SL leg may be `SL-M`. For **options, SL-M is not available** — use `SL` (stop-limit) with `limit price = trigger ± protection_offset` from config so the stop actually fills through a fast move.
- **Entries/exits as marketable limits:** brokers restrict market orders on options (and they're dangerous in thin strikes anyway). Standardize on LIMIT orders priced through the touch (buy at LTP + n ticks, sell at LTP − n ticks), with the option of plain MARKET for liquid equities via config.
- **Tagging & idempotency:** every order carries a short alphanumeric `tag` (Kite tags are length-limited — keep ≤ 20 chars, e.g. `ORB` + ddmm + seq) so startup reconciliation can identify this bot's orders. **Never blind-retry `place_order` on a timeout** — first re-fetch the order book and check whether the order landed; only then retry. Wrap transient REST failures in jittered exponential backoff for safe (read/modify/cancel) calls.
- **Rate limiting:** centralize a token-bucket throttle in this adapter (conservative ~3 req/s for general endpoints; order operations comfortably under Kite's documented caps of 10/s, 200/min, 3,000/day). Nothing outside the adapter talks to the REST client directly.
- **WebSocket:** run `KiteTicker` threaded; `on_ticks` must do nothing except normalize and push `Tick` objects into a thread-safe `queue.Queue` consumed by the main loop — keep the network thread non-blocking. Subscribe in FULL mode. Implement `on_reconnect` (resubscribe everything), `on_error`/`on_close` logging, and a heartbeat watchdog: if no tick arrives for N seconds during market hours, log loudly and force reconnect.
- **Order updates:** register `on_order_update` from the ticker for near-instant fill detection; back it up with a low-frequency `get_orders()` poll as reconciliation.
- **Instrument master:** `scripts/fetch_instruments.py` downloads `kite.instruments("NSE")` + `kite.instruments("NFO")` once per day and caches to `state/`. All `lot_size`, `tick_size`, strike ladders, and expiry dates come **only** from this dump at runtime. **Never hardcode lot sizes or expiry weekdays** — SEBI/exchange rules on contract sizes and weekly-expiry availability have changed repeatedly; deriving them from the live dump makes the bot immune to those changes. "Nearest expiry" = minimum expiry date ≥ today among that underlying's option instruments.

### 5.3 `brokers/paper.py`
Implements `BaseBroker` against the same tick stream: market/marketable-limit orders fill at the next tick ± configured slippage; SL and limit orders fill when a tick crosses the trigger/limit; maintains positions, realized PnL, and an order book; emits the same order-update callbacks. This is what `--paper` (default) and the replay harness run against.

---

## 6. `data_handler.py` — Tick Ingestion & Candle Construction

- Consume normalized `Tick`s from the queue. Bucket by **`exchange_timestamp`** (never local arrival time), flooring to the minute.
- **Per-candle volume = difference of the day-cumulative volume field** between buckets (`max(0, cum_now − cum_prev)`), guarded against resets/None. This is the only correct way to get per-minute volume from Kite ticks — last-traded-quantity summation undercounts.
- **Index spot ticks carry no volume**, so VWAP is undefined on NIFTY/BANKNIFTY spot. Therefore: for index strategies, the *signal instrument* is the **current-month index futures contract** (real volume → valid VWAP, ORB, RSI), while *execution* happens in the ATM option (§7.4). Resolve the futures token from the instrument dump at startup.
- 1-minute candles are the atomic unit; 5-minute and the 09:15–09:30 opening range are aggregated from finalized 1-minute candles (single source of truth — never resample raw ticks twice). ORB bounds are inclusive of 09:15:00 through 09:29:59 by exchange timestamp.
- A candle finalizes on the first tick of the next bucket **or** a clock-based flush (so illiquid symbols still close candles). For a minute with zero ticks, synthesize a candle with OHLC = previous close, volume 0, and document this choice (it keeps RSI continuous).
- **Session VWAP:** cumulative Σ(typical_price × volume) / Σ(volume) from 09:15, typical price = (H+L+C)/3 on 1-minute candles, reset daily.
- Data hygiene: drop out-of-order ticks older than the current bucket (log them); reject freak ticks deviating more than the configured % from the last price unless confirmed by the subsequent tick.
- Expose thread-safe `get_candles(token, timeframe)` returning copies, and an `on_candle_close` event hook that the strategy subscribes to.

---

## 7. `strategy.py` — ORB + VWAP + RSI (exact rules, no discretion)

### 7.1 Per-instrument state machine
`AWAITING_OPEN → BUILDING_RANGE (09:15–09:30) → ARMED (orb_high/orb_low locked) → IN_POSITION → DONE_LONG / DONE_SHORT / DONE_DAY`.

Apply a sanity filter when the range locks: skip instruments whose ORB range is below a minimum (noise) or above a maximum (gap chaos) percentage of price — both configurable.

### 7.2 Entry conditions — evaluated only on **finalized 1-minute candle closes**, 09:30:00–14:45:00
- **LONG:** `close > orb_high` AND `close > session_vwap` AND `RSI14(5m) < 70` AND no open position in the instrument AND no prior long trade today in it.
- **SHORT:** `close < orb_low` AND `close < session_vwap` AND `RSI14(5m) > 30` AND symmetric constraints.
- One trade per side per instrument per day by default; `ALLOW_REENTRY` config flag permits exactly one re-entry after a stop-out. Never act on a forming candle — no lookahead, ever (tests must prove this).

### 7.3 RSI warmup (do not skip this)
RSI(14) on 5-minute candles is meaningless until ~15+ bars exist — i.e., not until midday if computed from live data alone. At startup, fetch the previous session's 5-minute candles via the broker's historical-candles endpoint **if the operator's API subscription includes it** (Kite's historical API is a paid add-on); seed the RSI state so the filter is valid from 09:30. If historical data is unavailable, degrade gracefully: suppress the RSI filter (log this clearly) until enough live bars accumulate. Make Wilder smoothing explicit and tested.

### 7.4 Stops, targets, trailing — and the options translation
- **Equities:** initial SL = opposite ORB boundary, capped at `MAX_SL_PCT` of entry price (config; if the cap binds, the cap is the SL). Target = entry ± 2R. **Trailing:** once price reaches entry ± 1R, move SL to breakeven; thereafter ratchet SL to `price − 1R` (long) on each finalized 1-minute close. The trail only ever tightens — assert this invariant.
- **Index options:** signals, levels, and trailing all live on the **futures** chart. Execution: buy the nearest-expiry ATM CE (long signal) / ATM PE (short signal), strike = nearest listed strike to futures LTP from the instrument dump. Exits trigger when the *underlying futures* crosses the SL/target/trail levels → exit the option with a marketable limit. For position sizing (§8), estimate premium-loss-at-stop as `underlying_SL_distance × DELTA_EST` (config, default 0.5 for ATM) — an explicit, documented approximation. Additionally place a **catastrophe stop on the premium itself** (SL stop-limit at entry_premium × (1 − CAT_STOP_PCT), default 40%) resting at the broker, so the position is protected even if the bot dies.

---

## 8. `risk_manager.py`

- **Capital snapshot:** at startup, capital = `CAPITAL_OVERRIDE` or broker available cash; fixed for the day.
- **Equity sizing:** `risk_amount = capital × 0.01`; `per_share_risk = |entry − SL|` rounded to the instrument's tick size; reject the signal if `per_share_risk` < 1 tick or < `MIN_SL_PCT × entry`; `qty = floor(risk_amount / per_share_risk)`; then **cap by margin** — estimated MIS margin ≈ qty × entry × margin_rate (config, default 0.20 ≈ 5× intraday leverage; use the broker's order-margin endpoint when available) must fit within available margin with headroom; also cap by `MAX_POSITION_VALUE`. If qty rounds to 0, reject and log why.
- **Options sizing:** `lots = floor(risk_amount / (est_loss_per_unit × lot_size))` using §7.4's estimate, `lot_size` from the instrument dump; reject if < 1 lot; cap by premium outlay vs. available cash.
- **Daily kill-switch:** track realized PnL from fills (include a configurable per-trade cost estimate for brokerage/slippage). The moment realized PnL ≤ −3% × capital: (1) cancel all open orders, (2) square off everything, (3) stop the ticker, (4) write `state/lockout_YYYYMMDD.json`, (5) exit. On any startup, if today's lockout file exists, refuse to trade and say why. The switch must be impossible to trigger twice and must reset only by calendar date.
- `approve(signal) -> SizedOrderPlan | Rejection` is the single entry point; it also enforces `MAX_TRADES_PER_DAY`, `MAX_CONCURRENT_POSITIONS`, and the 14:45 entry cutoff as a final defense in depth.

---

## 9. `order_manager.py` — Synthetic Bracket Lifecycle

State machine per trade:
`SIGNAL → ENTRY_PLACED → ENTRY_FILLED (avg price from order update) → SL_PLACED (resting at broker) → MANAGING (software target + trailing via modify_order on the SL) → EXITED(reason ∈ {SL_HIT, TARGET_HIT, TIME_SQUAREOFF, KILL_SWITCH, CATASTROPHE}) → RECONCILED → JOURNALED`.

Critical design decisions to implement exactly:
- **The hard SL always rests at the broker** the moment the entry fills (protection if the process dies). The **target is managed in software**: when the target level is crossed on tick, cancel the SL, then place the exit. Do **not** keep both an SL and a target order open simultaneously against one position — with `variety="regular"` there is no exchange-side OCO, and a fast market can fill both, flipping you into an unintended reverse position. Document this rationale in the module docstring.
- Trailing = `modify_order` on the resting SL (trigger and limit), monotonic tightening only.
- Handle **partial fills** correctly: SL/exit quantities track the filled quantity from order updates; entry remainder is cancelled at a configurable timeout.
- 15:15 square-off routine per §3, escalation included; kill-switch path reuses it.
- Startup reconciliation: adopt or flatten (per config) any broker positions/orders carrying our tag; orphaned positions without a matching state file are flattened with a loud alert.
- Persist trade state to `state/` after every transition so a crash-restart resumes management of live trades.

---

## 10. `main.py` — Orchestration

`argparse`: `--paper` (default), `--live` (requires the env flag too), `--replay <tickfile>`.

Startup sequence: load config → market-calendar check → kill-switch lockout check → broker init/auth → reconciliation (§9) → instrument dump load → resolve watchlist tokens + current-month index futures tokens → RSI warmup (§7.3) → at 09:10 connect ticker and subscribe → event loop.

Event loop: drain tick queue → data handler updates → on candle close: strategy evaluates → signals flow `strategy → risk_manager.approve → order_manager` → clock checks every iteration (entry cutoff, square-off, EOD). On any unhandled exception: log full traceback, attempt safe-state (cancel orders; square off if `PANIC_SQUAREOFF=true` and positions exist), exit non-zero. At 15:20: EOD report to log + journal (trades, win rate, total R, realized PnL, fees estimate), graceful shutdown.

---

## 11. `journal.py` — Logging & Trade Journal

- Root logger: `RotatingFileHandler` (10 MB × 5 backups) in `logs/` + concise console handler; per-module child loggers; ISO-8601 IST timestamps.
- Trade journal CSV (append-only): date, symbol/contract, side, qty/lots, entry time/price, initial SL, exit time/price, exit reason, PnL ₹, R-multiple, order IDs, tag.

---

## 12. `tests/` — Required Pytest Suite (write alongside the code, not after)

The build is not complete until `pytest -q` is fully green. Minimum suite:

- **`test_indicators.py`** — Wilder RSI validated against a hand-computed reference: include a ~30-value price fixture and expected RSI values to 4 decimal places, with the manual computation shown in comments (do the arithmetic yourself; do not generate expectations by calling the code under test). Same treatment for session VWAP against a manual cumulative calculation.
- **`test_candles.py`** — tick→1m bucketing by exchange timestamp; cumulative-volume diffing (including a reset/None guard case); ORB boundary inclusivity (09:29:59 in, 09:30:00 out); out-of-order tick rejection; zero-tick minute synthesis; 5m aggregation from 1m.
- **`test_position_sizing.py`** — exact-quantity cases for equity sizing; zero/too-small SL distance rejection; margin cap binding before risk cap; option lot flooring (never round up; < 1 lot rejected).
- **`test_kill_switch.py`** — cumulative realized PnL crossing −3% triggers exactly once; lockout file blocks a same-day restart; a new date clears it.
- **`test_strategy.py`** — scripted candle sequences asserting: breakout + VWAP-aligned + RSI-ok → signal; VWAP wrong side → no signal; RSI filter blocks at 70/30; entries gated outside 09:30–14:45; one-trade-per-side enforcement; **no signal from a forming candle** (anti-lookahead test).
- **`test_order_manager.py`** — against a `MockBroker`: full bracket lifecycle; trailing activates only at 1R and never loosens; target path cancels the SL before exiting; partial-fill quantity tracking; square-off escalation ends flat.
- **`test_time_rules.py`** — clock gating functions under `freezegun` at the exact boundary instants; holiday/weekend refusal.
- **`test_architecture.py`** — no module outside `brokers/` imports `kiteconnect` (broker-swap guarantee).
- **Integration:** `scripts/replay.py` feeds a synthetic full-session tick file through the real pipeline with `PaperBroker`; the test asserts the session ends flat, the journal rows are consistent, and the kill-switch fires in a deliberately losing scenario file.

---

## 13. Your Build Workflow (agentic instructions)

1. Write `PLAN.md` first: build order, module dependency graph, open decisions you intend to make.
2. Scaffold the tree, `venv`, pinned `requirements.txt`; verify all imports with a smoke script (this is where you settle the pandas-ta/NumPy pin).
3. Implement bottom-up: `config` → `brokers/base` + `paper` → `data_handler` → indicators → `risk_manager` → `order_manager` → `strategy` → `brokers/zerodha` → `main` → scripts.
4. Run the relevant tests after each module; never move on with red tests.
5. Self-review checklist before finishing: zero naive datetimes; all prices rounded via instrument tick size; every external call wrapped in error handling; no blind order-placement retries; no secrets committed; no TODOs left; module docstrings explain the non-obvious decisions (OCO-in-software, futures-as-signal-instrument, delta approximation).
6. Run the full suite plus the replay smoke session.
7. Write `README.md` with: architecture overview; **Morning Runbook** (1. generate token, 2. fetch instruments, 3. start in paper, 4. monitor); **Go-Live Checklist** (≥ N clean paper sessions, minimal capital first, `LIVE_TRADING=true` + `--live`); **Assumptions & Approximations** (delta-based option sizing, slippage model, synthesized zero-volume candles, etc.); **Compliance Notes** (below); known limitations.
8. `git init` and commit per module with meaningful messages.

**Compliance notes to include verbatim in the README for the operator:** SEBI's retail algo-trading framework (phased in during 2025) imposes broker-level requirements on API trading — including static-IP whitelisting and registration of algos exceeding exchange-set order-rate thresholds. Verify Zerodha's current Kite Connect terms and whether this bot's order rate requires registration **before** going live. Kite Connect is a paid subscription with daily-expiring tokens; the historical-candle API may be a separate add-on. Leftover MIS positions are force-closed by the broker with a penalty fee — the bot's 15:15 square-off is deliberately earlier. Nothing in this system is investment advice; the operator bears full responsibility for live trading.

---

## 14. Definition of Done

- [ ] `pytest -q` fully green, including the architecture-isolation test.
- [ ] Replay smoke session completes: signals fire, brackets manage, 15:15 square-off ends flat, journal written, EOD report printed.
- [ ] Kill-switch replay scenario locks out and a same-day restart refuses to trade.
- [ ] `--paper` runs end-to-end with no credentials beyond placeholders; `--live` refuses without both flags.
- [ ] `README.md` complete per §13.7; `.env.example` documents every variable; no secret or runtime artifact is tracked by git.
- [ ] You have produced a final summary: file map, test count, decisions made, and the exact commands for the operator's first paper session.

Begin now. Write `PLAN.md`, then build.
