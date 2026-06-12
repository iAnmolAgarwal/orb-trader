# ORB-Trader

A modular, crash-safe intraday trading system for NSE equities and index
options (NFO): 15-minute Opening Range Breakout confirmed by session VWAP and
Wilder RSI(14, 5m), synthetic bracket order management, hard daily risk
limits, and a tick-replay harness. **Paper mode is the default**; live order
placement requires both `LIVE_TRADING=true` in `.env` *and* the `--live` CLI
flag.

> Nothing in this repository is investment advice. The operator bears full
> responsibility for live trading. Read the Compliance Notes below before
> connecting real money.

---

## Architecture

```
                 ┌────────────────────────────────────────────────┐
   KiteTicker ─► │ brokers/zerodha.py  (ONLY importer of kiteconnect)
   (threaded)    │   normalize → Tick → queue                      │
                 └──────────────┬─────────────────────────────────┘
                                ▼ engine thread (main.py event loop)
   PaperBroker.process_tick (paper: fills first)
        │
        ▼
   data_handler.py   1m candles (exchange-ts buckets, cum-volume diff)
        │            └─ 5m candles, session VWAP, opening range
        ▼  on_candle_close
   strategy.py       per-instrument ORB state machine + RSI/VWAP filters
        │  Signal
        ▼
   risk_manager.py   approve(): sizing, caps, cutoff, kill-switch  ◄─ HARD GATE
        │  SizedOrderPlan
        ▼
   order_manager.py  synthetic bracket: entry → resting SL → software target
        │            trailing, partial fills, square-off escalation,
        ▼            state persistence + startup reconciliation
   broker.get_broker()  →  PaperBroker (default) | ZerodhaBroker (--live)
```

Design guarantees (each enforced structurally and/or by tests):

- **Broker swap**: nothing outside `brokers/` imports `kiteconnect`
  (`tests/test_architecture.py`). Strategy/risk/order code sees only
  `brokers.base.BaseBroker`. Adding Upstox/Angel One = one new adapter file
  + one config value.
- **Risk gate**: `OrderManager` requires a `RiskManager` instance at
  construction; every order derives from `risk.approve()`.
- **No exchange OCO**: the hard SL always rests at the broker; the target is
  software-managed (cancel SL **first**, then exit) so a fast market can
  never fill both sides (`order_manager.py` docstring).
- **Index options**: signals/levels/trailing live on current-month **futures**
  (index spot has no volume → no VWAP); execution is the nearest-expiry ATM
  option, protected by a resting premium catastrophe stop (40% default).
- **Crash safety**: every trade transition persists atomically to `state/`
  (temp file + fsync + rename — a death mid-write can't destroy the file);
  startup reconciles broker orders/positions by tag, re-places missing SLs,
  and flattens tagged orphans loudly. A corrupt state file degrades to the
  broker order-book reconciliation pass, never a crash. The strategy's per-side daily limits persist
  too (date-scoped ledger, atomic writes), and reconciliation marks adopted
  sides taken — a mid-day restart can never grant an extra same-side entry.
- **All datetimes are aware IST**; naive datetimes raise immediately.
- **Kill switch**: realized PnL ≤ −3% of the day's capital → cancel all,
  square off, lockout file, exit. Same-day restarts refuse to trade.

## Repository map

| Path | Purpose |
|---|---|
| `config.py` | env loading, frozen `Settings`, IST market timings + gates, `MarketCalendar` |
| `broker.py` | `get_broker(settings)` factory/facade |
| `brokers/base.py` | `Tick/Order/Position/Fill/InstrumentMeta` + `BaseBroker` ABC (adapter contracts) |
| `brokers/paper.py` | `PaperBroker` — simulated fills vs live/replayed ticks |
| `brokers/zerodha.py` | Kite REST + ticker adapter, throttle, token helpers |
| `data_handler.py` | tick→1m/5m candles, session VWAP, opening range, `InstrumentStore` |
| `strategy.py` | `WilderRSI`, `Signal`, ORB state machine |
| `risk_manager.py` | sizing, caps, kill switch, lockout |
| `order_manager.py` | synthetic bracket lifecycle, trailing, square-off escalation, reconciliation |
| `journal.py` | rotating logs + append-only trade journal CSV (`logs/trade_journal.csv`) |
| `pidlock.py` | single-instance PID lockfile (`state/orb_trader.pid`) |
| `main.py` | startup sequence, event loop, EOD |
| `scripts/generate_token.py` | morning token helper (human in the loop) |
| `scripts/fetch_instruments.py` | instrument master download/cache |
| `scripts/replay.py` | scenario generators + replay runner |
| `data/nse_holidays.csv` | **editable** holiday calendar — keep it current! |

## Setup

```bash
python3.13 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # fill in KITE_API_KEY / KITE_API_SECRET
pytest -q                     # 169 tests must be green
```

## Morning Runbook (every trading day)

1. **Generate the day's token** (Kite tokens expire daily):
   `python scripts/generate_token.py` — log in **in your browser**, paste the
   `request_token` back. No 2FA automation exists, by design.
2. **Refresh the instrument master**:
   `python scripts/fetch_instruments.py`
3. **Start in paper mode** (before 09:10 IST):
   `python main.py --paper`
4. **Monitor**: console + `logs/orb_trader.log`; the trade journal appends to
   `logs/trade_journal.csv`. The bot stops entries at 14:45, squares off at
   15:15 (escalating until flat, alerts from 15:18), writes the EOD report,
   and exits by 15:20.

> **Calendar upkeep**: NSE declares ad-hoc trading holidays mid-year (the
> 2026-01-15 municipal-election entry was one) — re-check the official NSE
> holiday page monthly and update `data/nse_holidays.csv`. The Sunday Muhurat
> session (2026-11-08) is intentionally never traded by this bot; the weekend
> gate excludes it structurally.

Offline dry-run without any credentials:

```bash
python scripts/replay.py generate normal /tmp/normal.jsonl
python scripts/replay.py run /tmp/normal.jsonl
```

## Troubleshooting

- **Exit codes**: `0` clean EOD · `1` crash/safe-state · `2` kill-switch ·
  `3` refused to start (lockout/holiday/config) · `4` another session already
  holds the instance lock.
- **Exit code 4** (`another ORB-Trader session (pid N) holds
  state/orb_trader.pid`): exactly one live/paper session may run against
  `state/` at a time. Check the owning process (`ps -p N`) and stop it, or —
  only if pid N is not an ORB-Trader session — delete `state/orb_trader.pid`
  by hand. A lockfile left behind by a **crash** needs no action: the next
  start detects the dead owner and reclaims it, logging a `stale lockfile …
  reclaiming` warning. Replay runs (`--replay` / `scripts/replay.py`) are
  state-isolated by design and run fine alongside a live session.
- **Mid-day restart**: reconciliation re-adopts live trades from `state/`, and
  the strategy's per-side daily limits reload from
  `state/strategy_ledger_YYYYMMDD.json` — an instrument that already traded a
  side today stays blocked on that side. The ledger applies only to its own
  trading date; the next day starts clean automatically.

## Go-Live Checklist

- [ ] ≥ 10 clean paper sessions: flat every EOD, no CRITICAL log lines, no
      reconcile mismatches, journal PnL matches expectations.
- [ ] Holiday calendar (`data/nse_holidays.csv`) verified against the
      official NSE list.
- [ ] Compliance notes below reviewed; broker requirements confirmed.
- [ ] `CAPITAL_OVERRIDE` set to a deliberately **minimal** amount first.
- [ ] `MAX_TRADES_PER_DAY` / `MAX_CONCURRENT_POSITIONS` at conservative values.
- [ ] Set `LIVE_TRADING=true` in `.env` **and** run `python main.py --live`
      (both are required; either alone refuses).
- [ ] First live sessions supervised end-to-end by a human.

## Assumptions & Approximations

Conservative decisions taken where the spec allowed judgment — all encoded in
code comments at the point of use:

1. **pandas-ta dropped, indicators native.** The published `pandas-ta` needs
   `numpy<2`, which has no wheels for Python 3.13 (a hard conflict in this
   environment), and its EWM-form RSI doesn't reproduce a classic SMA-seeded
   Wilder RSI in the seed region. `WilderRSI` (strategy.py) and `SessionVWAP`
   (data_handler.py) are small pure functions validated against hand-computed
   fixtures (`tests/test_indicators.py`; the seed value reproduces the
   published 70.53 of the classic StockCharts series).
2. **Option sizing via delta approximation**: premium-loss-at-stop ≈
   `underlying_SL_distance × DELTA_EST` (default 0.5 for ATM). It ignores
   gamma/theta/vega — acceptable for sizing, not for valuation. The premium
   catastrophe stop (default 40%) bounds the real worst case.
3. **Paper fill model**: next-tick fills with adverse slippage of
   `PAPER_SLIPPAGE_TICKS`; stop-limits can gap unfilled (handled by
   square-off escalation); fills are all-or-none. Partial-fill handling is
   unit-tested against a scriptable mock instead.
4. **Zero-tick minutes synthesize candles** (OHLC = previous close, volume 0)
   so RSI stays continuous and clock-based logic fires for illiquid symbols.
5. **Replay scenarios are equities-only.** A synthetic option-premium stream
   would test the simulator, not the bot; the options path (ATM resolution,
   premium sizing, catastrophe stop, underlying-driven exits) is fully
   unit-tested with mocks.
6. **Capital snapshot** = `CAPITAL_OVERRIDE` or broker equity cash at
   startup, fixed for the day. Margin estimated as `qty × price ×
   MARGIN_RATE` (default 0.20 ≈ 5× MIS leverage) with `MARGIN_HEADROOM`
   (0.9); the broker's order-margin endpoint is not called per-order.
7. **Costs**: a flat `COST_PER_TRADE_EST` (default ₹60/round-trip) is debited
   per closed trade into the kill-switch ledger — deliberately pessimistic.
8. **Entry evaluation instant** is the candle's close time; a candle closing
   exactly at 14:45:00 is already past the entry cutoff. Entries therefore
   run on candle closes in [09:31:00, 14:44:59].
9. **Trade journal lives at `logs/trade_journal.csv`** (gitignored with the
   rest of `logs/`); R-multiples use the per-unit planned risk (delta-scaled
   for options).
10. **VWAP and RSI after a midday restart** rebuild from live data only
    (VWAP from restart, RSI re-seeded from history if the paid historical
    API is available, else suppressed) — a documented degradation. The
    per-side daily trade limits, by contrast, persist in `state/` and
    survive restarts intact.
11. **`exit_time`/`entry_time` in paper mode** use the simulator's order
    placement tick timestamp (fills land on the following tick).
12. **Holiday calendar ships with the verified official NSE 2026 list**
    (operator-checked against the published calendar). NSE adds ad-hoc
    holidays mid-year — re-check monthly (see the runbook note); the bot
    warns when the file holds no future dates.

## Compliance Notes

SEBI's retail algo-trading framework (phased in during 2025) imposes
broker-level requirements on API trading — including static-IP whitelisting
and registration of algos exceeding exchange-set order-rate thresholds.
Verify Zerodha's current Kite Connect terms and whether this bot's order rate
requires registration **before** going live. Kite Connect is a paid
subscription with daily-expiring tokens; the historical-candle API may be a
separate add-on. Leftover MIS positions are force-closed by the broker with a
penalty fee — the bot's 15:15 square-off is deliberately earlier. Nothing in
this system is investment advice; the operator bears full responsibility for
live trading.

## Known limitations

- Single broker adapter (Zerodha) implemented; the `BaseBroker` contracts are
  the extension point for others.
- One strategy, fixed timeframes; no portfolio-level netting beyond the
  concurrency/margin caps.
- Paper mode needs the live Kite tick feed (read-only) for realistic
  sessions; without credentials use `--replay`.
- The synthetic replay clock advances on tick timestamps; wall-clock-only
  gaps (e.g. feed dead while flat) are exercised in live mode only.
- `KiteTicker` per-connection subscription cap (~3,000 tokens) is respected
  by keeping the watchlist modest, not enforced programmatically.

## Test suite

`pytest -q` → **169 tests**: indicators (hand-computed Wilder RSI/VWAP),
candle construction, position sizing, kill switch, strategy rules
(anti-lookahead proven against the real pipeline), order lifecycle (OCO
ordering, trailing monotonicity, partial fills, square-off escalation,
reconciliation), the single-instance PID lockfile, per-side ledger
persistence across restarts, atomic trade-state writes with corrupt-file
fallback, time-rule boundaries under freezegun, architecture isolation,
and two full-session replay integration scenarios.
