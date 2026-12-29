"""Operational store tests (Phase 10): schema, atomic recording, restart
recovery, notification idempotency, retention and the no-market-data rule."""

from __future__ import annotations

import datetime as dt
import inspect
import sqlite3
import threading
from dataclasses import dataclass
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import data.operational_store as store_module
from data.operational_store import (
    ALLOWED_TABLES,
    OperationalStore,
    RecordOutcome,
    SCHEMA_VERSION,
    StoreError,
    clean_text,
    signal_id_for,
)
from options.contract_selector import ContractSelection
from options.option_evaluator import ContractAssessment
from risk.risk_manager import STATE_BUY_CE, STATE_NO_TRADE, RiskInputs, RiskSettings, decide
from signals.signal_manager import SqliteSignalState

ZONE = ZoneInfo("Asia/Kolkata")
NOW = dt.datetime(2026, 12, 14, 10, 30, tzinfo=ZONE)
DAY = NOW.date()
EXPIRY = dt.date(2026, 12, 17)


def make_decision(key="2026-12-14:cand-1:NSE_FO|1", instrument_key="NSE_FO|1",
                  option_type="CE", ask=100.0, day=DAY, now=NOW, strike=26000.0):
    plan = SimpleNamespace(
        option_type=option_type, instrument_key=instrument_key,
        trading_symbol=f"NIFTY {int(strike)} {option_type}", expiry=EXPIRY,
        strike=strike, entry_reference_ask=ask, spot_invalidation=25980.0,
        exit_logic="Exit if a completed 1m candle closes below the level.",
    )
    return SimpleNamespace(
        actionable=True, plan=plan, idempotency_key=key, trading_date=day,
        decided_at=now, setup_type="BREAKOUT_RETEST",
        score_summary={"normalized_score": 82.5, "band": "STRONG",
                       "coverage_percent": 90.0, "scoring_version": "1.0"},
    )


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "ops" / "operational.sqlite3")


# ------------------------------------------------------------------ schema
def test_schema_contains_only_approved_tables_and_guide_columns(store):
    assert store.schema_version() == SCHEMA_VERSION == 7
    assert set(store.table_names()) <= ALLOWED_TABLES
    assert set(store.table_names()) >= {
        "signals", "signal_events", "notification_events", "daily_state",
        "data_quality_events", "opportunities",
    }
    assert {
        "id", "created_at", "trading_date", "direction", "setup_type",
        "instrument_key", "option_symbol", "expiry", "strike", "option_type",
        "opportunity_score", "score_band", "score_coverage", "entry_reference",
        "invalidation_reference", "exit_plan", "status",
    } <= set(store.column_names("signals"))
    assert set(store.column_names("signal_events")) == {
        "id", "signal_id", "event_type", "event_at", "details_json"}
    assert set(store.column_names("notification_events")) == {
        "id", "signal_id", "channel", "idempotency_key", "status",
        "attempt_count", "last_attempt_at", "delivered_at", "error_summary",
        "message_text", "created_at"}
    assert set(store.column_names("opportunities")) == {
        "opportunity_id", "signal_timestamp", "trading_date", "direction",
        "trading_symbol", "instrument_key", "strike", "expiry",
        "entry_reference", "target_price", "stop_loss_price",
        "opportunity_score", "score_breakdown_json", "market_regime",
        "setup_type", "status", "outcome_at", "observed_premium",
        "outcome_detail", "exit_reason", "exit_price_basis", "scoring_version",
        "strategy"}
    assert set(store.column_names("daily_state")) == {
        "trading_date", "actual_trade_count", "updated_at"}
    assert set(store.column_names("data_quality_events")) == {
        "id", "event_at", "instrument_key", "event_type", "severity", "summary"}
    assert set(store.column_names("opportunity_metrics")) == {
        "opportunity_id", "metrics_version", "created_at",
        "leg_start_time", "leg_start_price", "leg_direction", "spot_at_signal",
        "leg_move_points", "leg_move_atr", "ema20_distance_points",
        "ema20_distance_atr", "breakout_reference", "retest_price",
        "breakout_to_signal_seconds", "breakout_extension_points",
        "underlying_risk_points", "atr_at_signal", "ema20_at_signal",
        "previous_opportunity_id", "previous_opportunity_status",
        "seconds_since_previous_outcome", "same_direction_as_previous",
        "same_market_leg", "outcome_recorded_at", "outcome_duration_seconds",
        "completed_candles_before_outcome", "underlying_price_at_outcome",
        "breakout_level_reclaimed", "five_minute_market_regime"}
    with pytest.raises(StoreError):
        store.column_names("ticks")


# Per-opportunity scalars whose names contain a guarded word but which store
# no market data: a count of 1m candle closes between signal and outcome.
# opportunity_context also keeps ONE snapshot of the selected contract's quote
# facts at alert time (never a series), plus leg candle counts.
SCALAR_COLUMN_EXEMPTIONS = frozenset({
    "completed_candles_before_outcome", "leg_candle_count",
    "option_bid", "option_ask", "option_bid_qty", "option_ask_qty", "option_volume",
})


def test_no_market_data_storage_is_possible_by_construction(store):
    forbidden_fragments = ("tick", "candle", "ohlc", "snapshot", "feature",
                           "chain", "quote", "regime", "rejected", "score_history")
    for table in store.table_names():
        assert not any(f in table for f in forbidden_fragments)
        for column in store.column_names(table) if table in ALLOWED_TABLES else []:
            if column in SCALAR_COLUMN_EXEMPTIONS:
                continue
            assert not any(f in column for f in ("tick", "candle", "ohlc", "feature",
                                                 "volume", "bid", "ask", "ltp"))
    public_methods = [
        name for name, _ in inspect.getmembers(OperationalStore, inspect.isfunction)
        if not name.startswith("_")
    ]
    assert not any(
        any(f in name for f in ("tick", "candle", "snapshot", "feature", "quote"))
        for name in public_methods
    )
    source = inspect.getsource(store_module).lower()
    for statement in ("create table ticks", "create table candles",
                      "create table option_chain", "insert into ticks"):
        assert statement not in source


def test_reopen_is_idempotent_and_newer_schema_is_refused(db_path):
    first = OperationalStore(db_path)
    first.record_signal(make_decision(), 2)
    first.close()
    second = OperationalStore(db_path)
    assert second.row_counts()["signals"] == 1
    second.close()
    raw = sqlite3.connect(db_path)
    raw.execute("PRAGMA user_version = 99")
    raw.commit()
    raw.close()
    with pytest.raises(StoreError, match="newer than this application"):
        OperationalStore(db_path)


def test_unopenable_path_fails_with_store_error(tmp_path):
    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")
    with pytest.raises(StoreError):
        OperationalStore(str(blocker / "child" / "db.sqlite3"))


# --------------------------------------------------------------- recording
def test_record_signal_persists_plan_fields_event_and_counter(store):
    outcome, signal_id = store.record_signal(make_decision(), 2)
    assert outcome is RecordOutcome.RECORDED
    assert signal_id == signal_id_for("2026-12-14:cand-1:NSE_FO|1")
    row = store.get_signal(signal_id)
    assert row["direction"] == "BULLISH" and row["option_type"] == "CE"
    assert row["instrument_key"] == "NSE_FO|1"
    assert row["opportunity_score"] == 82.5 and row["score_band"] == "STRONG"
    assert row["score_coverage"] == 90.0
    assert row["entry_reference"] == 100.0 and row["invalidation_reference"] == 25980.0
    assert row["expiry"] == "2026-12-17" and row["status"] == "ACTIVE"
    assert row["created_at"].startswith("2026-12-14T10:30:00")
    events = store.signal_events(signal_id)
    assert [e["event_type"] for e in events] == ["CREATED"]
    assert store.trades_today(DAY) == 1
    assert store.active_entry_reference("NSE_FO|1") == 100.0
    assert store.is_duplicate("2026-12-14:cand-1:NSE_FO|1")


def test_bearish_signal_maps_to_pe_and_bearish_direction(store):
    _, signal_id = store.record_signal(
        make_decision(key="k-pe", instrument_key="NSE_FO|2", option_type="PE"), 2)
    row = store.get_signal(signal_id)
    assert row["direction"] == "BEARISH" and row["option_type"] == "PE"


def test_duplicate_processing_creates_one_signal_and_one_count(store):
    decision = make_decision()
    assert store.record_signal(decision, 2)[0] is RecordOutcome.RECORDED
    for _ in range(3):
        assert store.record_signal(decision, 2)[0] is RecordOutcome.DUPLICATE
    assert store.row_counts()["signals"] == 1
    assert store.trades_today(DAY) == 1


def test_daily_limit_is_enforced_atomically_at_the_boundary(store):
    assert store.record_signal(make_decision(key="a", instrument_key="I1"), 2)[0] is RecordOutcome.RECORDED
    assert store.record_signal(make_decision(key="b", instrument_key="I2"), 2)[0] is RecordOutcome.RECORDED
    outcome, signal_id = store.record_signal(make_decision(key="c", instrument_key="I3"), 2)
    assert outcome is RecordOutcome.LIMIT_REACHED and signal_id is None
    assert store.trades_today(DAY) == 2
    assert store.is_duplicate("c") is False
    # A new trading date starts a fresh counter.
    tomorrow = DAY + dt.timedelta(days=1)
    assert store.record_signal(
        make_decision(key="d", instrument_key="I4", day=tomorrow,
                      now=NOW + dt.timedelta(days=1)), 2)[0] is RecordOutcome.RECORDED
    assert store.trades_today(tomorrow) == 1


def test_non_actionable_or_incomplete_decisions_are_rejected(store):
    inactive = make_decision()
    inactive.actionable = False
    with pytest.raises(StoreError):
        store.record_signal(inactive, 2)
    no_key = make_decision()
    no_key.idempotency_key = None
    with pytest.raises(StoreError):
        store.record_signal(no_key, 2)
    no_summary = make_decision()
    no_summary.score_summary = {}
    with pytest.raises(StoreError, match="lacks"):
        store.record_signal(no_summary, 2)
    assert store.row_counts()["signals"] == 0


def test_failed_recording_rolls_back_every_table(store):
    broken = make_decision()
    broken.plan.strike = "not-a-number"
    with pytest.raises(ValueError):
        store.record_signal(broken, 2)
    assert store.trades_today(DAY) == 0
    assert store.row_counts()["signals"] == 0
    assert store.row_counts()["signal_events"] == 0
    # The store remains usable after a rolled-back transaction.
    assert store.record_signal(make_decision(), 2)[0] is RecordOutcome.RECORDED


def test_concurrent_duplicate_processing_records_exactly_once(store):
    decision = make_decision()
    results: list[RecordOutcome] = []

    def worker():
        results.append(store.record_signal(decision, 5)[0])

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(RecordOutcome.RECORDED) == 1
    assert results.count(RecordOutcome.DUPLICATE) == 7
    assert store.trades_today(DAY) == 1


# ----------------------------------------------------------------- restart
def test_daily_limit_and_active_state_survive_a_restart(db_path):
    first = OperationalStore(db_path)
    first.record_signal(make_decision(key="a", instrument_key="I1", ask=90.0), 2)
    first.record_signal(make_decision(key="b", instrument_key="I2"), 2)
    first.close()

    second = OperationalStore(db_path)
    assert second.trades_today(DAY) == 2
    assert second.is_duplicate("a") and second.is_duplicate("b")
    assert second.active_entry_reference("I1") == 90.0
    outcome, _ = second.record_signal(make_decision(key="c", instrument_key="I3"), 2)
    assert outcome is RecordOutcome.LIMIT_REACHED
    assert second.record_signal(make_decision(key="a", instrument_key="I1"), 2)[0] is RecordOutcome.DUPLICATE
    second.close()


def test_risk_decisions_see_persisted_limit_after_restart(db_path):
    @dataclass(frozen=True)
    class Candidate:
        candidate_id: str = "cand-1"
        direction: str = "BULLISH"
        setup_type: str = "BREAKOUT_RETEST"
        entry_trigger: float = 26000.0
        invalidation_level: float = 25980.0
        exit_logic: str = "Exit below the level."
        expiry: object = None

        def is_expired_as_of(self, now):
            return False

    score = SimpleNamespace(normalized_score=85.0, band="STRONG",
                            coverage_percent=95.0, scoring_version="1.0",
                            coverage_sufficient=True, alert_eligible_by_score=True)
    chosen = ContractAssessment(
        instrument_key="NSE_FO|9", trading_symbol="NIFTY 26000 CE",
        option_type="CE", strike=26000.0, expiry=EXPIRY, lot_size=65, passed=True,
        quality=0.9, metrics={"ask": 100.0, "ltp": 99.5, "delta": 0.5},
    )
    selection = ContractSelection("cand-1", "BULLISH", "CE", chosen, (chosen,), ("ok",))
    settings = RiskSettings(max_daily_trades=1)

    def build_inputs(candidate_id="cand-1"):
        return RiskInputs(
            exchange_now=NOW, data_gate_allowed=True, data_gate_blocking={},
            segment_statuses={"NSE_FO": "NORMAL_OPEN"}, spot_ltp=26000.0,
            candidates=[Candidate(candidate_id=candidate_id)],
            scores={"CE": score}, selections={"CE": selection}, active_expiry=EXPIRY,
        )

    first = OperationalStore(db_path)
    state = SqliteSignalState(first, 1)
    decision = decide(build_inputs(), state, settings)
    assert decision.state == STATE_BUY_CE and state.record_signal(decision) is True
    assert state.record_signal(decision) is False
    first.close()

    restarted = OperationalStore(db_path)
    state = SqliteSignalState(restarted, 1)
    after = decide(build_inputs("cand-2"), state, settings)
    assert after.state == STATE_NO_TRADE
    assert any("daily trade limit reached: 1 of 1" in r for r in after.veto_reasons)
    replay = decide(build_inputs(), state, settings)
    assert replay.state == STATE_NO_TRADE
    restarted.close()


# ---------------------------------------------------------------- lifecycle
def test_close_signal_updates_status_event_and_active_reference(store):
    _, signal_id = store.record_signal(make_decision(), 2)
    assert store.close_signal("NSE_FO|1", NOW, reason="manual exit") == 1
    assert store.get_signal(signal_id)["status"] == "CLOSED"
    assert store.active_entry_reference("NSE_FO|1") is None
    events = store.signal_events(signal_id)
    assert [e["event_type"] for e in events] == ["CREATED", "CLOSED"]
    assert '"reason": "manual exit"' in events[1]["details_json"]
    assert store.close_signal("NSE_FO|1", NOW) == 0
    assert store.close_signal("never", NOW) == 0


def test_signal_event_details_are_restricted_to_operational_fields(store):
    _, signal_id = store.record_signal(make_decision(), 2)
    store.add_signal_event(signal_id, "NOTE", NOW, {"note": "reviewed", "attempt": 1})
    with pytest.raises(StoreError, match="not an approved operational field"):
        store.add_signal_event(signal_id, "BAD", NOW, {"ltp_history": 5})
    with pytest.raises(StoreError, match="short scalar"):
        store.add_signal_event(signal_id, "BAD", NOW, {"note": [1, 2, 3]})
    with pytest.raises(StoreError, match="short scalar"):
        store.add_signal_event(signal_id, "BAD", NOW, {"note": {"candles": []}})
    with pytest.raises(StoreError, match="unknown signal"):
        store.add_signal_event("SIG-NOPE", "NOTE", NOW, {})
    store.add_signal_event(signal_id, "LONG", NOW, {"note": "x" * 1000})
    longest = max(len(e["details_json"]) for e in store.signal_events(signal_id))
    assert longest < 400


# ------------------------------------------------------------ notifications
def test_notification_row_is_unique_and_delivery_never_regresses(store):
    _, signal_id = store.record_signal(make_decision(), 2)
    first = store.ensure_notification(signal_id, "telegram", "tg:" + signal_id)
    again = store.ensure_notification(signal_id, "telegram", "tg:" + signal_id)
    assert first["id"] == again["id"] and first["status"] == "PENDING"
    assert store.row_counts()["notification_events"] == 1

    failed = store.record_notification_attempt("tg:" + signal_id, False, NOW, "timeout")
    assert failed["status"] == "FAILED" and failed["attempt_count"] == 1
    delivered = store.record_notification_attempt("tg:" + signal_id, True, NOW)
    assert delivered["status"] == "DELIVERED" and delivered["attempt_count"] == 2
    assert delivered["delivered_at"] is not None and delivered["error_summary"] is None

    after = store.record_notification_attempt("tg:" + signal_id, False, NOW, "late failure")
    assert after["status"] == "DELIVERED" and after["attempt_count"] == 2
    assert store.pending_notifications() == []
    with pytest.raises(StoreError, match="unknown notification"):
        store.record_notification_attempt("missing", True, NOW)
    with pytest.raises(StoreError, match="unknown signal"):
        store.ensure_notification("SIG-NOPE", "telegram", "x")


def test_undelivered_notifications_are_recoverable_after_restart(db_path):
    first = OperationalStore(db_path)
    _, signal_id = first.record_signal(make_decision(), 2)
    first.ensure_notification(signal_id, "telegram", "tg-1")
    first.record_notification_attempt("tg-1", False, NOW, "network down")
    first.close()
    second = OperationalStore(db_path)
    pending = second.pending_notifications()
    assert len(pending) == 1
    assert pending[0]["status"] == "FAILED" and pending[0]["attempt_count"] == 1
    assert pending[0]["signal_id"] == signal_id
    second.close()


def test_secrets_are_redacted_from_stored_error_text(store):
    _, signal_id = store.record_signal(make_decision(), 2)
    store.ensure_notification(signal_id, "telegram", "tg-1")
    leaked = ("HTTPSConnectionPool(host='api.telegram.org'): Max retries for url: "
              "/bot123456789:AAFakeTokenValue_abc-123/sendMessage "
              "Authorization: Bearer abc.def-123 token=supersecret")
    row = store.record_notification_attempt("tg-1", False, NOW, leaked)
    text = row["error_summary"]
    assert "AAFakeTokenValue" not in text and "supersecret" not in text
    assert "abc.def-123" not in text
    assert "bot<redacted>" in text and len(text) <= 200
    assert clean_text("line1\nline2\t  spaced") == "line1 line2 spaced"


# --------------------------------------------------------- data-quality events
def test_data_quality_events_are_concise_validated_and_redacted(store):
    store.record_data_quality_event(NOW, "INDEX_STALE", "WARNING",
                                    "index stale for 20s", instrument_key="NSE_INDEX|Nifty 50")
    store.record_data_quality_event(NOW, "FEED_CONNECTED", "INFO", "x" * 1000)
    with pytest.raises(StoreError, match="severity"):
        store.record_data_quality_event(NOW, "X", "FATAL", "bad severity")
    events = store.data_quality_events()
    assert [e["event_type"] for e in events] == ["FEED_CONNECTED", "INDEX_STALE"]
    assert events[0]["instrument_key"] is None
    assert len(events[0]["summary"]) <= 300
    assert events[1]["instrument_key"] == "NSE_INDEX|Nifty 50"


# --------------------------------------------------------------- retention
def test_cleanup_prunes_old_operational_rows_but_keeps_active_signals(store):
    old = NOW - dt.timedelta(days=60)
    very_old = NOW - dt.timedelta(days=400)
    store.record_data_quality_event(old, "OLD", "INFO", "old event")
    store.record_data_quality_event(NOW, "NEW", "INFO", "fresh event")

    _, old_closed = store.record_signal(
        make_decision(key="old-closed", instrument_key="I1", day=very_old.date(), now=very_old), 5)
    store.ensure_notification(old_closed, "telegram", "n-old")
    store.record_notification_attempt("n-old", True, very_old)
    store.close_signal("I1", very_old, "done")

    _, old_active = store.record_signal(
        make_decision(key="old-active", instrument_key="I2", day=very_old.date(), now=very_old), 5)
    _, recent = store.record_signal(make_decision(key="recent", instrument_key="I3"), 5)

    removed = store.cleanup(NOW, event_retention_days=30, signal_retention_days=365)
    assert removed["data_quality_events"] == 1
    assert removed["signals"] == 1 and removed["notification_events"] == 1
    assert removed["signal_events"] >= 1 and removed["daily_state"] == 1

    assert store.get_signal(old_closed) is None
    assert store.signal_events(old_closed) == []  # cascade
    assert store.get_signal(old_active) is not None  # active signals survive
    assert store.get_signal(recent) is not None
    assert [e["event_type"] for e in store.data_quality_events()] == ["NEW"]
    assert store.trades_today(DAY) == 1  # current-day counter untouched


def test_cleanup_rejects_invalid_retention(store):
    with pytest.raises(StoreError):
        store.cleanup(NOW, 0, 365)
    with pytest.raises(StoreError):
        store.cleanup(NOW, 30, 10)


def test_inspection_helpers_report_sizes(db_path):
    on_disk = OperationalStore(db_path)
    assert on_disk.size_bytes() and on_disk.size_bytes() > 0
    counts = on_disk.row_counts()
    assert set(counts) == {"signals", "signal_events", "notification_events",
                           "opportunity_metrics", "opportunity_context",
                           "opportunity_excursions", "vx_signals", "manual_executions",
                           "daily_state", "data_quality_events", "opportunities",
                           "m1_setups", "m1_cooldowns", "m1_engine_state"}
    on_disk.close()
    assert OperationalStore(":memory:").size_bytes() is None
