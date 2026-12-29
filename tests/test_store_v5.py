"""Schema v5: additive migration, strategy context, re-entry structure and excursions."""
from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from data.operational_store import (
    _SCHEMA_V1,
    _SCHEMA_V2,
    _SCHEMA_V3,
    _SCHEMA_V4,
    OperationalStore,
    OpportunityDraft,
    StoreError,
    signal_id_for,
)
from notifications.message_formatter import build_alert_view, format_alert
from test_active_opportunity_lock import variant
from test_opportunities import SIGNAL_TIME


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


def draft(bundle, decision=None, context=None, seed=None, entry=None):
    decision = decision or bundle.decision
    text = format_alert(build_alert_view(
        signal_id_for(decision.idempotency_key), decision, bundle.regime_label,
        bundle.candidate, bundle.score, bundle.assessment, bundle.spot, 1))
    return OpportunityDraft(
        "TRENDING_BULLISH",
        {"normalized_score": 81.0, "coverage_percent": 90.0, "version": "2.0",
         "components": {}, "unavailable": []},
        text, entry_metrics=entry, context=context, excursion_seed=seed,
    )


def test_v4_database_migrates_to_v5_without_losing_anything(tmp_path):
    path = str(tmp_path / "v4.sqlite3")
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode = WAL")
    raw.execute("PRAGMA foreign_keys = ON")
    for statement in _SCHEMA_V1 + _SCHEMA_V2 + _SCHEMA_V3 + _SCHEMA_V4:
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 4")
    raw.execute(
        "INSERT INTO signals VALUES ('SIG-OLD','k-old','2026-12-16T10:00:00+05:30','2026-12-16',"
        "'BULLISH','BREAKOUT_RETEST','NSE_FO|9','NIFTY 25000 CE','2026-12-17',25000,'CE',"
        "88.9,'STRONG',90,100,25900,'exit','CLOSED')")
    raw.execute(
        "INSERT INTO opportunities (opportunity_id, signal_timestamp, trading_date, direction, "
        "trading_symbol, instrument_key, strike, expiry, entry_reference, target_price, "
        "stop_loss_price, opportunity_score, score_breakdown_json, market_regime, setup_type, "
        "status, outcome_at, observed_premium, outcome_detail) VALUES "
        "('SIG-OLD','2026-12-16T10:00:00+05:30','2026-12-16','BUY_CE','NIFTY 25000 CE','NSE_FO|9',"
        "25000,'2026-12-17',100,120,90,88.9,'{}','TRENDING_BULLISH','BREAKOUT_RETEST',"
        "'STOP_LOSS_HIT','2026-12-16T10:20:00+05:30',89.5,'old outcome')")
    raw.commit()

    migrated = OperationalStore(path)
    try:
        assert migrated.schema_version() == 7  # v4 -> v5 -> v6 -> v7 (VX and M1 tables are additive)
        assert {"opportunity_context", "opportunity_excursions"} <= set(migrated.table_names())
        old = migrated.get_opportunity("SIG-OLD")
        assert old["status"] == "STOP_LOSS_HIT" and old["opportunity_score"] == 88.9
        assert old["observed_premium"] == 89.5 and old["outcome_detail"] == "old outcome"
        assert old["exit_reason"] is None and old["exit_price_basis"] is None
        assert old["scoring_version"] is None          # old scores stay distinguishable
        assert migrated.get_opportunity_context("SIG-OLD") is None
        assert migrated.get_signal("SIG-OLD")["option_symbol"] == "NIFTY 25000 CE"
    finally:
        migrated.close()
    backup = sqlite3.connect(f"{path}.bak-v4")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 4
    assert backup.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0] == 1
    backup.close()
    raw.close()


def test_new_opportunities_carry_the_scoring_version(bundle, store):
    decision = bundle.decision
    _, signal_id = store.record_signal(
        dataclasses_replace(decision, score_summary={**decision.score_summary, "scoring_version": "2.0"}),
        5, draft(bundle))
    assert store.get_opportunity(signal_id)["scoring_version"] == "2.0"


def dataclasses_replace(obj, **kw):
    import dataclasses
    return dataclasses.replace(obj, **kw)


CONTEXT = {
    "scoring_version": "2.0", "signal_quality": 81.0, "data_confidence": 90.0,
    "entry_spot": 26000.0, "entry_atr": 12.5, "exit_invalidation_level": 25980.0,
    "exit_reference_level": 25990.0, "breakout_at": "2026-12-14T10:24:00+05:30",
    "previous_close": 25900.0, "previous_high": 25980.0, "previous_low": 25820.0,
    "open_price": 25940.0, "gap_points": 40.0, "gap_percent": 0.1544,
    "opening_range_high": 25985.0, "opening_range_low": 25930.0,
    "higher_timeframe_regime": "5m:BULLISH|15m:NEUTRAL", "mtf_alignment": "PARTIAL",
    "setup_class": "CONTINUATION", "leg_maturity": "DEVELOPING", "leg_pace": "STEADY",
    "leg_duration_minutes": 14.0, "leg_candle_count": 14, "exhaustion_flag": False,
    "room_points": 48.0, "room_ratio": 2.4, "room_level_price": 26048.0, "room_open": False,
    "required_underlying_move": 40.0, "required_move_basis": "delta",
    "breakout_class": "CLEAN_BREAKOUT_RETEST", "breakout_body_atr": 0.9,
    "days_to_expiry": 3, "option_bid": 99.0, "option_ask": 100.0,
    "option_spread_percent": 1.0, "option_quote_age_seconds": 0.8,
    "option_bid_qty": 500, "option_ask_qty": 450, "option_volume": 5000,
    "option_oi": 20000.0, "option_delta": 0.5, "option_gamma": 0.004, "option_iv": 0.17,
    "diagnostics_json": '{"room":"ok"}',
}


def test_context_and_excursion_baseline_round_trip(bundle, store):
    _, signal_id = store.record_signal(
        bundle.decision, 5,
        draft(bundle, context=CONTEXT, seed={"entry_underlying": 26000.0, "entry_premium": 100.0}))
    saved = store.get_opportunity_context(signal_id)
    for key, value in CONTEXT.items():
        assert saved[key] == (int(value) if isinstance(value, bool) else value), key
    assert saved["new_structure_formed"] is None        # first opportunity of the day
    baseline = store.get_excursions(signal_id)
    assert baseline["entry_underlying"] == 26000.0 and baseline["entry_premium"] == 100.0
    assert baseline["observations"] == 0 and baseline["underlying_mfe"] is None


def test_unknown_context_columns_are_rejected_and_nothing_is_recorded(bundle, store):
    with pytest.raises(StoreError, match="unknown metrics column"):
        store.record_signal(bundle.decision, 5, draft(bundle, context={"tick_price": 1.0}))
    assert store.row_counts()["signals"] == 0 and store.row_counts()["opportunities"] == 0


def test_oversized_diagnostics_are_dropped_not_truncated(bundle, store):
    context = {**CONTEXT, "diagnostics_json": "x" * 5000}
    _, signal_id = store.record_signal(bundle.decision, 5, draft(bundle, context=context))
    assert store.get_opportunity_context(signal_id)["diagnostics_json"] is None


def test_new_structure_is_flagged_by_when_the_breakout_closed(bundle, store):
    first = variant(bundle, 1)
    _, first_id = store.record_signal(first, 5, draft(bundle, first, {"breakout_at": "2026-12-14T10:24:00+05:30"}))
    store.finalize_opportunity(first_id, "STOP_LOSS_HIT", SIGNAL_TIME + dt.timedelta(minutes=2), 90.0, "x")
    later = dataclasses_replace(variant(bundle, 2), decided_at=SIGNAL_TIME + dt.timedelta(minutes=30))
    # Same breakout as the first alert used: the earlier structure, not a new one.
    _, same = store.record_signal(later, 5, draft(bundle, later, {"breakout_at": "2026-12-14T10:24:00+05:30"}))
    assert store.get_opportunity_context(same)["new_structure_formed"] == 0
    store.finalize_opportunity(same, "STOP_LOSS_HIT", SIGNAL_TIME + dt.timedelta(minutes=33), 90.0, "x")
    latest = dataclasses_replace(variant(bundle, 3), decided_at=SIGNAL_TIME + dt.timedelta(minutes=60))
    _, fresh = store.record_signal(latest, 5, draft(bundle, latest, {"breakout_at": "2026-12-14T11:20:00+05:30"}))
    assert store.get_opportunity_context(fresh)["new_structure_formed"] == 1


def test_excursion_updates_validate_and_overwrite(bundle, store):
    _, signal_id = store.record_signal(bundle.decision, 5, draft(bundle, seed={"entry_underlying": 26000.0}))
    assert store.update_excursions(signal_id, SIGNAL_TIME, {"underlying_mfe": 12.0, "observations": 4})
    assert store.update_excursions(signal_id, SIGNAL_TIME, {"underlying_mfe": 18.0})
    row = store.get_excursions(signal_id)
    assert row["underlying_mfe"] == 18.0 and row["observations"] == 4
    assert store.update_excursions("missing", SIGNAL_TIME, {"underlying_mfe": 1.0}) is False
    with pytest.raises(StoreError):
        store.update_excursions(signal_id, SIGNAL_TIME, {"underlying_mfe": float("inf")})
    with pytest.raises(StoreError):
        store.update_excursions(signal_id, SIGNAL_TIME, {"made_up": 1})


def test_terminal_status_and_alert_terms_remain_immutable(bundle, store):
    _, signal_id = store.record_signal(bundle.decision, 5, draft(bundle, context=CONTEXT))
    assert store.finalize_opportunity(
        signal_id, "TARGET_HIT", SIGNAL_TIME + dt.timedelta(minutes=2), 120.5, "t",
        exit_reason="TARGET_PREMIUM", exit_price_basis="BID",
        excursions={"underlying_mfe": 30.0, "premium_mfe": 20.5, "observations": 9})
    row = store.get_opportunity(signal_id)
    assert row["exit_reason"] == "TARGET_PREMIUM" and row["exit_price_basis"] == "BID"
    assert store.get_excursions(signal_id)["premium_mfe"] == 20.5
    assert store.finalize_opportunity(signal_id, "STOP_LOSS_HIT", SIGNAL_TIME, 1.0, "again") is False
    raw = store._conn
    with pytest.raises(sqlite3.DatabaseError):
        raw.execute("UPDATE opportunities SET exit_reason = 'X' WHERE opportunity_id = ?", (signal_id,))
    with pytest.raises(sqlite3.DatabaseError):
        raw.execute("UPDATE opportunities SET target_price = 999 WHERE opportunity_id = ?", (signal_id,))


def test_cascade_removes_context_and_excursions_with_the_opportunity(bundle, store):
    _, signal_id = store.record_signal(
        bundle.decision, 5, draft(bundle, context=CONTEXT, seed={"entry_underlying": 26000.0}))
    store._conn.execute("DELETE FROM signals WHERE id = ?", (signal_id,))
    assert store.get_opportunity_context(signal_id) is None and store.get_excursions(signal_id) is None
