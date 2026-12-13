"""Signal state tests. Phase 9 covers the in-memory state; Phase 10 adds the
SQLite-backed persistence tests (restart recovery, delivery status)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

from signals.signal_manager import InMemorySignalState

DAY = dt.date(2026, 12, 14)


def decision(key="k1", actionable=True, instrument_key="CE-1", ask=100.0, day=DAY):
    plan = SimpleNamespace(instrument_key=instrument_key, entry_reference_ask=ask)
    return SimpleNamespace(
        actionable=actionable, plan=plan if actionable else None,
        idempotency_key=key, trading_date=day,
    )


def test_recording_counts_once_per_unique_key_and_tracks_active_entry():
    state = InMemorySignalState()
    assert state.trades_today(DAY) == 0
    assert state.record_signal(decision("k1")) is True
    assert state.record_signal(decision("k1")) is False
    assert state.record_signal(decision("k2", instrument_key="CE-2", ask=50.0)) is True
    assert state.trades_today(DAY) == 2
    assert state.is_duplicate("k1") and not state.is_duplicate("zzz")
    assert state.active_entry_reference("CE-1") == 100.0
    assert state.active_entry_reference("missing") is None


def test_daily_counter_is_scoped_to_the_trading_date():
    state = InMemorySignalState()
    state.record_signal(decision("k1"))
    assert state.trades_today(DAY + dt.timedelta(days=1)) == 0


def test_non_actionable_or_keyless_decisions_are_ignored():
    state = InMemorySignalState()
    assert state.record_signal(decision(actionable=False)) is False
    keyless = decision("x")
    keyless.idempotency_key = None
    assert state.record_signal(keyless) is False
    assert state.trades_today(DAY) == 0


def test_close_signal_frees_the_active_slot():
    state = InMemorySignalState()
    state.record_signal(decision("k1"))
    state.close_signal("CE-1")
    assert state.active_entry_reference("CE-1") is None
    state.close_signal("never-existed")  # safe no-op


# ----------------------------------------------------- Phase 10: SQLite state
from data.operational_store import OperationalStore  # noqa: E402
from signals.signal_manager import SqliteSignalState  # noqa: E402


def sqlite_decision(key="k1", instrument_key="CE-1", ask=100.0):
    plan = SimpleNamespace(
        option_type="CE", instrument_key=instrument_key, trading_symbol="NIFTY 26000 CE",
        expiry=dt.date(2026, 12, 17), strike=26000.0, entry_reference_ask=ask,
        spot_invalidation=25980.0, exit_logic="Exit below the level.",
    )
    return SimpleNamespace(
        actionable=True, plan=plan, idempotency_key=key, trading_date=DAY,
        decided_at=dt.datetime(2026, 12, 14, 10, 30, tzinfo=dt.timezone.utc),
        setup_type="BREAKOUT_RETEST",
        score_summary={"normalized_score": 80.0, "band": "STRONG", "coverage_percent": 90.0},
    )


def test_sqlite_state_matches_in_memory_semantics():
    store = OperationalStore(":memory:")
    state = SqliteSignalState(store, max_daily_trades=2)
    assert state.trades_today(DAY) == 0
    assert state.record_signal(sqlite_decision("k1")) is True
    assert state.record_signal(sqlite_decision("k1")) is False  # duplicate
    assert state.record_signal(sqlite_decision("k2", "CE-2", 50.0)) is True
    assert state.record_signal(sqlite_decision("k3", "CE-3")) is False  # limit
    assert state.trades_today(DAY) == 2
    assert state.is_duplicate("k1") and not state.is_duplicate("k3")
    assert state.active_entry_reference("CE-1") == 100.0
    assert state.close_signal("CE-1") == 1
    assert state.active_entry_reference("CE-1") is None
    store.close()


def test_sqlite_state_ignores_non_actionable_decisions():
    store = OperationalStore(":memory:")
    state = SqliteSignalState(store, 2)
    assert state.record_signal(decision(actionable=False)) is False
    assert state.trades_today(DAY) == 0
    store.close()


def test_sqlite_state_survives_restart(tmp_path):
    path = str(tmp_path / "state.sqlite3")
    first = OperationalStore(path)
    assert SqliteSignalState(first, 1).record_signal(sqlite_decision("k1")) is True
    first.close()
    second = OperationalStore(path)
    state = SqliteSignalState(second, 1)
    assert state.trades_today(DAY) == 1
    assert state.record_signal(sqlite_decision("k9", "CE-9")) is False
    assert state.active_entry_reference("CE-1") == 100.0
    second.close()
