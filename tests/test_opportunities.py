"""Opportunity persistence, monitoring and restart-recovery tests (Phase 11)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3
import threading
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import main as app_main
from data.operational_store import (
    _SCHEMA_V1,
    OperationalStore,
    OpportunityDraft,
    RecordOutcome,
    StoreError,
    signal_id_for,
)
from notifications.message_formatter import build_alert_view, format_alert
from signals.opportunity_monitor import (
    MonitorSettings,
    OpportunityMonitor,
    PriceObservation,
    classify_price,
    monitor_settings_from_config,
    observation_is_usable,
)
from signals.signal_manager import SqliteSignalState

ZONE = ZoneInfo("Asia/Kolkata")
SIGNAL_TIME = dt.datetime(2026, 12, 14, 10, 30, 5, tzinfo=ZONE)
KEY = "NSE_FO|52814"


def ms(moment: dt.datetime) -> int:
    return int(moment.timestamp() * 1000)


def draft_for(bundle) -> OpportunityDraft:
    signal_id = signal_id_for(bundle.decision.idempotency_key)
    text = format_alert(build_alert_view(
        signal_id, bundle.decision, bundle.regime_label, bundle.candidate,
        bundle.score, bundle.assessment, bundle.spot, 1))
    return OpportunityDraft(
        "TRENDING_BULLISH",
        {"normalized_score": 81.0, "coverage_percent": 90.0, "version": "2.0",
         "components": {"momentum": [8.0, 10.0, True]}, "unavailable": ["participation_oi_volume"]},
        text,
    )


def record(bundle, store, max_daily=2):
    outcome, signal_id = store.record_signal(bundle.decision, max_daily, draft_for(bundle))
    assert outcome is RecordOutcome.RECORDED
    return signal_id


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


# ------------------------------------------------------- persistence (B)
def test_reported_opportunity_is_saved_active_with_all_required_fields(bundle, store):
    signal_id = record(bundle, store)
    row = store.get_opportunity(signal_id)
    assert row["opportunity_id"] == signal_id == signal_id_for(bundle.decision.idempotency_key)
    assert row["status"] == "ACTIVE"
    assert row["direction"] == "BUY_CE"
    assert row["trading_symbol"] == "NIFTY 26000 CE 17 DEC 26"
    assert row["instrument_key"] == KEY and row["strike"] == 26000.0
    assert row["expiry"] == "2026-12-17"
    assert row["entry_reference"] == 100.0
    assert row["target_price"] == pytest.approx(120.0)
    assert row["stop_loss_price"] == pytest.approx(90.0)
    assert row["opportunity_score"] == 81.0 and row["market_regime"] == "TRENDING_BULLISH"
    assert row["setup_type"] == "BREAKOUT_RETEST"
    assert row["signal_timestamp"].startswith("2026-12-14T10:30:05")
    assert '"momentum":[8.0,10.0,true]' in row["score_breakdown_json"]
    assert row["outcome_at"] is None and row["observed_premium"] is None
    # The Telegram alert row is created in the same transaction.
    notification = store.get_notification(f"alert:{signal_id}")
    assert notification["status"] == "PENDING"
    assert notification["message_text"].startswith("NIFTY SIGNAL ENGINE")
    assert store.opportunity_counts() == {
        "total": 1, "active": 1, "target_hit": 0, "stop_loss_hit": 0,
        "closed_by_time": 0, "manual_review": 0}


def test_duplicate_processing_creates_no_second_opportunity_or_alert(bundle, store):
    record(bundle, store)
    for _ in range(3):
        outcome, _ = store.record_signal(bundle.decision, 2, draft_for(bundle))
        assert outcome is RecordOutcome.DUPLICATE
    assert store.opportunity_counts()["total"] == 1
    assert store.row_counts()["notification_events"] == 1


def test_limit_reached_signal_creates_no_opportunity(bundle, store):
    record(bundle, store, max_daily=1)
    other = dataclasses.replace(bundle.decision, idempotency_key="2026-12-14:other:K2")
    outcome, _ = store.record_signal(other, 1, draft_for(bundle))
    assert outcome is RecordOutcome.LIMIT_REACHED
    assert store.opportunity_counts()["total"] == 1


def test_rejected_or_invalid_opportunities_are_never_saved(bundle, store):
    broken_plan = dataclasses.replace(bundle.decision.plan, target_premium=95.0)
    broken = dataclasses.replace(bundle.decision, plan=broken_plan)
    with pytest.raises(StoreError, match="could not record signal"):
        store.record_signal(broken, 2, draft_for(bundle))  # target <= entry
    for bad in (
        OpportunityDraft("", {"a": 1}, "text"),
        OpportunityDraft("R", {"blob": "x" * 5000}, "text"),
        OpportunityDraft("R", {"a": 1}, "  "),
    ):
        with pytest.raises(StoreError):
            store.record_signal(bundle.decision, 2, bad)
    assert store.opportunity_counts()["total"] == 0
    assert store.row_counts()["signals"] == 0 and store.trades_today(SIGNAL_TIME.date()) == 0
    non_actionable = dataclasses.replace(bundle.decision, state="NO_TRADE")
    with pytest.raises(StoreError):
        store.record_signal(non_actionable, 2, draft_for(bundle))


def test_original_terms_cannot_be_modified_after_the_alert(bundle, store):
    signal_id = record(bundle, store)
    for column, value in (
        ("entry_reference", 101.0), ("target_price", 130.0),
        ("stop_loss_price", 80.0), ("signal_timestamp", "2026-12-14T12:00:00+05:30"),
        ("trading_symbol", "OTHER"), ("instrument_key", "NSE_FO|1"),
        ("strike", 1.0), ("expiry", "2030-01-01"), ("direction", "BUY_PE"),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            store._conn.execute(
                f"UPDATE opportunities SET {column} = ? WHERE opportunity_id = ?",
                (value, signal_id))
    row = store.get_opportunity(signal_id)
    assert (row["entry_reference"], row["target_price"]) == (100.0, pytest.approx(120.0))


def test_terminal_status_can_never_be_overwritten(bundle, store):
    signal_id = record(bundle, store)
    assert store.finalize_opportunity(signal_id, "TARGET_HIT", SIGNAL_TIME, 121.0, "hit")
    for status in ("STOP_LOSS_HIT", "ACTIVE", "CLOSED_BY_TIME"):
        with pytest.raises(sqlite3.IntegrityError, match="terminal"):
            store._conn.execute(
                "UPDATE opportunities SET status = ?, outcome_at = ? WHERE opportunity_id = ?",
                (status, SIGNAL_TIME.isoformat(), signal_id))
    with pytest.raises(sqlite3.IntegrityError, match="terminal"):
        store._conn.execute(
            "UPDATE opportunities SET observed_premium = 1 WHERE opportunity_id = ?",
            (signal_id,))
    assert store.get_opportunity(signal_id)["status"] == "TARGET_HIT"
    assert store.finalize_opportunity(signal_id, "STOP_LOSS_HIT", SIGNAL_TIME, 80.0, "x") is False
    assert store.get_opportunity(signal_id)["observed_premium"] == 121.0


# ------------------------------------------------------ finalization (C/D)
def test_finalize_sets_outcome_closes_signal_and_queues_one_notification(bundle, store):
    signal_id = record(bundle, store)
    outcome_time = SIGNAL_TIME + dt.timedelta(minutes=20)
    assert store.finalize_opportunity(
        signal_id, "TARGET_HIT", outcome_time, 121.5, "TARGET_HIT at first observed LTP",
        "outcome message text") is True
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["observed_premium"] == 121.5
    assert row["outcome_at"] == outcome_time.isoformat()
    assert store.get_signal(signal_id)["status"] == "CLOSED"
    assert store.active_entry_reference(KEY) is None  # contract slot released
    note = store.get_notification(f"outcome:{signal_id}:TARGET_HIT")
    assert note["status"] == "PENDING" and note["message_text"] == "outcome message text"
    events = [e["event_type"] for e in store.signal_events(signal_id)]
    assert events == ["CREATED", "OUTCOME"]
    # Repeating finalization changes nothing and adds no second notification.
    assert store.finalize_opportunity(
        signal_id, "TARGET_HIT", outcome_time, 130.0, "again", "second text") is False
    assert store.row_counts()["notification_events"] == 2
    assert store.get_opportunity(signal_id)["observed_premium"] == 121.5


def test_closed_by_time_and_manual_review_send_no_notification(bundle, store):
    signal_id = record(bundle, store)
    assert store.finalize_opportunity(signal_id, "CLOSED_BY_TIME", SIGNAL_TIME, None, "cutoff")
    assert store.get_opportunity(signal_id)["observed_premium"] is None
    assert store.row_counts()["notification_events"] == 1  # only the entry alert
    with pytest.raises(StoreError, match="not a terminal"):
        store.finalize_opportunity(signal_id, "ACTIVE", SIGNAL_TIME, None, "x")
    assert store.finalize_opportunity("SIG-UNKNOWN", "TARGET_HIT", SIGNAL_TIME, 1.0, "x") is False


def test_concurrent_finalization_updates_exactly_once(bundle, store):
    signal_id = record(bundle, store)
    results: list[bool] = []

    def worker():
        results.append(store.finalize_opportunity(
            signal_id, "TARGET_HIT", SIGNAL_TIME, 121.0, "hit", "msg"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1 and results.count(False) == 7
    assert store.row_counts()["notification_events"] == 2


def test_status_report_counts_each_terminal_state(bundle, store):
    base = bundle.decision
    ids = []
    for index, status in enumerate(
        # The still-active one comes last: only one opportunity may be open at a time.
        ("TARGET_HIT", "STOP_LOSS_HIT", "CLOSED_BY_TIME", "MANUAL_REVIEW", None)
    ):
        decision = dataclasses.replace(base, idempotency_key=f"2026-12-14:c{index}:K{index}")
        outcome, signal_id = store.record_signal(decision, 10, draft_for(bundle))
        assert outcome is RecordOutcome.RECORDED
        if status:
            store.finalize_opportunity(signal_id, status, SIGNAL_TIME, 100.0, "d")
        ids.append(signal_id)
    assert store.opportunity_counts() == {
        "total": 5, "active": 1, "target_hit": 1, "stop_loss_hit": 1,
        "closed_by_time": 1, "manual_review": 1}
    assert [r["opportunity_id"] for r in store.active_opportunities()] == [ids[4]]
    assert len(store.list_opportunities(status="TARGET_HIT")) == 1
    assert len(store.list_opportunities(limit=3)) == 3


def test_abandon_notification_never_touches_delivered_rows(bundle, store):
    signal_id = record(bundle, store)
    key = f"alert:{signal_id}"
    store.record_notification_attempt(key, True, SIGNAL_TIME)
    assert store.abandon_notification(key, "late", SIGNAL_TIME) is False
    assert store.get_notification(key)["status"] == "DELIVERED"
    assert store.notification_counts()["DELIVERED"] == 1


# ------------------------------------------------------------- migration
def test_v1_database_migrates_to_current_with_backup_and_preserved_rows(tmp_path):
    path = str(tmp_path / "legacy.sqlite3")
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode = WAL")
    raw.execute("PRAGMA foreign_keys = ON")
    for statement in _SCHEMA_V1:
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 1")
    raw.execute(
        "INSERT INTO signals VALUES ('SIG-OLD','k-old','2026-12-01T10:00:00+05:30',"
        "'2026-12-01','BULLISH','BREAKOUT_RETEST','NSE_FO|9','NIFTY 25000 CE',"
        "'2026-12-03',25000,'CE',80,'STRONG',90,100,25900,'exit','CLOSED')")
    raw.execute(
        "INSERT INTO notification_events (signal_id, channel, idempotency_key, status, "
        "attempt_count, delivered_at) VALUES ('SIG-OLD','telegram','tg-old','DELIVERED',"
        "1,'2026-12-01T10:00:09+05:30')")
    raw.commit()  # data may still live only in the WAL while this stays open

    migrated = OperationalStore(path)
    assert migrated.schema_version() == 5
    assert "opportunities" in migrated.table_names()
    old = migrated.get_notification("tg-old")
    assert old["status"] == "DELIVERED" and old["message_text"] is None
    assert migrated.get_signal("SIG-OLD")["option_symbol"] == "NIFTY 25000 CE"
    assert migrated.row_counts()["opportunities"] == 0
    migrated.close()

    backup = sqlite3.connect(f"{path}.bak-v1")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
    assert backup.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1  # WAL folded in
    backup.close()
    raw.close()


# --------------------------------------------------------------- monitoring
class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += dt.timedelta(**kwargs)


def make_monitor(store, clock, segment="NORMAL_OPEN", **settings):
    params = dict(close_time="15:30", max_price_age_seconds=30.0,
                  max_quote_age_seconds=15.0, timezone="Asia/Kolkata")
    params.update(settings)
    state = {"segment": segment}
    monitor = OpportunityMonitor(
        store, MonitorSettings(**params), clock, segment_provider=lambda: state["segment"])
    monitor.refresh()
    return monitor, state


def tick(monitor, clock, ltp, key=KEY, age=1.0):
    """Deliver one accepted tick whose exchange time is `age` seconds old."""
    monitor.on_quote(key, {"ltp": ltp, "exchange_ts_ms": ms(clock.now - dt.timedelta(seconds=age))})


def setup_active(bundle, store, advance_seconds=60):
    signal_id = record(bundle, store)
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=advance_seconds))
    monitor, state = make_monitor(store, clock)
    return signal_id, clock, monitor, state


def test_target_hit_uses_option_premium_and_queues_outcome_message(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    tick(monitor, clock, 119.9)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    tick(monitor, clock, 120.0)  # reaches the target exactly
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["observed_premium"] == 120.0
    expected_exchange_time = (clock.now - dt.timedelta(seconds=1)).isoformat()
    assert row["outcome_at"] == expected_exchange_time
    text = store.get_notification(f"outcome:{signal_id}:TARGET_HIT")["message_text"]
    assert "Status: TARGET HIT" in text and "Observed Premium: 120.00 (LTP)" in text
    assert f"Opportunity ID: {signal_id}" in text and "Entry Reference: 100.00" in text
    assert monitor.active_count() == 0


def test_stop_loss_hit_at_or_below_the_stop(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    tick(monitor, clock, 90.1)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    tick(monitor, clock, 90.0)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "STOP_LOSS_HIT" and row["observed_premium"] == 90.0
    assert "Stop-Loss: 90.00" in store.get_notification(
        f"outcome:{signal_id}:STOP_LOSS_HIT")["message_text"]


def test_gap_through_threshold_records_the_first_observed_premium(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    tick(monitor, clock, 141.35)  # gapped far above the 120 target
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["observed_premium"] == 141.35
    assert "141.35" in store.get_notification(
        f"outcome:{signal_id}:TARGET_HIT")["message_text"]
    assert "first observed LTP 141.35" in row["outcome_detail"]


def test_first_trigger_wins_and_later_ticks_cannot_change_the_outcome(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    tick(monitor, clock, 125.0)
    tick(monitor, clock, 85.0)  # would be a stop-loss, but the outcome is final
    tick(monitor, clock, 130.0)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["observed_premium"] == 125.0
    assert store.notification_counts()["PENDING"] == 2  # alert + ONE outcome
    assert monitor.stats["finalized"] == 1


def test_nifty_spot_and_other_contracts_never_trigger_outcomes(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    tick(monitor, clock, 26500.0, key="NSE_INDEX|Nifty 50")  # spot-sized value
    tick(monitor, clock, 500.0, key="NSE_FO|OTHER")
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    monitor.on_quote(KEY, {"volume_today": 5000})  # no LTP in the update
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"


def test_stale_future_pre_alert_and_unusable_observations_never_trigger(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    tick(monitor, clock, 500.0, age=45.0)           # older than 30s: stale
    tick(monitor, clock, 500.0, age=-60.0)          # exchange time in the future
    monitor.on_quote(KEY, {"ltp": 500.0, "exchange_ts_ms": ms(SIGNAL_TIME - dt.timedelta(seconds=1))})
    monitor.on_quote(KEY, {"ltp": 500.0, "exchange_ts_ms": ms(SIGNAL_TIME)})  # not AFTER the alert
    monitor.on_quote(KEY, {"ltp": 500.0, "exchange_ts_ms": None})
    monitor.on_quote(KEY, {"ltp": None, "exchange_ts_ms": ms(clock.now)})
    monitor.on_quote(KEY, {"ltp": 0.0, "exchange_ts_ms": ms(clock.now)})
    monitor.on_quote(KEY, {"ltp": float("nan"), "exchange_ts_ms": ms(clock.now)})
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    assert monitor.stats["observations_ignored"] >= 6


def test_prices_timestamped_before_the_alert_never_trigger_even_if_recent(bundle, store):
    """Isolates the 'after the alert' rule: these ticks are fresh by age."""
    signal_id = record(bundle, store)
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=10))
    monitor, _ = make_monitor(store, clock)
    for offset in (-5, -1, 0):  # 5s before, 1s before and exactly at the alert
        monitor.on_quote(KEY, {"ltp": 500.0,
                               "exchange_ts_ms": ms(SIGNAL_TIME + dt.timedelta(seconds=offset))})
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    assert monitor.stats["observations_ignored"] == 3
    monitor.on_quote(KEY, {"ltp": 500.0,
                           "exchange_ts_ms": ms(SIGNAL_TIME + dt.timedelta(seconds=1))})
    assert store.get_opportunity(signal_id)["status"] == "TARGET_HIT"  # first valid tick


def test_closed_segment_pauses_monitoring_without_changing_status(bundle, store):
    signal_id, clock, monitor, state = setup_active(bundle, store)
    state["segment"] = "NORMAL_CLOSE"
    tick(monitor, clock, 500.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    state["segment"] = None  # unknown market state is also treated as paused
    tick(monitor, clock, 500.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    state["segment"] = "NORMAL_OPEN"  # market data valid again -> monitoring resumes
    tick(monitor, clock, 500.0)
    assert store.get_opportunity(signal_id)["status"] == "TARGET_HIT"


def quote(ltp, clock, age=1.0):
    return SimpleNamespace(ltp=ltp, exchange_ts_ms=ms(clock.now - dt.timedelta(seconds=age)))


def test_sweep_pauses_while_feed_is_disconnected_then_resumes(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    fresh = quote(500.0, clock)
    summary = monitor.sweep(clock.now, feed_connected=False,
                            quote_lookup=lambda k: fresh, age_lookup=lambda k: 1.0)
    assert summary["paused"] is True
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    summary = monitor.sweep(clock.now, feed_connected=True,
                            quote_lookup=lambda k: fresh, age_lookup=lambda k: 1.0)
    assert summary["paused"] is False
    assert store.get_opportunity(signal_id)["status"] == "TARGET_HIT"


def test_sweep_ignores_quotes_that_were_received_long_ago(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    monitor.sweep(clock.now, True, lambda k: quote(500.0, clock), lambda k: 120.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    monitor.sweep(clock.now, True, lambda k: quote(500.0, clock, age=90.0), lambda k: 1.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"


def test_end_of_day_cutoff_closes_remaining_active_opportunities(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    clock.now = dt.datetime(2026, 12, 14, 15, 29, 59, tzinfo=ZONE)
    monitor.sweep(clock.now, True, lambda k: None, lambda k: None)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    clock.now = dt.datetime(2026, 12, 14, 15, 30, 1, tzinfo=ZONE)
    summary = monitor.sweep(clock.now, False, lambda k: None, lambda k: None)
    row = store.get_opportunity(signal_id)
    assert summary["closed_by_time"] == 1 and row["status"] == "CLOSED_BY_TIME"
    assert row["outcome_at"] == dt.datetime(2026, 12, 14, 15, 30, tzinfo=ZONE).isoformat()
    assert store.row_counts()["notification_events"] == 1  # no outcome message


def test_time_closure_records_a_fresh_last_premium_when_available(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    clock.now = dt.datetime(2026, 12, 14, 15, 30, 2, tzinfo=ZONE)
    monitor.sweep(clock.now, True, lambda k: quote(104.5, clock), lambda k: 1.0)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "CLOSED_BY_TIME" and row["observed_premium"] == 104.5


def test_previous_day_opportunities_are_closed_on_startup(bundle, store):
    signal_id = record(bundle, store)
    next_morning = Clock(dt.datetime(2026, 12, 15, 9, 0, tzinfo=ZONE))
    monitor, _ = make_monitor(store, next_morning)
    monitor.sweep(next_morning.now, False, lambda k: None, lambda k: None)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "CLOSED_BY_TIME"
    assert row["outcome_at"] == dt.datetime(2026, 12, 14, 15, 30, tzinfo=ZONE).isoformat()
    assert monitor.active_count() == 0


def test_both_levels_crossed_with_unknown_order_flags_manual_review(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    both = PriceObservation(KEY, 105.0, ms(clock.now - dt.timedelta(seconds=1)), 0.0,
                            interval_high=125.0, interval_low=85.0)
    assert classify_price(120.0, 90.0, both) == "MANUAL_REVIEW"
    monitor._evaluate(store.get_opportunity(signal_id), both, clock.now)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "MANUAL_REVIEW"
    assert "sequence cannot be established" in row["outcome_detail"]
    assert store.row_counts()["notification_events"] == 1  # flagged, not guessed/sent


def test_classification_and_usability_rules_are_pure_and_consistent():
    observation = lambda ltp, **kw: PriceObservation(KEY, ltp, 1, 0.0, **kw)
    assert classify_price(120, 90, observation(120.0)) == "TARGET_HIT"
    assert classify_price(120, 90, observation(90.0)) == "STOP_LOSS_HIT"
    assert classify_price(120, 90, observation(100.0)) is None
    assert classify_price(120, 90, observation(None)) is None
    assert classify_price(120, 90, observation(100.0, interval_high=125.0, interval_low=95.0)) is None
    stale = PriceObservation(KEY, 100.0, ms(SIGNAL_TIME) + 1000, None)
    settings = MonitorSettings()
    ok, reason = observation_is_usable(
        {"signal_timestamp": SIGNAL_TIME.isoformat()}, stale, SIGNAL_TIME + dt.timedelta(seconds=2), settings)
    assert ok is False and "not recently received" in reason


def test_monitor_survives_internal_errors(bundle, store):
    signal_id, clock, monitor, _ = setup_active(bundle, store)
    store.close()  # every store call now fails
    tick(monitor, clock, 500.0)
    assert monitor.stats["errors"] >= 1  # swallowed, never raised into the feed thread


def test_monitor_settings_validation_and_config_bridge():
    for bad in (dict(max_price_age_seconds=0), dict(max_quote_age_seconds=0),
                dict(close_time="25:00")):
        with pytest.raises(ValueError):
            MonitorSettings(**bad).validate()
    from config import load_config

    config = load_config(env={"UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t",
                              "TELEGRAM_CHAT_ID": "c"})
    bridged = monitor_settings_from_config(config)
    assert (bridged.close_time, bridged.max_price_age_seconds) == ("15:30", 30.0)
    assert bridged.max_quote_age_seconds == config.feed.stale_after_seconds


# --------------------------------------------------------- restart recovery (E)
def test_active_monitoring_resumes_after_restart_with_original_terms(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    first = OperationalStore(path)
    signal_id = record(bundle, first)
    original = first.get_opportunity(signal_id)
    first.close()

    restarted = OperationalStore(path)
    clock = Clock(SIGNAL_TIME + dt.timedelta(minutes=5))
    monitor, _ = make_monitor(restarted, clock)
    assert monitor.refresh() == 1 and monitor.active_instrument_keys() == {KEY}
    assert restarted.get_opportunity(signal_id) == original  # nothing reset
    # The same signal reprocessed after the restart creates no duplicate.
    outcome, _ = restarted.record_signal(bundle.decision, 2, draft_for(bundle))
    assert outcome is RecordOutcome.DUPLICATE
    assert restarted.opportunity_counts()["total"] == 1
    tick(monitor, clock, 121.0)
    assert restarted.get_opportunity(signal_id)["status"] == "TARGET_HIT"
    restarted.close()

    again = OperationalStore(path)
    monitor_again, _ = make_monitor(again, clock)
    assert monitor_again.refresh() == 0  # terminal statuses are never monitored again
    tick(monitor_again, clock, 85.0)
    assert again.get_opportunity(signal_id)["status"] == "TARGET_HIT"
    again.close()


def test_outcome_is_exactly_once_across_a_restart_mid_delivery(bundle, tmp_path):
    from notifications.dispatcher import DispatchSettings, NotificationDispatcher
    from notifications.telegram_bot import SendResult

    path = str(tmp_path / "ops.sqlite3")
    store_one = OperationalStore(path)
    signal_id, clock, monitor, _ = setup_active(bundle, store_one)
    tick(monitor, clock, 125.0)
    store_one.close()

    sent: list[str] = []

    class Client:
        def send_message(self, text):
            sent.append(text)
            return SendResult(ok=True, message_id=len(sent))

    store_two = OperationalStore(path)
    settings = DispatchSettings(max_alert_age_seconds=10 * 3600)
    dispatcher = NotificationDispatcher(store_two, Client(), settings, clock)
    dispatcher.run_once()
    store_two.close()
    store_three = OperationalStore(path)
    NotificationDispatcher(store_three, Client(), settings, clock).run_once()
    outcome_messages = [t for t in sent if t.startswith("NIFTY OPPORTUNITY UPDATE")]
    assert len(outcome_messages) == 1 and "TARGET HIT" in outcome_messages[0]
    store_three.close()


# ---------------------------------------------------------- runtime reporting
def test_report_opportunity_records_signal_opportunity_and_alert_together(bundle, store):
    state = SqliteSignalState(store, 2)
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=30))
    monitor, _ = make_monitor(store, clock)
    regime = SimpleNamespace(regime="TRENDING_BULLISH")
    blocked: set[str] = set()
    recorded = app_main.report_opportunity(
        decision=bundle.decision, store=store, signal_state=state, monitor=monitor,
        regime=regime, candidates=[bundle.candidate], scores_by_type={"CE": bundle.score},
        selections_by_type={"CE": bundle.selection}, spot=bundle.spot,
        blocked_alert_keys=blocked)
    assert recorded is True
    signal_id = signal_id_for(bundle.decision.idempotency_key)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "ACTIVE" and '"unavailable":["participation_oi_volume"]' in row["score_breakdown_json"]
    assert "Daily trade count: 1/2" in store.get_notification(f"alert:{signal_id}")["message_text"]
    assert monitor.active_instrument_keys() == {KEY}
    # Reprocessing the same decision records nothing new.
    again = app_main.report_opportunity(
        bundle.decision, store, state, monitor, regime, [bundle.candidate],
        {"CE": bundle.score}, {"CE": bundle.selection}, bundle.spot, blocked)
    assert again is False and store.opportunity_counts()["total"] == 1


def test_report_opportunity_refuses_to_record_when_the_alert_is_invalid(bundle, store):
    state = SqliteSignalState(store, 2)
    monitor, _ = make_monitor(store, Clock(SIGNAL_TIME))
    blocked: set[str] = set()
    no_evidence = dataclasses.replace(bundle.candidate, evidence=())
    args = dict(
        decision=bundle.decision, store=store, signal_state=state, monitor=monitor,
        regime=SimpleNamespace(regime="TRENDING_BULLISH"), candidates=[no_evidence],
        scores_by_type={"CE": bundle.score}, selections_by_type={"CE": bundle.selection},
        spot=bundle.spot, blocked_alert_keys=blocked)
    assert app_main.report_opportunity(**args) is False
    assert store.opportunity_counts()["total"] == 0 and store.trades_today(SIGNAL_TIME.date()) == 0
    events = store.data_quality_events()
    assert events[0]["event_type"] == "ALERT_BLOCKED"
    assert app_main.report_opportunity(**args) is False  # logged once, not every cycle
    assert len(store.data_quality_events()) == 1
    assert app_main.report_opportunity(**{**args, "spot": None}) is False
