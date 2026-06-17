# Pre-Flight Audit — ORB-Trader

**Date:** 2026-06-16 · **Target:** first live **paper** session (`MODE=paper`, `LIVE_TRADING=false`).
**Reviewer posture:** skeptical; assume latent bugs. Read broadly, changed little.
**Branch:** `preflight/audit-fixes` (4 fix commits, test-first). Full suite green (187 passed).

This audit was triggered by two real drift bugs that the 178-test suite did **not** catch
(a stale `.env` `WATCHLIST` silently overriding `config.py` for 3 sessions; a renamed
symbol `TATAMOTORS`→`TMPV` dropped with only a WARNING). The class of problem —
**silent config / precedence / universe drift** — drove Part A, where the highest-impact
finding lives.

---

## 0. GO / NO-GO

**GO for an equities-only paper session — AFTER the one-line pre-flight change below.**
The core money-paths and strategy rules are CLEAN and well-tested; the fixes on this
branch close a real entry hole, a shutdown crash, and the universe-shrink blind spot.

**The single blocking item is a config-intent decision (F1), not a code bug:**
`ENABLE_INDEX_OPTIONS=true` in `.env` contradicts the stated intent ("False for early
sessions"), and the index-options execution path has **no** replay/integration coverage.
I did **not** silently flip your live `.env` (genuine intent ambiguity). Decide:

- **Equities-only (recommended for the first run):** set `ENABLE_INDEX_OPTIONS=false` in
  `.env`. Expected universe = **15 signal instruments** (15 equities).
- **Leave options on:** qualified-GO for *paper only* (no real money), but you will be
  exercising untested code. Expected universe = **17** (15 equities + NIFTY & BANKNIFTY
  current-month futures).

**Pre-flight checklist for tomorrow morning:**
1. `ENABLE_INDEX_OPTIONS=false` in `.env` (unless you deliberately want the options path).
2. Run under `caffeinate -dimsu` and disable system sleep (F4 — macOS sleep blinds the
   tick watchdog; this is the most important *operational* mitigation).
3. Optional belt-and-braces: set `WATCHLIST_MIN_RESOLVED=13` in `.env` so a silent
   universe shrink refuses to start.
4. Tail the logs through the open (§5). Treat any line in the "red flags" list as
   investigate-now.

**Exact resolved-universe count to expect at startup:** **15** equities (options off) or
**17** (options on). Watch for the line `universe resolved: N signal instruments — 15
equities …` and confirm N matches your choice.

---

## PART A — Config & Universe Resolution (highest priority)

### A.1 Precedence model (how a value is actually chosen at runtime)

Production always builds settings via `Settings.from_env()` (`main.py:367`). For **every**
`Settings` field the precedence is:

```
.env value (if the env var is set, via load_dotenv override=False)
   ▶ from_env() hardcoded default        (config.py:217–266)
        ▶ dataclass default              (config.py:148–202)  ← DEAD in production*
```

\* **Critical mental-model correction:** the dataclass default (the most *visible*,
readable value) is **never used in production** for any field `from_env()` supplies — and
it supplies all of them. So a `config.py` dataclass default and the `from_env()` default
can silently disagree, and the dataclass one loses. This is exactly the watchlist-bug
mechanism generalized. Today there is exactly **one** such disagreement (F1 below).

**CLI flags** (`main.py:351–362`) affect only `mode`: `--paper` (default) / `--live` /
`--replay TICKFILE`. `--live` is additionally gated by `LIVE_TRADING=true` (both required,
`main.py:371–377`). No other setting is reachable from the CLI.

**`CAPITAL_OVERRIDE`** (`config.py:227`): if non-blank, day capital = that value;
otherwise capital = broker `available_cash` (`main.py:265–268`). **Currently set to
₹200,000 in `.env`** — so neither the ₹500k `PAPER_CAPITAL` default nor broker margins
apply. This is fine, but be aware sizing is against ₹200k tomorrow.

#### Effective values tomorrow (from the current `.env`) — risk-relevant fields

| Field | dataclass default | from_env default | `.env` value | **Effective** | Silent-override risk |
|---|---|---|---|---|---|
| `watchlist` | 15 names | = dataclass | 15 names (set) | 15 names | **HIGH** — `.env` is source of truth; the two agree *today* only by hand-sync |
| `enable_index_options` | `False` | `True`→**`False`** (fixed) | `true` (set) | **`True`** | **HIGH** — see **F1** |
| `capital_override` | `None` | `None` | `200000` | ₹200,000 | MED — overrides broker margins silently |
| `risk_per_trade` | 0.01 | 0.01 | 0.01 | 1% | LOW (agree) |
| `daily_loss_limit` | 0.03 | 0.03 | 0.03 | 3% | LOW (agree) |
| `ws_watchdog_secs` | 30 | 30 | 30 | 30s | LOW |
| `ws_watchdog_grace_secs` | 60 | 60 | *(unset)* | 60s | LOW |
| `watchlist_min_resolved` | 0 | 0 | *(unset)* | 0 (off) | n/a (new guard) |
| market timings (`CONNECT_TIME`, `MARKET_OPEN`, `ORB_LOCK_TIME`, `ENTRY_CUTOFF`, `SQUARE_OFF_TIME`, `SHUTDOWN_TIME`, `MARKET_CLOSE`) | module constants `config.py:42–49` | — | **not env-overridable** | as coded | **NONE** — good, these cannot drift via `.env` |

### A.2 Duplicate sources of truth (settings defined in ≥2 places that can disagree)

1. **`WATCHLIST`** — defined in `config.py:160` (dataclass), `.env:45`, and `.env.example`.
   `.env` wins at runtime. They agree *today* only because they were hand-synced after the
   bug. **Recommendation:** treat `.env` as canonical; the `config.py` default is a
   fallback for env-less runs only. (`.env.example` was itself stale — listed
   `TATAMOTORS`; **fixed** on this branch.)
2. **`enable_index_options`** — `config.py:166` dataclass `False` vs `from_env` was `True`
   (**F1**). **Fixed**: `from_env` default now `False` to match. `.env` still wins.
3. Programmatic scan (dataclass-default vs from_env-default for all 30 fields) found
   **only** `enable_index_options` disagreeing. Every other field's two defaults match —
   no other hidden traps. (`.env.example` ↔ `config.py` should still be kept in sync by
   hand; there is no automated check — see Minor M-A1.)

### A.3 Resolved-universe report (against the cached dump dated 2026-06-16 09:11)

- All **15/15** watchlist equities resolve as exactly one NSE `EQ` row each:
  RELIANCE, HDFCBANK, ICICIBANK, SBIN, AXISBANK, BHARTIARTL, INFY, TCS, LT, BAJFINANCE,
  MARUTI, **TMPV ✓**, TATASTEEL, HINDALCO, ITC.
- **`TATAMOTORS` is fully gone** (0 rows in the dump) — confirmed; **`TMPV` resolves** (1 row).
- `NIFTY26JUNFUT` and `BANKNIFTY26JUNFUT` (expiry 2026-06-30 ≥ today) resolve as the
  current-month index futures.
- **Next live start resolves: 15 equities + (options-on ? 2 index futures : 0) = 17 or 15
  signal instruments.**

### A.4 Fixes implemented (Part A)

- **Loud universe summary + strict floor** (`main.py resolve_universe`, commit `cd0f7ca`):
  emits `watchlist: all 15 equities resolved` or `WATCHLIST SHRANK: X/Y … skipped: […]`
  (WARNING, names the dropped symbols), and a final `universe resolved: N signal
  instruments` line. New `WATCHLIST_MIN_RESOLVED` (default 0/off): refuses to start
  (exit 3) if too few resolve.
- **Config-default alignment** (`config.py`, commit `cd0f7ca`): `from_env`
  `enable_index_options` default `True`→`False` to match the dataclass.
- **`.env.example` de-stale** (commit `cd0f7ca`): current 15-name list, options off,
  documents that the `.env` `WATCHLIST` line is the runtime source of truth.

---

## PART B — Strategy Correctness

### CLEAN (proven, file:line)
- **Opening range** `[09:15:00, 09:30:00)` by exchange timestamp, 09:15 inclusive /
  09:30 exclusive; locks once and never updates after (`data_handler.py:340–356`; tests
  `test_candles.py:106–117`, `test_time_rules.py:25–32`).
- **Entry only on a closed candle, no look-ahead**: runs solely in `on_candle_close(…1m)`;
  `eval_time = candle.close_time`, gated `09:30–14:45`; LONG `close>ORB_high & close>VWAP &
  RSI<70`, SHORT symmetric (`strategy.py:302–390`). Anti-look-ahead proven end-to-end
  against the real `DataHandler` (`test_strategy.py:338–368`).
- **VWAP** session-cumulative typical-price from 09:15, zero-volume skipped, resets daily,
  computed on **futures** for index names (spot never subscribed)
  (`data_handler.py:55–56,80–83`; `strategy.py:225,357`; `main.py:300–322`).
- **RSI** Wilder, 5-min only, `None` until length+1 closes; suppression-until-warmup is
  conservative (`False` when unwarmed & unsuppressed) (`strategy.py:53–76,383–390`;
  `test_indicators.py:56–72`, `test_strategy.py:157–176`).
- **Trailing** activates at +1R, breakeven-then-trail, monotonic on every path incl.
  modify-failure revert; synthetic candles can't loosen (`order_manager.py:603–633`).
- **09:30 entry-open vs 09:15 range-start** internally consistent with spec §3.
- **Options gating when OFF**: with `enable_index_options=False`, `main.py:310` skips all
  futures tracking/subscribe; no option/futures instrument is created; the option branch
  in `_build_signal` is unreachable. No dead code fires, no half-initialized state.

### Findings
- **F-B1 (Minor) — ORB sanity %-reference is the lock-candle close, not a stable price.**
  `strategy.py:331–332` computes `range_pct` against `candle.close` of whichever 1m candle
  first crosses 09:30; on a gappy open this shifts the keep/skip decision by a few ticks.
  Within spec latitude (§7.1 says only "percentage of price"). *Recommend* using the ORB
  midpoint `(high+low)/2` as the reference so the decision is candle-independent. **Not
  changed** (behavioral, low impact).
- **F-B2 (Minor) — Held freak tick at the 09:29:59 boundary** can omit a legitimate
  late-window extreme from the ORB (`data_handler.py:213–228`). Intended hygiene; *accept*
  and note in README. **Not changed.**

---

## PART C — Risk & Order Lifecycle

### CLEAN (proven, file:line)
- **Sizing**: 1% risk floor, tick-rounded SL distance, min-SL clamp, margin cap,
  `MAX_POSITION_VALUE` cap, qty≤0 rejection with defense-in-depth
  (`risk_manager.py:152–177,190–203`; `brokers/paper.py:143`;
  `test_position_sizing.py`). (`max_sl_pct` is a strategy-side level constraint, not a
  sizing clamp — by design.)
- **3% kill-switch**: trips once (`tripped` guard, set before reentrant callback), writes
  date-scoped lockout, blocks same-day restart, clears on a new date; single-threaded, no
  race (`risk_manager.py:98–104,217–246`; `test_kill_switch.py`).
- **Synthetic bracket**: hard SL rests at broker on first fill; target in software; SL
  cancelled **before** the exit is placed (OCO ordering proven); partial-fill qty tracking
  idempotent; state persisted atomically (N3/N6 `atomic_write_json`), corrupt file →
  reconcile fallback, never crashes (`order_manager.py:354,425–478,645–710,923–965`;
  `test_review_findings.py`, `test_state_persistence.py`).
- **15:15 → 15:25**: escalation re-attempts both EXIT_PENDING and pre-swap trades with
  clamped aggression; 15:25 hammer + exit code 1; reconciliation adopts/flattens tagged
  orders, flattens orphans, cancels strays (`order_manager.py:837–889,937–1069`;
  `main.py:173–177`).
- **M5 watchdog/reconnect** present and correct: close code 1000, single reactor-thread
  `_reconnect_on_reactor`, exponential backoff + nudge→restart escalation, grace window
  (`brokers/zerodha.py`; `test_watchdog_reconnect.py`). Full cross-thread reactor scan:
  every websocket call is correctly marshalled or on the reactor thread — **except** the
  shutdown path (was F-C1, now fixed).

### Findings
- **F-C1 (Minor — M5 sibling) — FIXED.** `stop_ticker` did `close(reason="shutdown")` — a
  bare reason (autobahn crash) called cross-thread on the engine thread
  (`brokers/zerodha.py:624`). **Fixed** (commit `2d26eee`): teardown now runs on the
  reactor thread with close code 1000. Fires only at session teardown (no money at risk),
  but it is the exact defect family M4/M5 were created to eliminate.
- **N4 (pre-existing, accepted)** `_place_hard_sl` failure passes `entry_placed_at` as
  `now` (`order_manager.py:415`) — conservative (first escalation fires sooner). Unchanged.

---

## PART D — Live-Morning Failure Modes

### CLEAN (proven, file:line)
- **Timezone/DST**: no naive `datetime.now()`/`utcnow()` in production; all gates route
  through `ensure_aware` which *raises* on naive input; India has no DST
  (`config.py:52–91`; `test_time_rules.py`). All clock gates (09:10/09:15/09:30/14:45/
  15:15/15:20/15:25) verified against tz-aware `now`.
- **PID lock** race-free `O_CREAT|O_EXCL`, exit 4 on double-start, stale-lock reclaim with
  WARNING, two-pass race guard, release-only-if-owned (`pidlock.py`; `test_pidlock.py`).
- **Per-side ledger** persists atomically per mutation, date-scoped, reloads on restart;
  corrupt/missing degrades to "block-only, never permit duplicate" (`strategy.py`;
  `test_strategy_ledger.py`).
- **REST token rejection** (`TokenException`) is **not** retried and surfaces loudly at
  every call site; the resting hard SL keeps protecting open positions (`brokers/
  zerodha.py:80`; REVIEW hunt #7). Watchdog grace correctly distinguishes the pre-open
  lull from a real outage.

### Findings
- **F1 (MAJOR / blocking decision) — `ENABLE_INDEX_OPTIONS=true` contradicts stated
  intent.** `.env:49` sets it true; `from_env` previously defaulted true too. So the
  index-options execution path (ATM CE/PE, delta sizing, premium catastrophe stop)
  **will fire** on the first paper session — a path `PLAN.md` notes is unit-tested with
  mocks but **not** exercised by the replay integration harness. *Recommendation:* set
  `ENABLE_INDEX_OPTIONS=false` in `.env` for early sessions (the code default is now
  aligned to false, but `.env` overrides it). **Not silently changed** — your call.
- **F-D1 (MAJOR / Major-if-options) — FIXED.** Entry rejection (F&O ban / RMS) logged at
  INFO with no reason → near-invisible. **Fixed** (commit `47ff999`): WARNING +
  `status_message`. (`order_manager.py`.)
- **F-D2 (MAJOR — was a real correctness hole) — FIXED.** Entries could fire on a
  **synthetic** (zero-volume, stale-price) candle during a feed gap — `_evaluate_entry`
  had no `synthetic` guard while trailing did. **Fixed** (commit `c842a4f`):
  `strategy.py` now skips entry on synthetic candles. Regression test added.
- **F-D3 (MAJOR — operational, NOT code-fixed) — macOS sleep blinds the tick watchdog.**
  The drought check uses `time.monotonic()` (`brokers/zerodha.py:543,556`), which on
  Darwin **pauses during system sleep**. If the laptop sleeps mid-session,
  `silent = mono - last_tick` reads ~0 on wake and the watchdog won't notice the missed
  feed, while wall-clock gates jump forward and `DataHandler.flush` synthesizes the gap
  (now harmless for entries after F-D2, but still no trailing/target ticks). *Mitigation
  for tomorrow:* `caffeinate -dimsu` + disable sleep + stable network. A wall-clock
  staleness cross-check would harden it in code, but is a larger change — left as a
  recommendation.
- **F-D4 (MAJOR — operational, NOT code-fixed) — no in-process token reload; mid-session
  token death is loud-but-log-only.** `_access_token` is frozen at construction
  (`brokers/zerodha.py:462`). A token rejection during a ws reconnect makes the watchdog
  re-create a ticker every cycle with the same dead token (N7 — bounded, loud via repeated
  CRITICAL + `feed is DOWN`), but dropping a fresh token file does nothing without a
  **restart**. Money stays protected by the resting SL. *Mitigation:* watch the logs; on
  `feed is DOWN` / repeated `forcing ticker restart`, re-auth and **restart** (reconcile
  recovers state). Consider an out-of-band alert. Left as a recommendation.
- **F&O intraday ban** (Part D item 2): an order reject is now surfaced (F-D1 fix);
  resting SL unaffected; no silent drop.

---

## Findings summary (ranked)

| ID | Sev | Area | File:line | Status |
|---|---|---|---|---|
| **F1** | **Major** (blocking *decision*) | `ENABLE_INDEX_OPTIONS=true` vs stated intent; options path uncovered by integration | `.env:49`, `config.py:166/245` | **DOCUMENTED — your call** (code default aligned) |
| F-D2 | Major | Entry on synthetic feed-gap candle | `strategy.py:352` | **FIXED** `c842a4f` |
| F-D3 | Major (operational) | macOS sleep blinds monotonic watchdog | `brokers/zerodha.py:543,556` | DOCUMENTED — `caffeinate` |
| F-D4 | Major (operational) | No in-process token reload; log-only wedge | `brokers/zerodha.py:462` | DOCUMENTED — watch/restart |
| F-D1 | Major-if-options | Entry reject logged at INFO, no reason | `order_manager.py:370` | **FIXED** `47ff999` |
| (Part A) | Major (class) | Silent universe shrink / config precedence | `main.py:resolve_universe`, `config.py` | **FIXED** `cd0f7ca` |
| F-C1 | Minor | `stop_ticker` bare-reason cross-thread close | `brokers/zerodha.py:624` | **FIXED** `2d26eee` |
| F-B1 | Minor | ORB %-reference is lock-candle close | `strategy.py:331` | DOCUMENTED |
| F-B2 | Minor | Freak tick at ORB boundary | `data_handler.py:213` | DOCUMENTED (accept) |
| M-A1 | Minor | No automated `.env.example`↔`config.py` sync check | — | DOCUMENTED (accept) |

**Critical: 0. Major: 5** (1 blocking decision, 2 fixed, 2 operational-mitigation).

### CLEAN categories (proven, not assumed)
Opening-range boundaries · closed-candle/anti-look-ahead entries · VWAP-on-futures ·
Wilder RSI + warmup suppression · monotonic trailing · options-OFF gating · position
sizing & qty≤0 rejection · 3% kill-switch lifecycle · synthetic bracket (resting SL,
OCO ordering, partial fills, atomic persistence) · 15:15→15:25 escalation & reconciliation ·
M5 watchdog + cross-thread reactor discipline · timezone/DST · PID lock & stale reclaim ·
per-side ledger persistence · REST token-rejection loudness & resting-SL protection.

---

## 5. Log lines to watch in the first 30 minutes

**Expect (healthy):**
- `instrument store loaded: N instruments …`
- `watchlist: all 15 equities resolved`  ← if you see `WATCHLIST SHRANK …`, **investigate**
- `universe resolved: N signal instruments — 15 equities …`  ← confirm **N = 15 (or 17)**
- `Kite session OK for …` · `KiteTicker started …` · `subscribed N tokens in FULL mode`
- (per instrument, ~09:30+) `… : ORB locked H / L (x% of price)` or `ORB range … skipping`
- `SIGNAL LONG/SHORT <sym> @ <px> …` as breakouts trigger
- (if historical API off) `… RSI … SUPPRESSED until ~15 live 5m bars` — expected degradation

**Red flags (investigate / be ready to restart):**
- `WATCHLIST SHRANK …` or `no current-month future for …` — universe smaller than expected
- `NO TICKS for …s — forcing ticker reconnect/restart` (should NOT appear in the first
  ~60s after 09:15; repeated after that = real feed trouble)
- `KiteTicker gave up reconnecting — feed is DOWN` — re-auth + restart
- `entry REJECTED … (…)` — F&O ban / RMS block (now surfaced with reason)
- `untracked WORKING order` · `RECONCILE MISMATCH` · `NOT FLAT` — order/position drift
- `Kite rejected the access token …` — token expired; re-run `generate_token.py` + restart
- `not a trading day …` — startup refused (holiday/calendar)

---

## Appendix — commits on `preflight/audit-fixes`
- `c842a4f` never enter on a synthetic (feed-gap) candle  (F-D2)
- `2d26eee` stop_ticker close used a bare reason cross-thread  (F-C1)
- `cd0f7ca` harden universe resolution + config precedence against silent drift  (Part A, F1 default-align)
- `47ff999` log entry rejections at WARNING with the broker reason  (F-D1)

Not merged to `main` — left on the branch pending your review of the documented items
(esp. F1). `pytest -q`: **187 passed.**

---

## Live-session flags — surfaced during the 2026-06-17 paper run (address after close)

### LIVE-1 (Major, pre-live) — `MARGIN_RATE=0.20` is a static assumption, not the broker's real per-scrip MIS margin
`config.py` (`margin_rate`), `risk_manager.py` (margin cap in `size_order`).

**Observed live (2026-06-17 ~09:37).** With ₹200k capital the bot held 3 longs totalling
**₹899,662 gross notional** (MARUTI 383.6k + INFY 180.0k + ITC 336.1k) on **₹179,932 of
margin = 100% of the `capital × 0.90 headroom = ₹180k` budget**. That is correct and
within all configured limits — it's intraday MIS leverage (`margin_rate=0.20` ⇒ 5×),
and worst-case risk if all three SLs fill at trigger is only **₹5,720 (2.9%)**. The
gross figure is exposure, not risk.

**Why it's a flag for live.** The 5× is a *fixed config number*. Zerodha sets MIS margin
**per scrip under SEBI peak-margin rules**, and for some names it is higher than 20%. The
sizer assumes 5× regardless, so in live trading an order can be **REJECTED for
insufficient margin** (invisible in paper, where fills are simulated). Two related tails:
(a) SL-M fills worse than trigger on a gap, amplified by leverage, so real worst-case
> 2.9%; (b) all positions were same-side (LONG) ⇒ correlated drawdown, so the
"independent 1% risks" understates a market-wide down move.

**Recommendation.**
1. Before any live run, reconcile `MARGIN_RATE` with the broker's *actual* per-scrip MIS
   margin (Kite margin API / margin calculator), or read it dynamically rather than
   hardcoding 0.20. Consider a conservative floor (e.g. 0.25–0.30) if unsure.
2. Decide the leverage deliberately — raise `MARGIN_RATE` toward 1.0 for less/no leverage,
   and/or lower `MAX_CONCURRENT_POSITIONS` / `RISK_PER_TRADE` to cap correlated exposure.
3. Add a pre-live check that the bot's assumed margin per order ≤ broker-reported
   requirement, failing loudly rather than discovering it via a live reject.

*(Further intraday flags will be appended here as they surface.)*

### SIGNAL-1 (Major, signal layer) — post-trade forensics of the 2026-06-17 session (0/5 win rate)
Forensic review of the day's 5 placed trades. **Caveats:** (A) paper fills (`PaperBroker`,
1-tick slippage, synchronous) — *no real slippage/latency is measurable*; (B) n=5, one
session — **not statistically significant**, all thresholds below must be backtested; (C)
bar volume/OHLC were not logged today — volume/wick points are recommendations, not
measurements (SIGNAL-2 instrumentation fixes this going forward).

**Exact signal values at trigger (from logs):**

| Time | Sym | Side | Close | ORB hi/lo | VWAP | RSI | Breakout margin | Exit |
|---|---|---|---|---|---|---|---|---|
| 09:31 | MARUTI | LONG | 13703.00 | 13700.00/13634.00 | 13664.51 | suppressed | +0.022% | SL_HIT (−2100) |
| 09:32 | INFY | LONG | 1160.90 | 1160.50/1148.00 | 1156.69 | suppressed | +0.034% | SQUAREOFF (−651) |
| 09:36 | ITC | LONG | 292.00 | 291.95/290.40 | 291.17 | suppressed | **+0.017% (1 tick)** | SL_HIT (−1899) |
| 12:00 | HDFCBANK | LONG | 790.80 | 787.65/783.15 | 788.56 | 56.4 | +0.40% | SQUAREOFF (−914) |
| 12:33 | ICICIBANK | SHORT | 1335.70 | 1343.50/1337.20 | 1340.33 | 34.8 | −0.11% | SQUAREOFF (−179) |

**Rule compliance: every entry honored the spec exactly — no code violation.** The defect is
that the rules *admit noise*. Structural weaknesses, ranked:

1. **No breakout-margin requirement** — `close > orb_high` is a bare inequality. The 3 morning
   longs cleared by **1–4 ticks (0.017–0.034%)**; ITC triggered on a single tick. These are
   noise, not breakouts. → margin gate `close ≥ orb_high + max(k·ATR₅, 0.0015·price)` **or**
   `(close−orb_high) ≥ 0.25·ORB_range`. (Blocks all 3 morning losers; keeps HDFCBANK.)
2. **RSI filter disabled all morning** — no historical add-on ⇒ `suppressed` until ~10:30, so
   the 3 worst trades ran with no overbought gate. → subscribe the add-on or seed RSI from a
   synthetic pre-open/first-bars warmup so the 70/30 gate is live from 09:30.
3. **No volume confirmation** — → require `vol(breakout_bar) ≥ 1.5–2.0 × mean(09:15–09:29 1m vol)`.
4. **No market-regime gate** — 4 correlated longs into a weak tape. → allow LONG only if
   NIFTY/sector index > its own VWAP (and inverse for shorts).
5. **No candle-quality/wick filter** — → upper-third close `(close−low)/(high−low) ≥ 0.66`,
   small opposing wick `(high−close) ≤ 0.3·(high−low)`, body dominance `≥ 0.5·range`.
6. **Stops whipsawed + SL-M slippage** — tight ORB-boundary stops; MARUTI exited 13625 vs SL
   13634. → consider ATR-based stops (size still risking 1%) + a live slippage cap (abort if
   fill > 0.10% past signal).

**Failure modes:** MARUTI/ITC = marginal morning false breakouts → immediate reversal → SL_HIT;
INFY/HDFCBANK/ICICIBANK = no follow-through → drifted to the 15:15 square-off (0/5 reached
target). Execution and risk layers were clean — the failure was entirely in signal *quality*.

**Validation mandate:** backtest every filter over ≥1–2 months via `replay.py run-real` on
recorded sessions before adoption; measure joint effect on win-rate, expectancy (R), trade
count, and max-DD. Do not tune on this single day.

### SIGNAL-2 (instrumentation) — log breakout-bar OHLCV + margin at signal time
Today's logs carried ORB/VWAP/RSI at signal but **not** the breakout bar's open/high/low/volume,
so signal *quality* (volume conviction, wick rejection, margin) could not be audited post-hoc.
**Resolved:** the `SIGNAL` log line now includes `bar O/H/L/V` and the breakout margin (pure
observability, no behavior change). Backtest-grade candle data already comes from
`record_ticks.py` (captures cumulative volume ⇒ replay reconstructs full OHLCV) — so the
filter-validation dataset is covered by recording a session; this just makes *live* signals
auditable too.
