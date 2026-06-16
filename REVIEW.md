# Adversarial Money-Path Review

**Scope:** deep review of `order_manager.py` and `brokers/zerodha.py` before first live order.
Read for context: `brokers/base.py`, `brokers/paper.py`, `risk_manager.py`, `main.py`,
`config.py`, `data_handler.py`, `strategy.py`, the test suite, and the **vendored
kiteconnect source** (`connect.py`, `ticker.py`, `exceptions.py`) — several findings
were proven against the library's actual behavior, not its documentation.

**Method:** each hunt scenario was walked step-by-step against the code. Every Critical
and Major finding below is fixed, each with a regression test that reproduces the bug
first (`tests/test_review_findings.py`, `tests/test_zerodha_adapter.py`), one commit
per finding. Line references are to the **fixed** code (where the new logic lives);
the scenario text describes the pre-fix flaw.

Severity: **Critical** = can lose money. **Major** = can break a session. **Minor** =
documented, fix optional.

---

## Critical

### C1 — Ambiguous-placement handler caught the wrong exception types (dead safety net)
`brokers/zerodha.py:68` (`_AMBIGUOUS_EXC`), `brokers/zerodha.py:267` (`place_order`)

**Scenario.** `kite.place_order()` times out at the transport layer. kiteconnect's
`_request` re-raises **raw `requests` exceptions** (`connect.py`: `raise e`), and
`requests.exceptions.Timeout` / `requests.exceptions.ConnectionError` do **not**
subclass the builtin `TimeoutError` / `ConnectionError` (verified:
`issubclass(...) == False`). The old handler caught only
`(kite_ex.NetworkException, ConnectionError, TimeoutError)` — so for a *real* transport
timeout the order-book re-check never ran. The exception propagated,
`handle_signal` marked the trade ABORTED and refunded risk… while the order landed at
the exchange. Result: an untracked naked position (no SL, no manager) until restart
reconciliation, or a duplicate exit when `_retry_exit` re-placed one that had landed.

**Fix.** `_AMBIGUOUS_EXC` now covers `requests.RequestException`,
`kite_ex.DataException` (gateway-level bad response — the request reached Kite's
infra), `kite_ex.NetworkException`, plus the builtins; used in `place_order` and in
`_with_backoff` for idempotent calls. Additionally, an ambiguous failure that is *not*
found in the book is remembered by signature (symbol/side/qty/type/tag); the next
placement with the same signature re-checks the book first and **adopts** a late
lander instead of creating a second live order. The OrderManager's poll (C5) sweeps
any remaining stray.

**Residual risk.** An ambiguously-placed order that lands >1s after the re-check while
*no* same-signature retry happens is only caught by the C5 sweep (≤5s) — see watch list.

### C2 — REJECTED / externally-cancelled hard SL left the position naked
`order_manager.py:493–510` (`_on_sl_update` REJECTED/CANCELLED branches)

**Scenario.** Entry fills, the hard SL is *accepted* by the API and then **REJECTED by
RMS** (margin check, trigger outside price band). `_on_sl_update` handled only
COMPLETE; the rejection was silently ignored. The trade stayed `MANAGING`, convinced
it was protected. For equities there is **no software stop** (only the target is
software-monitored — `on_tick` checks the SL level only for options), so a fast adverse
move had no exit path at all until the 15:15 square-off. Unbounded loss. Same hole for
an SL cancelled from the Kite app by a human.

**Fix.** REJECTED while `MANAGING` → CRITICAL log + immediate marketable exit
(`SL_REJECTED`), mirroring the placement-failure path. CANCELLED while `MANAGING`
with the id still ours → re-place protection (same semantics as startup
reconciliation's missing-SL re-arm). Both gated on `order_id == sl_order_id`, which
our own pre-exit swap clears *before* calling `cancel_order`, so the swap's expected
CANCELLED confirmation stays a no-op.

### C3 — Partially-filled SL/exit orders cancelled mid-swap reversed the position
`order_manager.py:411–464` (close-fill ledger), `:111` (`qty_open`), `:466`, `:512`

**Scenario A (OCO swap).** Option position 375. Underlying recovers after the cat-stop
(stop-limit) triggered and filled 100; then the target hits → `_initiate_exit` cancels
the SL (succeeds — it cancels the *remaining* 275) and places an exit for
`trade.qty_filled` = **375**. Both fill ⇒ net **short 100** in a long-only options
account, unmanaged, invisible to the square-off (the trade journals as closed).

**Scenario B (escalation).** Square-off exit partially fills 500/2000; after
`SQUAREOFF_ESCALATION_SECS` the escalation cancels it and `_retry_exit` re-places
**2000** ⇒ oversold 500 after flat.

**Fix.** Every SL/exit update folds its cumulative fills into a per-order ledger
(`_apply_close_fills` — idempotent, so C5's poll can replay states safely).
`qty_open = qty_filled − exit_filled` is the only quantity ever sent on the close
side. `_sync_exit_qty` shrinks (or cancels) a working exit when late fill reports
arrive — targeting the order **total** (its own fills included) — and grows it on late
entry fills. Finalization happens only at `qty_open ≤ 0`, with the quantity-weighted
average across all close fills; `_finalize_exit` is idempotent so the
SL-filled-inside-the-gap race cannot double-book PnL or double-trip the kill switch.
The hunt-list case "cancel succeeds but the SL fills inside the gap" now cancels the
working exit and finalizes as `SL_HIT` (test: `test_sl_fill_during_swap_gap_…`).

### C4 — Restart reconciliation only handled `state == "MANAGING"`
`order_manager.py:923` (`reconcile_startup` replay block)

**Scenario.** Process dies right after `ENTRY_PLACED` is persisted; the entry **fills
while we're down**. On restart the old code's adoption block ran only for `MANAGING`
trades — an `ENTRY_PLACED`/`ENTRY_FILLED`/`SL_PLACED` trade was restored and then
*ignored*: no SL was ever placed, the orphan scan skipped the symbol (it counts as
"adopted"), and the entry-timeout path merely cancelled the remainder. A filled
position with **no protection and no exit logic** for the rest of the day. Similarly,
an `EXIT_PENDING` trade whose exit completed while down was never finalized (wrong
`is_flat()`, no journal row, kill-switch arithmetic missing a round trip).

**Fix.** Before adoption decisions, the fetched order book is **replayed through
`on_order_update`** for every restored live trade — fills/cancels/rejections that
happened while down are processed exactly like live updates (all handlers idempotent).
The adoption block now covers `ENTRY_FILLED`/`SL_PLACED`/`MANAGING`, and a pre-replay
order-id snapshot prevents double-placing protection over an SL the replay just
created. Side benefit: a trade closed by its SL while down finalizes at the **real**
fill price from the book instead of the persisted-level guess.

### C5 — No polling reconciliation backstop (promised, never implemented)
`order_manager.py:787` (`_poll_orders`), wired into `on_clock` (`:764`)

**Scenario.** `brokers/base.py:234` documents "a low-frequency get_orders() poll
remains the reconciliation backstop" — it did not exist. Kite postbacks are
best-effort; drop one COMPLETE and: a trade sits `EXIT_PENDING` forever; the
escalation's `cancel raced — assuming fill` path (`process_square_off`) *continues
without finalizing*, every pass, until the 15:25 hammer; `is_flat()` lies; the session
exits code 1 with phantom open trades. A dropped *entry* fill is even worse — combined
with C6's race it was a naked position.

**Fix.** `on_clock` re-reads the order book every `ORDER_POLL_SECS` (5s, one
general-bucket token) while live trades exist, replaying our orders through
`on_order_update`. Safe because every handler is idempotent: monotonic entry-fill
guard, per-order close-fill ledger (C3), terminal-state checks, id-matched
REJECTED/CANCELLED handling. The same sweep **cancels any WORKING order that carries a
live trade's tag but is unknown to the order index** — the residue of an ambiguous
placement that landed late (closes C1's residual window). Robustness dependency: one
exotic order type in the same account's book no longer poisons the whole fetch
(`zerodha._norm_order`, `brokers/zerodha.py:133`).

### C6 — Abort on an unconfirmed entry cancel ignored the in-flight fill
`order_manager.py:643–673` (`_initiate_exit` defer logic), `:333` (square-off fill path)

**Scenario.** 15:15 square-off starts while an entry order is working.
`_initiate_exit` cancelled the remainder and — seeing `qty_filled == 0` — ABORTED the
trade *immediately*. But Kite's cancel response is a **request receipt**, not an
outcome: the fill can win the race. The COMPLETE update then arrived at a terminal
trade and was discarded (`on_order_update` ignores `TERMINAL_STATES`) ⇒ a filled,
naked, unexitable position from 15:15 to the 15:25 emergency hammer, in the most
volatile minutes of the session. The same flaw fired on `RECONCILE_FLATTEN`.

**Fix.** Never abort on an unconfirmed cancel. Zero-fill trades defer to the entry's
*authoritative* terminal update: CANCELLED with no fill → abort + refund (unchanged
path, still tested); COMPLETE/fill → adopt; and since square-off is active, the first
fill goes **straight to a marketable exit** instead of resting an SL the next pass
would cancel. A raced entry cancel (broker raises) also defers instead of pressing on.
M1's paced re-attempts plus C5's poll guarantee the deferred trade is revisited.

---

## Major

### M1 — Square-off escalation never retried trades stuck before the exit swap
`order_manager.py:838` (`process_square_off`)

**Scenario.** `start_square_off` calls `_initiate_exit`; the SL cancel hits a
transient network error → the trade stays `MANAGING`. `process_square_off` iterated
**only** `EXIT_PENDING` trades — nothing ever came back. The position stayed open past
15:15 until main.py's 15:25 `square_off_all` hammer: ten minutes of unmanaged exposure
plus broker-RMS auto-square-off penalty risk.

**Fix.** Every live non-`EXIT_PENDING` trade is re-attempted on the
`squareoff_escalation_secs` cadence (paced via `last_exit_attempt`; prompt first
retry; no 0.25s hammering of a dead link — tested).

**Termination proof for the escalation loop (hunt #7):** each pass does bounded work
per trade (one cancel + one place, both behind the token-bucket throttle, ≤3 bounded
backoff retries on reads); attempts are paced by `squareoff_escalation_secs`; the loop
itself never blocks the clock pass. The outer bound is `run_live`: at `SHUTDOWN_TIME`
(15:20) + `HARD_DEADLINE` (15:25) the engine fires the market-order hammer and exits
regardless. With M3's price clamp, escalated orders also remain *placeable*, so under
sustained API errors the system degrades to "retry every 20s until 15:25, then market
out" — it cannot spin or stall.

### M2 — Missing/zero `average_price` fabricated PnL and tripped the kill switch
`order_manager.py:320` (entry), `:697` (`_finalize_exit`), `:411` (per-fill ledger)

**Scenario.** An exit COMPLETE update with `average_price = 0` (Kite postbacks can
omit it) produced `pnl = (0 − 500) × 2000 = −10,00,000`: the kill switch tripped,
wrote the **daily lockout file**, and ended the session on a phantom loss. The
mirror-image: `entry_avg = 0` set the option catastrophe trigger to
`0 × (1 − pct) → 0.05` (no protection) and inflated later PnL upward, masking real
losses against the kill switch.

**Fix.** Both consumption points fall back to LTP with a CRITICAL "verify against the
contract note" log; per-fill notional in the C3 ledger does the same.

### M3 — Unbounded escalation aggression priced exits into guaranteed rejection
`order_manager.py:221` (`_marketable_price`)

**Scenario.** Aggression multiplies the offset per attempt (5 ticks × attempt #). For
an option quoting 5.00 the sell limit goes ≤ 0 after ~20 attempts (~7 minutes into
square-off at 20s cadence); Kite rejects non-positive limit prices, every re-placement
bounces, and the position survives to the 15:25 hammer. Runaway *buy* prices likewise
risk exchange price-band rejections.

**Fix.** Offset clamped to `max(10% of LTP, one tick)`; result floored at one tick.
A marketable limit only needs to cross the spread — LTP is re-read each attempt, so
the price keeps tracking a moving market.

### M4 — Watchdog reconnect and mid-session subscribes were thread-unsafe (twisted)
`brokers/zerodha.py:427` (`subscribe`), `:444` (`_start_ticker`), `:506` (`check_heartbeat`)

**Scenario.** Twisted has one global, non-restartable reactor. The watchdog built a
*new* `KiteTicker` and called `connect()` from the **engine thread**; with the reactor
already running, `connect()` goes straight to `connectWS` against the live reactor
from a foreign thread (verified in vendored `ticker.py:529`: the thread is only
spawned `if not reactor.running`). Failure modes are intermittent: wedged feed (no
ticks ⇒ no trailing, no software target/SL for options) or reactor-state corruption.
Mid-session option subscribes called `ws.sendMessage` from the engine thread, and
`_ws_on_connect` iterated `_subscribed` on the ticker thread while the engine mutates
it (`RuntimeError: set changed size during iteration` ⇒ resubscription silently lost).

**Fix.** All websocket work is marshalled via `reactor.callFromThread` (twisted's one
documented thread-safe entry): a connected-but-silent ticker is *nudged* with
`_close()` so the factory's own auto-reconnect machinery (which resubscribes
internally — see "clean" below) re-opens it on its own thread; a dead ticker is
stopped and a fresh connection is scheduled on the reactor thread. `_subscribed` is
lock-guarded on both threads.

**Re-verified (2026-06-16, after the M5 live freeze).** The marshalling itself holds —
`subscribe`/`set_mode`/connect/close are dispatched via `reactor.callFromThread`, and
`_subscribed` is lock-guarded. But M4 left two residues that M5 fixes: (a) the *whole*
restart sequence is now performed inside a single reactor-thread callback
(`_reconnect_on_reactor`) rather than scheduling the `close` on the reactor thread while
the engine thread separately drove `_start_ticker`; and (b) the forced close passed a
bare reason with no close code (see M5). M4's thread-safety claim stands; the close
*payload* and the post-failure recovery were the gaps.

---

### M5 — Watchdog forced reconnect crashed on a bare close reason, then froze the feed
`brokers/zerodha.py` (`check_heartbeat`, `_reconnect_on_reactor`, `_ws_on_connect`,
`_ws_on_ticks`); `config.py` (`ws_watchdog_grace_secs`)

**Scenario (observed live, paper session, 2026-06-16 09:15:00).** The heartbeat
watchdog logged `NO TICKS for 40s in market hours — forcing ticker reconnect` and the
process raised `Exception: close reason without close code` from
`kiteconnect/ticker.py:_close → autobahn sendClose`, after which the event loop froze
(no further ticks, no recovery). Three distinct defects compounded:

1. **The close crash.** The watchdog scheduled `kt._close(None, "watchdog reconnect")` —
   a reason with **no close code**. autobahn's `sendClose` *requires* a code when a
   reason is given (`protocol.py:1991`, `raise Exception("close reason without close
   code")`); only 1000 or 3000–4999 are valid. The nudge therefore always threw.
2. **The freeze.** `_close` runs on the **reactor thread** (it was scheduled via
   `callFromThread`), so the exception surfaced inside twisted's `runUntilCurrent`,
   where `_threadCallHandler` *catches and logs* it — it never reached the
   `try/except` in `check_heartbeat`, which is on the **engine/watchdog thread**. The
   socket stayed open-but-silent, `is_connected()` stayed `True`, and every
   `ws_watchdog_secs` the watchdog rescheduled the same broken close — a permanent
   no-tick wedge with no recovery, exactly the "M4 residue" symptom: the reconnect was
   still effectively a no-op from the watchdog thread's point of view.
3. **The false trigger at the open.** The drought fired at exactly 09:15:00. The
   ticker connects at 09:10 and takes a few pre-open ticks; `last_tick_monotonic` then
   carried the last pre-open tick (~09:14:20). At 09:15:00 `in_market_hours` flips
   `True` and the 40s pre-open lull instantly exceeded the 30s threshold — a false
   drought, not a dead feed.

**Fix.**
- **Valid close code.** The forced close always sends `_WS_CLOSE_NORMAL = 1000`
  (`kt._close(1000, …)` for the nudge; `kt.close(1000, …)` = `stop_retry()` + `_close`
  for the full restart). A bare reason can no longer be sent.
- **One reactor-thread callback + crash containment.** `check_heartbeat` (engine
  thread) only *decides*; it schedules a single `_reconnect_on_reactor(fresh)` via
  `reactor.callFromThread`. That callback does all socket work on the reactor thread
  and **catches everything** — an uncaught error there would be swallowed by
  `runUntilCurrent` and silently re-wedge the feed, so it logs loudly instead.
- **Backoff + escalation, never frozen.** Each forced reconnect increments
  `_reconnect_attempts` and sets an exponential `_next_reconnect_monotonic` gate
  (`ws_watchdog_secs · 2ⁿ`, capped at 120s) so a failing reconnect retries on a backoff
  instead of hammering or giving up; after `_WATCHDOG_NUDGE_ESCALATE` (3) failed
  nudges, or whenever the socket is already down, it escalates from a nudge to a full
  stop+fresh-start. A tick (`_ws_on_ticks`) or a successful connect (`_ws_on_connect`)
  clears the counters — recovery resets the machine.
- **Grace window.** A new `ws_watchdog_grace_secs` (default 60) holds the watchdog off
  for the first seconds after the open **and** after any (re)connect, so the pre-open
  lull and post-connect re-establishment can't false-fire it. `last_tick_monotonic` is
  no longer reset on a forced reconnect (it now reflects the true last tick, with the
  backoff gate—not a faked timestamp—preventing hammering).

**Tests** (`tests/test_watchdog_reconnect.py`, all reproduce-first; M4 cases in
`tests/test_zerodha_adapter.py` updated to the new contract):
`test_forced_close_sends_valid_code_not_bare_reason` (the exact live crash; the fake
ticker models autobahn's contract), `test_dead_ticker_restart_uses_valid_close_code`,
`test_reconnect_dispatched_via_reactor_not_inline` (deferred reactor proves the close
never runs inline on the watchdog thread), `test_failing_reconnect_retries_with_backoff_and_logs`
and `test_nudge_escalates_to_restart_after_repeated_failures` (no permanent freeze),
`test_feed_recovery_resets_backoff`, `test_no_false_trigger_in_grace_window_after_open`
and `test_no_false_trigger_right_after_connect`.

---

## Minor (documented; not fixed unless noted)

- **N1 — No process-instance lock.** Starting the bot twice (same day, same state
  dir) double-manages every trade — both processes place exits/SLs. **RESOLVED**:
  `pidlock.py` acquires `state/orb_trader.pid` race-free (`O_CREAT|O_EXCL`, no
  check-then-create gap) in `main.py` before broker init. A live owner refuses
  with exit code 4 naming the owning pid; a dead owner's stale file is reclaimed
  with a warning; every shutdown path releases via try/finally, and release never
  deletes a lock owned by another live process. Replays stay exempt — they are
  state-isolated by design (fresh temp state dir, sim clock, no broker orders).
  Regression: `tests/test_pidlock.py`.
- **N2 — Strategy ledger desync on adopted trades** (`strategy.py`). After a
  restart the strategy's per-side ledgers were empty while the OrderManager
  adopted live trades, permitting one extra same-side entry that day.
  **RESOLVED**: the per-side ledgers persist to a date-scoped
  `state/strategy_ledger_YYYYMMDD.json` on every mutation (atomic temp file +
  rename) and reload on startup; a new trading date starts clean. Belt and
  braces, reconciliation fires `on_trade_adopted` for every restored
  non-ABORTED trade and the strategy marks that instrument+side taken
  (conservative floor — never decrements, never grants a re-entry), so even a
  missing or corrupt ledger file can only block entries, never permit a
  duplicate. Regression: `tests/test_strategy_ledger.py`.
- **N3 — Reconcile flat-finalize price guess for options** uses `cat_trigger` and
  falls back to `sl_level` (underlying terms) if `cat_trigger` was never set —
  distorting journal/kill-switch numbers in that corner. After C4's replay the real
  fill price is used whenever the book has it; the guess survives only when the book
  is silent. Accept.
- **N4 — `_place_hard_sl` failure path passes `entry_placed_at` as `now`**
  (`order_manager.py:401`) — `last_exit_attempt` starts stale, so the first escalation
  fires sooner than configured. Conservative direction; accept.
- **N5 — Journal loses `sl_order_id` on the target path** (cleared during the swap;
  the journal row records empty). Audit-trail cosmetics; the order id remains in the
  state file's `exit_order_fills`/logs. Accept.
- **N6 — `OrderManager._persist` wrote the state file non-atomically** (follow-up
  found while fixing N2: the strategy ledger got the atomic pattern, the trade
  state did not). A process death mid-`write_text` could truncate
  `state/trades_YYYYMMDD.json` — destroying the very state crash recovery
  depends on — and a garbled-but-parseable file crashed startup out of
  `Trade.from_dict` (`ValueError` escaped the loader's except tuple).
  **RESOLVED**: both state files now write through `config.atomic_write_json`
  (full payload to a temp file in the same directory, flush + `os.fsync`,
  `os.replace`), and the loader catches everything, discards any partial load,
  and falls back to broker order-book reconciliation (C4 replay + orphan/stray
  handling) with a critical log — never crashes, never skips reconciliation.
  Regression: `tests/test_state_persistence.py`.
- **N6 — `_norm_order` brittleness** — fixed as part of C1/C5 (unknown `order_type`
  normalizes to MARKET with a warning instead of raising and poisoning the fetch).
- **N7 — Watchdog with a dead token** (mid-session token invalidation) re-creates a
  ticker every `ws_watchdog_secs`; each attempt fails auth and is closed. Bounded
  (one at a time, retries stopped on the old one), loud, but log-noisy. Accept; see
  the token-invalidation walkthrough below.

---

## Hunt-list categories with no (remaining) findings — stated explicitly

- **Trailing never-loosens invariant (hunt #5): clean.** `_maybe_trail`
  (`order_manager.py:584`) computes the candidate from the close, requires
  `(candidate − sl_level) · d > 0` before acting, asserts the same, updates local
  state, and **reverts `sl_level` on modify failure** — so local state never assumes a
  broker modify succeeded. Tick-rounding cannot loosen the broker trigger (equal-tick
  rounding ⇒ no-op modify). Options trail only software state (the broker cat-stop is
  intentionally static), enforced via the on-tick software stop. Synthetic candles
  after a feed gap repeat the previous close ⇒ no profit increase ⇒ no tightening, and
  loosening is structurally impossible. Covered by existing tests
  (`test_trailing_activates_only_at_1R_and_never_loosens`).
- **Reconnect resubscription (hunt #8): clean** (proven against vendored source).
  `KiteTicker._on_open` calls `resubscribe()` on every non-first connect
  (`ticker.py:684`), *and* the user `on_connect` callback fires per successful
  connection, re-sending the full `_subscribed` set in FULL mode. Duplicate
  subscriptions are idempotent server-side. Stale/duplicate ticks after reconnect are
  dropped by `DataHandler`'s out-of-order guard; candle volume is cumulative-diff
  based, so re-delivered ticks cannot double-count volume.
- **Thread races inside OrderManager (hunt #3): clean by design.** Live order updates
  and ticks are *enqueued* by the ticker thread and drained on the single engine
  thread (`main.py:84`, `_drain_queue`); PaperBroker callbacks are synchronous on the
  engine thread. No OrderManager state needs locks; the adapter-side races that did
  exist were M4. The callback-vs-poll double-processing concern is answered by
  idempotent handlers (C3/C5), tested via replayed updates.
- **Mid-session token invalidation at 13:00 (hunt #7): acceptable degraded posture.**
  Walked: every REST call raises `TokenException` (not retried — correct); all
  OrderManager call sites catch and keep the trade in a retryable state; the **hard SL
  keeps resting at the broker** (the design's crash answer); the ticker fails
  reconnect loudly (`on_noreconnect`) and the watchdog keeps trying (N7); square-off
  attempts retry every 20s and the session terminates via the 15:25 hammer + exit
  code 1. Recovery requires operator re-auth + restart, which reconciliation (C4) now
  handles for every state. No fix required beyond what's above.
- **Numerics (hunt #10): clean after M3.** Every price sent broker-ward passes
  `round_to_tick` (entry, SL trigger+limit, trail modifies, exits, clamp floor);
  trigger comparisons use signed-side inequalities on ticks, not equality; the only
  float-dust effect is a possible no-op modify (harmless).

---

## Residual risks — watch during paper trading

1. **The ambiguous-placement tail (C1/C5).** If a placement times out, isn't in the
   book at +1s, and lands later, it is adopted on the next same-signature placement or
   cancelled by the poll sweep within ~5s — but a fill in that window creates position
   drift that only `_reconcile_trade`'s NOT-FLAT/critical logs surface. *Watch for:*
   `untracked WORKING order` and `RECONCILE MISMATCH` log lines; any of these in paper
   is a red flag to investigate before live.
2. **Position-feed lag vs. corrective action.** `_reconcile_trade` deliberately only
   *logs* a post-exit position mismatch (Kite's positions API can lag fills by
   seconds; auto-flattening on a stale read would itself create the duplicate-order
   bug this review hunts). If paper trading shows real mismatches, add a
   delayed/confirmed corrective pass rather than an immediate one.
3. **Modify-vs-fill races on exit shrink (C3).** `_sync_exit_qty` can lose a race
   (exit fills past the new target before the modify lands). The ledger then shows
   `qty_open < 0`; finalization still happens and the reconcile check flags the
   residual. *Watch for:* `exit qty sync raced` warnings paired with non-flat EOD.
4. **Escalation under sustained API failure.** Proven to terminate via the 15:25
   hammer, but between 15:15 and 15:25 fills depend on Kite accepting *something*.
   *Watch:* counts of `escalated exit placement failed` per session; more than a
   handful means the throttle budget or clamp needs tuning.
5. **Order-poll cadence (5s)** is a deliberate latency/budget trade-off (3/s general
   bucket shared with LTP lookups). If paper shows stale-update gaps mattering (e.g.,
   SL fills detected only by poll), lower `ORDER_POLL_SECS` before raising order rate.
6. **N1/N2** above (double-start, strategy ledger after restart) are fixed —
   the PID lockfile (`pidlock.py`, exit code 4) and the persisted per-side
   ledger (`strategy.py`) closed both former runbook footguns; see the
   resolved entries under Minor.
7. **Watchdog reconnect under a genuinely dead feed (M5).** The crash/freeze is fixed
   and a real drought now reconnects with backoff. Two things to watch on the next live
   run: (a) the grace window means the *first* possible reconnect is `09:15:00 +
   WS_WATCHDOG_GRACE_SECS` (default 60s) — if the feed is truly dead at the open, the
   first action is ~09:16:00, which is acceptable but worth confirming against a real
   open; (b) the nudge→restart escalation and backoff are exercised only by unit fakes,
   not yet against a live wedged socket. *Watch for:* repeated `forcing ticker
   reconnect`/`forcing ticker restart` lines, `watchdog forced reconnect FAILED`, or
   `KiteTicker gave up reconnecting`. A burst that never resolves to resumed ticks means
   the backoff cap or escalation threshold needs tuning, or the token went dead (N7).
