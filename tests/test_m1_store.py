"""Schema v7 and the M1-CONF lifecycle persistence: migration, idempotent and guarded
transitions, the atomic ALERTED + cooldown write, and the funnel."""
from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3

import pytest

from data.operational_store import (
    _SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, _SCHEMA_V4, _SCHEMA_V5, _SCHEMA_V6,
    OperationalStore, StoreError,
)
from m1_fixtures import events_for, fake_m1_signal
from signals import m1_reporting
from signals.signal_manager import SqliteSignalState
from strategy.m1_conf import CANCELLED, EXPIRED, M1Event
from test_m1_decision import NOW, SPOT, assessment, decide, selection

T0 = NOW - dt.timedelta(seconds=10)


@pytest.fixture()
def store(tmp_path):
    s = OperationalStore(str(tmp_path / "ops.sqlite3"))
    yield s
    s.close()


def signal(**kw):
    kw.setdefault("stop_level", 25975.0)
    kw.setdefault("close", SPOT)
    return fake_m1_signal(T0, **kw)


def confirm(store, sig):
    store.apply_m1_events(events_for(sig), sig.confirmation.start, NOW)


# ------------------------------------------------------------------ migration
def test_v6_database_migrates_to_v7_with_a_backup_and_every_row_intact(tmp_path):
    path = str(tmp_path / "prod.sqlite3")
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA foreign_keys = ON")
    for statement in _SCHEMA_V1 + _SCHEMA_V2 + _SCHEMA_V3 + _SCHEMA_V4 + _SCHEMA_V5 + _SCHEMA_V6:
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 6")
    raw.execute(
        "INSERT INTO vx_signals (vx_signal_id, trading_date, detected_at, module, direction, "
        "expansion_direction, expansion_start, expansion_open, expansion_high, expansion_low, "
        "expansion_close, confirmation_start, confirmation_open, confirmation_high, confirmation_low, "
        "confirmation_close, atr, mean_prior_range, stop_level, disposition, disposition_at) VALUES "
        "('VX-OLD','2026-12-16','t','CONTINUE','BULLISH','BULLISH','t',1,2,0.5,1.5,'t',1,2,0.5,1.5,"
        "1,1,1,'ALERTED','t')")
    raw.execute("INSERT INTO daily_state VALUES ('2026-12-16', 1, 't')")
    raw.commit()
    before = {t: raw.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for (t,) in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    raw.close()
    migrated = OperationalStore(path)
    try:
        assert migrated.schema_version() == 7
        assert {"m1_setups", "m1_cooldowns", "m1_engine_state"} <= set(migrated.table_names())
        counts = migrated.row_counts()
        for table, n in before.items():
            if table != "sqlite_sequence":
                assert counts[table] == n, table
        assert migrated.get_vx_signal("VX-OLD")["disposition"] == "ALERTED"
    finally:
        migrated.close()
    backup = sqlite3.connect(f"{path}.bak-v6")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 6
    backup.close()


# ------------------------------------------------------------------ lifecycle writes
def test_events_are_persisted_once_and_replays_change_nothing(store):
    sig = signal()
    assert store.apply_m1_events(events_for(sig), sig.confirmation.start, NOW) == {
        "ARMED": 1, "CANCELLED": 0, "EXPIRED": 0, "CONFIRMED": 1}
    assert store.apply_m1_events(events_for(sig), sig.confirmation.start, NOW) == {
        "ARMED": 0, "CANCELLED": 0, "EXPIRED": 0, "CONFIRMED": 0}
    row = store.get_m1_setup(sig.signal_id)
    assert row["status"] == "ARMED" and row["confirmation_close"] == SPOT
    assert row["setup_low"] == sig.setup.candle.low and row["ema20"] == sig.setup.ema20
    assert row["stop_level"] == sig.stop_level and row["raw_stop"] == sig.raw_stop
    assert row["signal_time"] == sig.signal_time.isoformat()


@pytest.mark.parametrize("kind", [CANCELLED, EXPIRED])
def test_terminal_setups_never_change_again(store, kind):
    sig = signal()
    armed = events_for(sig)[0]
    store.apply_m1_events([armed, M1Event(kind, sig.setup, sig.confirmation.start, "why")], None, NOW)
    assert store.apply_m1_events(events_for(sig), None, NOW)["CONFIRMED"] == 0
    assert store.get_m1_setup(sig.signal_id)["status"] == kind
    assert not store.finalize_m1_signal(sig.signal_id, "RISK_BLOCKED", "x", NOW)


def test_the_evaluated_mark_never_moves_backwards(store):
    later = NOW.replace(minute=40)
    store.apply_m1_events([], later, NOW)
    store.apply_m1_events([], NOW.replace(minute=10), NOW)
    assert store.m1_restart_state()["last_evaluated"] == later.isoformat()


def test_decision_statuses_need_a_confirmation(store):
    sig = signal()
    store.apply_m1_events(events_for(sig)[:1], None, NOW)          # ARMED, not confirmed
    assert not store.finalize_m1_signal(sig.signal_id, "VALIDATION_REJECTED", "x", NOW)
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute("UPDATE m1_setups SET status = 'RISK_BLOCKED' WHERE setup_id = ?", (sig.signal_id,))
    for bad in ("ARMED", "ALERTED", "EXPIRED", "CANCELLED", "DETECTED"):
        with pytest.raises(StoreError):
            store.finalize_m1_signal(sig.signal_id, bad, "x", NOW)


def test_finalize_is_once_only(store):
    sig = signal()
    confirm(store, sig)
    assert store.finalize_m1_signal(sig.signal_id, "RISK_BLOCKED", "risk", NOW)
    assert not store.finalize_m1_signal(sig.signal_id, "VALIDATION_REJECTED", "again", NOW)
    assert store.get_m1_setup(sig.signal_id)["status"] == "RISK_BLOCKED"


def test_restart_state_separates_armed_and_undecided(store):
    armed, pending = signal(signal_id="M1-A-UP"), signal(direction="BEARISH", signal_id="M1-P-DN")
    store.apply_m1_events(events_for(armed)[:1], None, NOW)
    confirm(store, pending)
    state = store.m1_restart_state()
    assert [r["setup_id"] for r in state["armed"]] == ["M1-A-UP"]
    assert [r["setup_id"] for r in state["pending"]] == ["M1-P-DN"]
    assert state["cooldowns"] == {}


# ------------------------------------------------------------------ alert + cooldown (P3)
def report(store, sig):
    result = decide(signal=sig, selection=selection(assessment()))
    assert result.actionable
    return m1_reporting.report_m1_signal(
        result, sig, selection(assessment()), SPOT, "TRENDING", store,
        SqliteSignalState(store, 2), 120.0)


def test_recording_the_alert_marks_alerted_and_starts_the_cooldown_atomically(store):
    sig = signal()
    confirm(store, sig)
    result = report(store, sig)
    assert result.recorded
    row = store.get_m1_setup(sig.signal_id)
    assert row["status"] == "ALERTED" and row["opportunity_id"] == result.opportunity_id
    assert store.m1_restart_state()["cooldowns"] == {"BULLISH": sig.confirmation.start.isoformat()}
    opp = store._conn.execute("SELECT strategy, setup_type FROM opportunities").fetchone()
    assert tuple(opp) == ("M1-CONF", "M1_CONF")


def test_an_alert_for_a_setup_that_is_not_an_undecided_signal_rolls_back_everything(store):
    sig = signal()
    store.apply_m1_events(events_for(sig)[:1], None, NOW)          # never confirmed
    with pytest.raises(StoreError):
        report(store, sig)
    counts = store.row_counts()
    assert counts["opportunities"] == 0 and counts["signals"] == 0 and counts["notification_events"] == 0
    assert store.trades_today(NOW.date()) == 0 and counts["m1_cooldowns"] == 0


def test_rejected_signals_never_touch_the_cooldown(store):
    sig = signal()
    confirm(store, sig)
    store.finalize_m1_signal(sig.signal_id, "VALIDATION_REJECTED", "no contract", NOW)
    assert store.m1_restart_state()["cooldowns"] == {}


def test_cooldown_only_moves_forward(store):
    first = signal(signal_id="M1-1-UP")
    confirm(store, first)
    assert report(store, first).recorded
    older = dataclasses.replace(first, signal_id="M1-0-UP",
                                setup=dataclasses.replace(first.setup, setup_id="M1-0-UP"),
                                confirmation=dataclasses.replace(first.confirmation,
                                                                 start=first.confirmation.start - dt.timedelta(minutes=30)))
    store.apply_m1_events(events_for(older), None, NOW)
    store._alert_m1_setup(store._conn, "M1-0-UP", report_opportunity_id(store), NOW.isoformat())
    assert store.m1_restart_state()["cooldowns"]["BULLISH"] == first.confirmation.start.isoformat()


def report_opportunity_id(store):
    return store._conn.execute("SELECT opportunity_id FROM opportunities").fetchone()[0]


def test_funnel_counts_every_status_and_cooldown_blocked_cancellations(store):
    a, b, c = signal(signal_id="M1-A-UP"), signal(signal_id="M1-B-UP"), signal(signal_id="M1-C-UP")
    confirm(store, a)
    report(store, a)
    store.apply_m1_events([events_for(b)[0], M1Event(CANCELLED, b.setup, b.confirmation.start,
                                                     "COOLDOWN_BLOCKED: confirmation inside cooldown")], None, NOW)
    store.apply_m1_events(events_for(c)[:1], None, NOW)
    funnel = store.m1_funnel()
    assert funnel["setups"] == 3 and funnel["armed"] == 1 and funnel["alerted"] == 1
    assert funnel["cancelled"] == 1 and funnel["cancelled_cooldown_blocked"] == 1
    assert funnel["confirmed"] == 1 and funnel["opportunity_outcomes"] == {"ACTIVE": 1}
    assert store.m1_funnel(NOW.date() - dt.timedelta(days=1))["setups"] == 0
