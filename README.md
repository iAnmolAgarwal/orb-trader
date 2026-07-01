# ORB-Trader

A modular, crash-safe intraday **Opening Range Breakout (ORB)** trading system for
Indian NSE equities and index options, built against the Zerodha **Kite Connect**
broker API.

![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![Tests](https://img.shields.io/badge/tests-194%20passing-brightgreen)
![License](https://img.shields.io/badge/license-MIT-blue)
![Status](https://img.shields.io/badge/status-prototype-orange)

> **⚠️ Paper-trading prototype — never traded with real capital.** All sessions
> run against a simulated fill engine (`PaperBroker`) over Zerodha's read-only
> live tick feed or recorded/synthetic ticks. There are **no profit claims** and
> no live-money track record. The live-order path is fully implemented and
> guarded behind two independent switches, but has not been run against a funded
> account. Nothing here is investment advice.

---

## Problem

Intraday breakout strategies are simple to describe but unforgiving to automate:
a dropped broker callback, a partially-filled stop-loss, or a websocket that goes
silently dead can turn a small planned loss into an unmanaged position. ORB-Trader
is an exercise in building the **correctness and reliability machinery** such a bot
actually needs — atomic state, crash reconciliation, software-managed brackets, and
hard risk limits — with the trading logic itself kept deliberately transparent.

## Key features

- **ORB strategy** — locks the 15-minute opening range `[09:15, 09:30)`, then enters
  on candle *closes* that break it, confirmed by **session VWAP** and a native
  **Wilder RSI(14)** on 5-minute bars. Entry evaluation is strictly anti-lookahead.
- **Synthetic bracket orders with software OCO** — the hard stop-loss rests at the
  broker; the target is software-managed and **cancels the SL first**, so a fast
  market can never fill both sides.
- **Crash safety** — every trade transition is persisted atomically (`temp → fsync →
  rename`); on restart the engine replays the broker order book through idempotent
  handlers, re-places missing stops, and flattens tagged orphans. A 5-second polling
  sweep backstops dropped broker postbacks.
- **Hard risk gate** — position sizing (equity + delta-based options), per-day trade
  and concurrency caps, a 14:45 entry cutoff, and a **−3% daily kill-switch** with a
  date-scoped lockout that refuses same-day restarts.
- **Index-options translation** — signals/levels are computed on the current-month
  index *future* (spot has no volume → no VWAP); execution routes to the nearest-expiry
  ATM option, protected by a resting premium catastrophe stop.
- **Broker isolation** — nothing outside `brokers/` imports `kiteconnect`, enforced by
  a test. Adding another broker (Upstox / Angel One) is one new adapter file.
- **Backtest / replay harness** — deterministic tick-replay runner plus a live-tick
  recorder for offline, credential-free A/B testing of the strategy.

## Tech stack

| | |
|---|---|
| **Language** | Python 3.13 |
| **Broker API** | Zerodha Kite Connect — REST + `KiteTicker` WebSocket (`kiteconnect` 5.2) |
| **Data** | `pandas`; **RSI & session VWAP implemented natively** (validated against hand-computed fixtures) |
| **Concurrency** | Single-threaded engine event loop over a `queue.Queue`; websocket runs on Twisted's reactor thread, all cross-thread work marshalled via `reactor.callFromThread` |
| **Persistence** | Atomic JSON state files + append-only CSV trade journal + rotating logs |
| **Testing** | `pytest`, `pytest-mock`, `freezegun` — 194 tests |
| **Tooling** | pip + `venv`, pinned `requirements.txt` |

> `pandas-ta` is deliberately **not** used: its published build needs `numpy<2` (no
> wheels for Python 3.13) and its EWM-form RSI doesn't reproduce a classic SMA-seeded
> Wilder RSI in the seed region. Indicators are small pure functions instead.

## Architecture

A strictly layered pipeline behind a single broker-adapter boundary:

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

- **Broker swap** — nothing outside `brokers/` imports `kiteconnect`
  (`tests/test_architecture.py`); strategy/risk/order code sees only
  `brokers.base.BaseBroker`.
- **Risk gate** — `OrderManager` requires a `RiskManager` at construction; every order
  derives from `risk.approve()`.
- **No exchange OCO** — the hard SL always rests at the broker; the target is
  software-managed (cancel SL **first**, then exit).
- **Crash safety** — atomic state writes; startup reconciles broker orders/positions by
  tag and re-places missing SLs; a corrupt state file degrades to order-book
  reconciliation rather than crashing. Per-side daily limits persist too, so a mid-day
  restart can't grant an extra same-side entry.
- **Time correctness** — all datetimes are timezone-aware IST; naive datetimes raise
  immediately.

### Repository map

| Path | Purpose |
|---|---|
| `config.py` | env loading, frozen `Settings`, IST market timings + gates, `MarketCalendar` |
| `broker.py` | `get_broker(settings)` factory / facade |
| `brokers/base.py` | `Tick/Order/Position/Fill/InstrumentMeta` + `BaseBroker` ABC (adapter contracts) |
| `brokers/paper.py` | `PaperBroker` — simulated fills vs live/replayed ticks |
| `brokers/zerodha.py` | Kite REST + ticker adapter, throttle, watchdog, token helpers |
| `data_handler.py` | tick→1m/5m candles, session VWAP, opening range, `InstrumentStore` |
| `strategy.py` | `WilderRSI`, `Signal`, ORB state machine, options translation |
| `risk_manager.py` | sizing, caps, kill switch, lockout |
| `order_manager.py` | synthetic bracket lifecycle, trailing, square-off escalation, reconciliation |
| `journal.py` | rotating logs + append-only trade journal CSV |
| `pidlock.py` | single-instance PID lockfile |
| `main.py` | startup sequence, event loop, EOD |
| `scripts/` | daily token helper, instrument download, tick recorder, replay runner, feed smoke test |
| `data/nse_holidays.csv` | editable NSE holiday calendar |

## Getting started

**Prerequisites:** Python 3.13. A Zerodha Kite Connect subscription is only needed for
live/paper sessions against the real feed — the offline replay path needs no credentials.

```bash
python3.13 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then fill in KITE_API_KEY / KITE_API_SECRET
pytest -q                     # 194 tests should pass
```

`.env.example` documents every configurable knob (risk limits, watchlist, indicator
params, order-execution style). Only `KITE_API_KEY` / `KITE_API_SECRET` are required,
and only for sessions that touch the broker.

## Usage

**Offline dry-run — no credentials required** (the fastest way to see it work):

```bash
python scripts/replay.py generate normal /tmp/normal.jsonl   # synthesize a session
python scripts/replay.py run /tmp/normal.jsonl               # replay through the real pipeline
```

**Live-feed paper session** (simulated fills over the real read-only tick feed):

```bash
python scripts/generate_token.py     # daily Kite token (browser login, by design)
python scripts/fetch_instruments.py  # refresh the instrument master
python main.py --paper               # start before 09:10 IST
```

The bot stops new entries at 14:45, squares off at 15:15 (escalating until flat), writes
the EOD report, and exits by 15:20. Monitor the console, `logs/orb_trader.log`, and the
trade journal at `logs/trade_journal.csv`.

**Live-money placement** requires **both** `LIVE_TRADING=true` in `.env` **and** the
`--live` flag (`python main.py --live`) — either alone refuses. *(Not exercised against a
funded account in this project; see the notice at the top.)*

**Exit codes:** `0` clean EOD · `1` crash/safe-state · `2` kill-switch tripped ·
`3` refused to start (lockout / holiday / config) · `4` another session holds the instance lock.

## Testing

```bash
pytest -q     # → 194 passed
```

Coverage spans: indicators (hand-computed Wilder RSI / VWAP fixtures — the RSI seed
reproduces the published StockCharts 70.53), candle construction, position sizing, the
kill-switch lifecycle, strategy rules (anti-lookahead proven against the *real* data
pipeline, not mocks), full order lifecycle (OCO ordering, trailing monotonicity, partial
fills, square-off escalation, reconciliation), the single-instance PID lock, per-side
ledger persistence across restarts, atomic state writes with corrupt-file fallback,
time-rule boundaries under `freezegun`, architecture isolation, and full-session replay
integration scenarios.

Every fix in the two audit documents was written **reproduce-first** — a regression test
that fails on the bug, then the fix — one commit per finding.

### Engineering audits

Two self-authored adversarial reviews live in the repo and document the hardest
correctness work:

- **[`REVIEW.md`](REVIEW.md)** — an adversarial "money-path" review of the order/broker
  layer (verified against the vendored `kiteconnect` source, not just its docs) that
  found and fixed **6 Critical + 5 Major** defects, e.g. a partially-filled stop
  reversing a position, a rejected stop-loss leaving a naked position, and a missing
  `average_price` fabricating PnL that tripped the kill-switch.
- **[`PREFLIGHT.md`](PREFLIGHT.md)** — a pre-go-live audit with a GO/NO-GO gate, a config
  precedence analysis (which caught silent `.env`-vs-config drift), and post-trade
  forensics of a paper session.

## Notes & limitations

- **Paper-trading only — no real capital, ever.** Fills come from a simulator over the
  live/replayed feed. There is no live P&L track record and no performance claim.
- **One broker adapter** (Zerodha) and **one strategy** are implemented; `BaseBroker` is
  the stated extension point for others.
- **Option sizing uses a delta approximation** (`SL_distance × DELTA_EST`, default 0.5);
  it ignores gamma/theta/vega — fine for sizing, not valuation. The premium catastrophe
  stop bounds the worst case.
- **Margin is estimated** as `qty × price × MARGIN_RATE`, not fetched per-order from the
  broker's margin endpoint (documented assumption).
- **Replay scenarios are equities-only**; the options execution path (ATM resolution,
  premium sizing, catastrophe stop) is unit-tested with mocks but not run through the
  replay harness.
- **Compliance:** SEBI's retail algo-trading framework imposes broker-level requirements
  (static-IP whitelisting, algo registration above order-rate thresholds). Anyone
  intending to run this live must verify Zerodha's current terms first. See `README`
  history and code comments for the full assumptions list.

## About

A solo learning project by **Anmol Agarwal**, built AI-assisted: the architecture,
adversarial reviews, go/no-go decisions, and live paper-session operation were directed
and reviewed by me. It exists to explore production-grade reliability engineering on a
real-money code path — not as a product or a trading recommendation.

## License

[MIT](LICENSE) © 2026 Anmol Agarwal
