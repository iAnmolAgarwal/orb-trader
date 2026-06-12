"""REVIEW.md N6 regression: OrderManager trade-state persistence must be
atomic (full payload to a same-directory temp file, flush + fsync, then
os.replace) so a process death mid-write can never destroy
state/trades_YYYYMMDD.json. The loader must match: a corrupt or truncated
state file logs a clear warning and falls back to broker order-book
reconciliation (the C4 mechanism) — never crashes, never skips reconciliation."""

import json
import os
from datetime import date, datetime

from brokers.base import OrderType, Position, Side
from config import IST, Settings
from journal import TradeJournal
from order_manager import OrderManager, Trade
from risk_manager import RiskManager

from test_order_manager import EQ_TOKEN, MockBroker, eq_signal

TODAY = date(2026, 6, 12)
NOW = datetime(2026, 6, 12, 10, 0, 0, tzinfo=IST)


def state_path(state_dir):
    return state_dir / f"trades_{TODAY.strftime('%Y%m%d')}.json"


def tmp_sibling(state_dir):
    return state_path(state_dir).with_name(state_path(state_dir).name + ".tmp")


def make_om(broker, state_dir, sub):
    aux = state_dir / sub
    risk = RiskManager(Settings(), capital=1_000_000.0, today=TODAY,
                       state_dir=aux)
    om = OrderManager(Settings(), broker, risk, TradeJournal(aux / "j.csv"),
                      today=TODAY, state_dir=state_dir)
    broker.set_order_update_callback(om.on_order_update)
    return om


def managed_trade(state_dir):
    """A filled MANAGING trade with its entry/SL in the mock book and the
    matching broker position — the canonical crash-restart fixture."""
    broker = MockBroker()
    broker.ltp = {EQ_TOKEN: 500.0}
    om = make_om(broker, state_dir, "r1")
    trade = om.handle_signal(eq_signal(), NOW)
    broker.fill(trade.entry_order_id, 500.0)
    assert trade.state == "MANAGING"
    broker.positions = [Position("RELIANCE", "NSE", 2000, 500.0,
                                 tag=trade.trade_id)]
    return broker, om, trade


def test_interrupted_save_leaves_previous_state_intact(tmp_path, monkeypatch):
    broker, om, trade = managed_trade(tmp_path)
    before = state_path(tmp_path).read_text()
    json.loads(before)                       # sanity: parseable baseline

    def boom(src, dst):
        raise OSError("simulated death between temp write and replace")

    monkeypatch.setattr(os, "replace", boom)
    trade.sl_level = 999.0                   # a mutation worth persisting
    om._persist()                            # the save is interrupted

    after = state_path(tmp_path).read_text()
    assert after == before                   # original intact, not half-written
    json.loads(after)


def test_garbled_state_file_never_crashes_reconciliation(tmp_path, caplog):
    broker, om, trade = managed_trade(tmp_path)
    # parseable JSON, garbage content: a bad datetime raises ValueError out of
    # Trade.from_dict — the old loader's except tuple let it crash startup
    payload = json.loads(state_path(tmp_path).read_text())
    payload["trades"][trade.trade_id]["entry_time"] = "not-a-datetime"
    state_path(tmp_path).write_text(json.dumps(payload))

    om2 = make_om(broker, tmp_path, "r2")
    n_places = len(broker.places())
    with caplog.at_level("CRITICAL", logger="orb.orders"):
        om2.reconcile_startup(NOW)           # must not raise
    assert any("unreadable" in r.message for r in caplog.records)
    assert om2.trades == {}                  # no half-loaded state survives
    # reconciliation was NOT skipped: the tagged position is handled (orphan
    # flatten), the stray SL cancelled — and nothing else placed
    assert len(broker.places()) == n_places + 1
    flatten = broker.places()[-1]
    assert (flatten[2], flatten[3], flatten[4]) == (Side.SELL, 2000,
                                                    OrderType.MARKET)
    assert ("cancel", trade.sl_order_id) in broker.ops


def test_truncated_state_file_never_crashes_reconciliation(tmp_path, caplog):
    broker, om, trade = managed_trade(tmp_path)
    content = state_path(tmp_path).read_text()
    state_path(tmp_path).write_text(content[: len(content) // 2])

    om2 = make_om(broker, tmp_path, "r2")
    with caplog.at_level("CRITICAL", logger="orb.orders"):
        om2.reconcile_startup(NOW)
    assert any("unreadable" in r.message for r in caplog.records)
    assert om2.trades == {}


def test_crash_mid_write_leftover_tmp_still_adopts_cleanly(tmp_path):
    broker, om, trade = managed_trade(tmp_path)
    # the atomicity payoff: dying mid-write leaves a garbled TEMP file beside
    # an intact state file — restart adopts from the good file, places nothing
    tmp_sibling(tmp_path).write_text('{"seq": 1, "tra')
    om2 = make_om(broker, tmp_path, "r2")
    n_places = len(broker.places())
    om2.reconcile_startup(NOW)
    adopted = om2.trades[trade.trade_id]
    assert adopted.state == "MANAGING"
    assert adopted.sl_order_id == trade.sl_order_id
    assert len(broker.places()) == n_places          # no duplicate orders


def test_persist_round_trip_is_complete_and_equal(tmp_path):
    broker, om, trade = managed_trade(tmp_path)
    payload = json.loads(state_path(tmp_path).read_text())  # always valid JSON
    assert payload["seq"] == om._seq
    assert payload["order_index"] == {k: list(v)
                                      for k, v in om._order_index.items()}
    restored = Trade.from_dict(payload["trades"][trade.trade_id])
    assert restored.to_dict() == trade.to_dict()            # loads back equal
    assert not tmp_sibling(tmp_path).exists()               # temp never lingers
