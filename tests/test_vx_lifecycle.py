"""VX lifecycle: schema v6 migration, persistence, alert, Telegram, monitoring, restart, funnel."""
from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3
from types import SimpleNamespace

import pytest

from data.operational_store import (
    _SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, _SCHEMA_V4, _SCHEMA_V5,
    OperationalStore, StoreError, signal_id_for,
)
from notifications.dispatcher import DispatchSettings, NotificationDispatcher
from notifications.message_formatter import PlaceholderError
from notifications.telegram_bot import SendResult
from notifications.vx_alert import build_vx_alert_view, format_vx_alert
from risk.risk_manager import RiskSettings
from signals import vx_reporting
from signals.opportunity_monitor import MonitorSettings, OpportunityMonitor
from signals.signal_manager import SqliteSignalState
from test_vx_decision import EXPIRY, NOW, SPOT, assessment, decide, inputs, selection
from vx_fixtures import ZONE, fake_signal

INDEX = "NSE_INDEX|Nifty 50"
OPTION = "NSE_FO|52814"


def make_signal(minutes_ago=0.2, **kw):
    kw.setdefault("stop_level", 25975.0)
    kw.setdefault("close", SPOT)
    return fake_signal(NOW - dt.timedelta(minutes=minutes_ago), **kw)


def actionable(signal=None, **kw):
    signal = signal or make_signal()
    result = decide(signal=signal, **kw)
    assert result.actionable, (result.validation_reasons, result.risk_reasons)
    return signal, result


def report(store, state, signal=None, result=None, validity=120.0):
    if signal is None:
        signal, result = actionable()
    store.record_vx_signal(signal, NOW)
    return signal, result, vx_reporting.report_vx_signal(
        result, signal, selection(assessment()), SPOT, "TRENDING_BULLISH", store, state, validity)


@pytest.fixture()
def store():
    s = OperationalStore(":memory:")
    yield s
    s.close()


@pytest.fixture()
def state(store):
    return SqliteSignalState(store, max_daily_trades=5)


# ------------------------------------------------------------------ migration (safe, additive, backed up)
def build_v5_database(path):
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode = WAL")
    raw.execute("PRAGMA foreign_keys = ON")
    for statement in _SCHEMA_V1 + _SCHEMA_V2 + _SCHEMA_V3 + _SCHEMA_V4 + _SCHEMA_V5:
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 5")
    raw.execute(
        "INSERT INTO signals VALUES ('SIG-OLD','k-old','2026-12-16T10:00:00+05:30','2026-12-16',"
        "'BULLISH','BREAKOUT_RETEST','NSE_FO|9','NIFTY 25000 CE','2026-12-17',25000,'CE',"
        "88.9,'STRONG',90,100,25900,'exit','CLOSED')")
    raw.execute(
        "INSERT INTO opportunities (opportunity_id, signal_timestamp, trading_date, direction, "
        "trading_symbol, instrument_key, strike, expiry, entry_reference, target_price, "
        "stop_loss_price, opportunity_score, score_breakdown_json, market_regime, setup_type, "
        "status, outcome_at, observed_premium, outcome_detail, exit_reason, exit_price_basis, scoring_version) VALUES "
        "('SIG-OLD','2026-12-16T10:00:00+05:30','2026-12-16','BUY_CE','NIFTY 25000 CE','NSE_FO|9',"
        "25000,'2026-12-17',100,120,90,88.9,'{}','TRENDING_BULLISH','BREAKOUT_RETEST',"
        "'TARGET_HIT','2026-12-16T10:20:00+05:30',121.0,'old outcome','TARGET_PREMIUM','BID','2.0')")
    raw.execute(
        "INSERT INTO notification_events (signal_id, channel, idempotency_key, status, attempt_count, "
        "delivered_at, message_text, created_at) VALUES ('SIG-OLD','telegram','alert:SIG-OLD','DELIVERED',1,"
        "'2026-12-16T10:00:05+05:30','old alert','2026-12-16T10:00:01+05:30')")
    raw.commit()
    raw.close()


def test_v5_database_migrates_to_v6_with_a_backup_and_every_old_row_intact(tmp_path):
    path = str(tmp_path / "prod.sqlite3")
    build_v5_database(path)
    migrated = OperationalStore(path)
    try:
        assert migrated.schema_version() == 6
        assert {"vx_signals", "manual_executions"} <= set(migrated.table_names())
        old = migrated.get_opportunity("SIG-OLD")
        assert old["status"] == "TARGET_HIT" and old["observed_premium"] == 121.0
        assert old["setup_type"] == "BREAKOUT_RETEST" and old["scoring_version"] == "2.0"
        assert old["strategy"] is None                              # legacy rows stay distinguishable from VX
        assert migrated.get_signal("SIG-OLD")["option_symbol"] == "NIFTY 25000 CE"
        assert migrated.get_notification("alert:SIG-OLD")["message_text"] == "old alert"
        assert migrated.row_counts()["opportunities"] == 1
        # the historical record is still immutable after migration
        with pytest.raises(sqlite3.DatabaseError):
            migrated._conn.execute("UPDATE opportunities SET target_price = 999 WHERE opportunity_id = 'SIG-OLD'")
    finally:
        migrated.close()
    backup = sqlite3.connect(f"{path}.bak-v5")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 5
    assert backup.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0] == 1
    assert "strategy" not in [r[1] for r in backup.execute("PRAGMA table_info(opportunities)")]
    backup.close()


def test_reopening_a_migrated_database_changes_nothing_and_a_newer_version_is_refused(tmp_path):
    path = str(tmp_path / "prod.sqlite3")
    build_v5_database(path)
    OperationalStore(path).close()
    again = OperationalStore(path)
    assert again.schema_version() == 6 and again.row_counts()["opportunities"] == 1
    again.close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.commit()
    raw.close()
    with pytest.raises(StoreError, match="newer than this application supports"):
        OperationalStore(path)


# ------------------------------------------------------------------ persistence of a VX opportunity
def test_vx_opportunity_is_persisted_with_every_required_field(store, state):
    signal, result, outcome = report(store, state)
    assert outcome.recorded
    oid = outcome.opportunity_id
    assert oid == signal_id_for(result.decision.idempotency_key)
    row = store.get_opportunity(oid)
    plan = result.decision.plan
    assert row["strategy"] == "VX" and row["setup_type"] == "VX_CONTINUE" and row["status"] == "ACTIVE"
    assert row["direction"] == "BUY_CE" and row["trading_symbol"] == "NIFTY 26000 CE 17 DEC 26" and row["expiry"] == "2026-12-17"
    assert (row["entry_reference"], row["target_price"], row["stop_loss_price"]) == (100.0, pytest.approx(125.0), pytest.approx(87.5))
    assert row["signal_timestamp"].startswith("2026-12-14T10:30:05")
    context = store.get_opportunity_context(oid)
    assert context["exit_invalidation_level"] == pytest.approx(plan.spot_invalidation)    # underlying invalidation
    assert context["exit_reference_level"] is None                                         # no breakout reference in VX
    assert context["entry_spot"] == SPOT and context["entry_atr"] == pytest.approx(10.0)
    assert context["option_delta"] == 0.5 and context["option_ask"] == 100.0
    excursions = store.get_excursions(oid)
    assert excursions["entry_premium"] == 100.0 and excursions["entry_underlying"] == SPOT
    vx = store.get_vx_signal(signal.signal_id)
    assert vx["disposition"] == "ALERTED" and vx["opportunity_id"] == oid
    assert (vx["module"], vx["direction"], vx["expansion_direction"]) == ("CONTINUE", "BULLISH", "BULLISH")
    assert (vx["expansion_high"], vx["expansion_low"]) == (signal.expansion.high, signal.expansion.low)
    assert (vx["confirmation_open"], vx["confirmation_close"]) == (signal.confirmation.open, signal.confirmation.close)
    assert vx["stop_level"] == signal.stop_level and vx["atr"] == signal.atr
    assert state.trades_today(NOW.date()) == 1


def test_alert_contains_every_required_field_and_never_claims_an_order(store, state):
    signal, result, outcome = report(store, state)
    text = store.get_notification(f"alert:{outcome.opportunity_id}")["message_text"]
    for expected in ("VX", "CONTINUE", "BUY NIFTY CE", "NIFTY 26000 CE 17 DEC 26", "Expiry: 2026-12-17",
                     "NIFTY Spot: 26,000.00", "Entry premium (ask): 100.00", "Target (premium): 125.00",
                     "Stop-Loss (premium): 87.50", "Risk/Reward: 1 : 2.0", "Underlying invalidation (NIFTY): 25,975.00",
                     "Signal time: 2026-12-14 10:29:", "Alert valid until: 10:31:", "Manual execution only.",
                     "This is a signal, not an order or a fill."):
        assert expected in text, expected
    assert store.get_notification(f"alert:{outcome.opportunity_id}")["status"] == "PENDING"


def test_alert_for_a_reject_signal_says_it_is_a_fade(store, state):
    signal = make_signal(direction="BEARISH", module="REJECT", stop_level=26025.0)
    pe = dataclasses.replace(assessment(), option_type="PE", trading_symbol="NIFTY 26000 PE 17 DEC 26")
    from options.contract_selector import ContractSelection
    sel = ContractSelection("c", "BEARISH", "PE", pe, (pe,), ())
    result = decide(signal=signal, selection=sel)
    store.record_vx_signal(signal, NOW)
    outcome = vx_reporting.report_vx_signal(result, signal, sel, SPOT, "RANGING", store, state, 120.0)
    text = store.get_notification(f"alert:{outcome.opportunity_id}")["message_text"]
    assert "BUY NIFTY PE" in text and "REJECT (fade of a rejected expansion)" in text
    assert store.get_opportunity(outcome.opportunity_id)["setup_type"] == "VX_REJECT"


@pytest.mark.parametrize("bad", ["ask", "target_premium", "spot"])
def test_alert_builder_refuses_missing_or_placeholder_values(bad):
    signal, result = actionable()
    view = build_vx_alert_view("SIG-1", result.decision, signal, selection(assessment()), SPOT, 1, 120.0)
    broken = {"ask": dataclasses.replace(view, ask=None), "target_premium": dataclasses.replace(view, target_premium=float("nan")),
              "spot": dataclasses.replace(view, spot=None)}[bad]
    with pytest.raises(PlaceholderError):
        format_vx_alert(broken)
    with pytest.raises(PlaceholderError):
        format_vx_alert(dataclasses.replace(view, evidence=("order has been placed",)))


# ------------------------------------------------------------------ risk controls around recording
def test_one_active_opportunity_lock_and_duplicate_prevention_still_hold(store, state):
    first, result, outcome = report(store, state)
    assert outcome.recorded
    second = make_signal(minutes_ago=0.1, stop_level=25970.0, signal_id="VX-OTHER-1")
    second_result = decide(signal=second)
    store.record_vx_signal(second, NOW)
    blocked = vx_reporting.report_vx_signal(second_result, second, selection(assessment()), SPOT, "X", store, state, 120.0)
    assert blocked.status == vx_reporting.SKIPPED_ACTIVE and blocked.opportunity_id == outcome.opportunity_id
    assert store.opportunity_counts()["total"] == 1
    # re-processing the very same decision creates nothing new
    store.finalize_opportunity(outcome.opportunity_id, "TARGET_HIT", NOW + dt.timedelta(minutes=3), 126.0, "t")
    again = vx_reporting.report_vx_signal(result, first, selection(assessment()), SPOT, "X", store, state, 120.0)
    assert again.status == vx_reporting.DUPLICATE
    assert store.opportunity_counts()["total"] == 1 and store.row_counts()["notification_events"] >= 1


def test_daily_trade_limit_is_enforced_inside_the_recording_transaction(store):
    limited = SqliteSignalState(store, max_daily_trades=1)
    _, _, first = report(store, limited)
    assert first.recorded
    store.finalize_opportunity(first.opportunity_id, "STOP_LOSS_HIT", NOW + dt.timedelta(minutes=2), 88.0, "stop")
    second = make_signal(minutes_ago=0.1, stop_level=25970.0, signal_id="VX-LIMIT-2")
    result = decide(signal=second, state=SimpleNamespace(trades_today=lambda d: 0, is_duplicate=lambda k: False, active_entry_reference=lambda k: None))
    store.record_vx_signal(second, NOW)
    out = vx_reporting.report_vx_signal(result, second, selection(assessment()), SPOT, "X", store, limited, 120.0)
    assert out.status == vx_reporting.LIMIT_REACHED and store.opportunity_counts()["total"] == 1


def test_an_invalid_alert_blocks_recording_entirely(store, state):
    signal, result = actionable()
    bad = dataclasses.replace(result.decision, plan=dataclasses.replace(result.decision.plan, trading_symbol="<symbol>"))
    store.record_vx_signal(signal, NOW)
    out = vx_reporting.report_vx_signal(dataclasses.replace(result, decision=bad), signal, selection(assessment()), SPOT, "X", store, state, 120.0)
    assert out.status == vx_reporting.ALERT_BLOCKED
    assert store.opportunity_counts()["total"] == 0 and store.get_vx_signal(signal.signal_id)["disposition"] == "DETECTED"
    assert any(e["event_type"] == "ALERT_BLOCKED" for e in store.data_quality_events())


# ------------------------------------------------------------------ Telegram delivery
class Recorder:
    def __init__(self, *results):
        self.sent, self.results = [], list(results)
    def send_message(self, text):
        self.sent.append(text)
        return self.results.pop(0) if self.results else SendResult(ok=True, message_id=len(self.sent))


class Clock:
    def __init__(self, start):
        self.now = start
    def __call__(self):
        return self.now
    def advance(self, **kw):
        self.now += dt.timedelta(**kw)


def dispatcher(store, client, clock):
    return NotificationDispatcher(store, client, DispatchSettings(
        send_enabled=True, max_alert_age_seconds=600.0, max_attempts=4, retry_base_seconds=5.0, retry_max_seconds=60.0), clock)


def test_vx_alert_is_delivered_to_telegram_exactly_once_and_survives_a_send_failure(store, state):
    _, _, outcome = report(store, state)
    client = Recorder(SendResult(ok=False, error="timeout"))
    clock = Clock(NOW + dt.timedelta(seconds=2))
    sender = dispatcher(store, client, clock)
    assert [r.action for r in sender.run_once()] == ["FAILED"] and len(client.sent) == 1
    clock.advance(seconds=30)
    sender.run_once()
    sender.run_once()
    assert len(client.sent) == 2 and client.sent[0] == client.sent[1]       # identical stored text, resent after the failure
    assert client.sent[1].startswith("NIFTY SIGNAL ENGINE - VX") and "Manual execution only." in client.sent[1]
    row = store.get_notification(f"alert:{outcome.opportunity_id}")
    assert row["status"] == "DELIVERED" and row["attempt_count"] == 2
    clock.advance(seconds=60)
    assert sender.run_once() == []                                           # never sent a third time


# ------------------------------------------------------------------ monitoring (target / stop / invalidation)
class Market:
    def __init__(self):
        self.quotes, self.ages = {}, {}
    def set_option(self, ltp, bid, ts):
        self.quotes[OPTION] = SimpleNamespace(ltp=ltp, bid_price=bid, exchange_ts_ms=ts)
        self.ages[OPTION] = 0.5


def ms(moment):
    return int(moment.timestamp() * 1000)


def monitored(store, state):
    _, result, outcome = report(store, state)
    clock = Clock(NOW + dt.timedelta(seconds=60))
    market = Market()
    monitor = OpportunityMonitor(
        store, MonitorSettings(close_time="15:30", max_price_age_seconds=30.0, max_quote_age_seconds=15.0, timezone="Asia/Kolkata"),
        clock, segment_provider=lambda: "NORMAL_OPEN", underlying_key=INDEX,
        quote_lookup=lambda k: market.quotes.get(k), age_lookup=lambda k: market.ages.get(k),
        candles_provider=lambda: [])
    monitor.refresh()
    return outcome.opportunity_id, result, clock, market, monitor


def option_tick(monitor, clock, market, ltp, bid):
    ts = ms(clock.now - dt.timedelta(seconds=1))
    market.set_option(ltp, bid, ts)
    monitor.on_quote(OPTION, {"ltp": ltp, "exchange_ts_ms": ts})


def test_premium_target_hit_is_recorded_notified_and_releases_the_lock(store, state):
    oid, result, clock, market, monitor = monitored(store, state)
    option_tick(monitor, clock, market, ltp=126.0, bid=125.5)
    row = store.get_opportunity(oid)
    assert row["status"] == "TARGET_HIT" and row["observed_premium"] == 125.5 and row["exit_reason"] == "TARGET_PREMIUM"
    text = store.get_notification(f"outcome:{oid}:TARGET_HIT")["message_text"]
    assert "Status: TARGET HIT" in text and "Observed Premium: 125.50 (BID)" in text and "Manual execution only" in text
    assert store.active_opportunity_id() is None                     # lock released for the next VX setup


def test_premium_stop_hit_is_recorded_and_notified(store, state):
    oid, result, clock, market, monitor = monitored(store, state)
    option_tick(monitor, clock, market, ltp=90.0, bid=87.0)
    row = store.get_opportunity(oid)
    assert row["status"] == "STOP_LOSS_HIT" and row["exit_reason"] == "STOP_PREMIUM" and row["observed_premium"] == 87.0
    assert "Status: STOP-LOSS HIT" in store.get_notification(f"outcome:{oid}:STOP_LOSS_HIT")["message_text"]


def test_underlying_invalidation_ends_a_vx_opportunity_without_a_reference_level_rule(store, state):
    oid, result, clock, market, monitor = monitored(store, state)
    option_tick(monitor, clock, market, ltp=96.0, bid=95.0)
    stop = result.decision.plan.spot_invalidation
    monitor.on_quote(INDEX, {"ltp": stop + 1.0, "exchange_ts_ms": ms(clock.now - dt.timedelta(seconds=1))})
    assert store.get_opportunity(oid)["status"] == "ACTIVE"
    monitor.on_quote(INDEX, {"ltp": stop - 0.5, "exchange_ts_ms": ms(clock.now - dt.timedelta(seconds=1))})
    row = store.get_opportunity(oid)
    assert row["status"] == "STOP_LOSS_HIT" and row["exit_reason"] == "UNDERLYING_INVALIDATION"
    assert "Underlying invalidation level traded" in store.get_notification(f"outcome:{oid}:STOP_LOSS_HIT")["message_text"]


def test_stale_option_prices_never_trigger_a_vx_exit(store, state):
    oid, result, clock, market, monitor = monitored(store, state)
    ts = ms(clock.now - dt.timedelta(seconds=300))
    market.set_option(130.0, 129.0, ts)
    monitor.on_quote(OPTION, {"ltp": 130.0, "exchange_ts_ms": ts})
    assert store.get_opportunity(oid)["status"] == "ACTIVE"


def test_end_of_day_closes_remaining_vx_opportunities(store, state):
    oid, result, clock, market, monitor = monitored(store, state)
    clock.now = NOW.replace(hour=15, minute=31)
    monitor.sweep(clock.now, feed_connected=True, quote_lookup=lambda k: None, age_lookup=lambda k: None)
    assert store.get_opportunity(oid)["status"] == "CLOSED_BY_TIME"


# ------------------------------------------------------------------ restart recovery
def test_active_vx_opportunity_and_funnel_survive_a_restart(tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    first = OperationalStore(path)
    state = SqliteSignalState(first, max_daily_trades=5)
    signal, result, outcome = report(first, state)
    pending = make_signal(minutes_ago=0.05, stop_level=25970.0, signal_id="VX-PENDING-1")
    first.record_vx_signal(pending, NOW)
    first.close()
    second = OperationalStore(path)
    try:
        assert second.active_opportunity_id() == outcome.opportunity_id
        monitor = OpportunityMonitor(second, MonitorSettings("15:30", 30.0, 15.0, "Asia/Kolkata"), Clock(NOW + dt.timedelta(minutes=2)),
                                     segment_provider=lambda: "NORMAL_OPEN", underlying_key=INDEX)
        assert monitor.refresh() == 1 and monitor.active_instrument_keys() == {OPTION}
        assert second.get_vx_signal(signal.signal_id)["disposition"] == "ALERTED"
        assert [r["vx_signal_id"] for r in second.pending_vx_signals()] == ["VX-PENDING-1"]
        # finalising is idempotent: the first final disposition wins
        assert second.finalize_vx_signal("VX-PENDING-1", "EXPIRED", "restart", NOW)
        assert not second.finalize_vx_signal("VX-PENDING-1", "RISK_BLOCKED", "later", NOW)
        assert second.get_vx_signal("VX-PENDING-1")["disposition"] == "EXPIRED"
        # the idempotency key still blocks a duplicate after the restart
        again = vx_reporting.report_vx_signal(result, signal, selection(assessment()), SPOT, "X", second,
                                              SqliteSignalState(second, 5), 120.0)
        assert again.status in (vx_reporting.SKIPPED_ACTIVE, vx_reporting.DUPLICATE)
        assert second.opportunity_counts()["total"] == 1
    finally:
        second.close()


# ------------------------------------------------------------------ funnel counters and manual trades
def test_funnel_counts_each_stage_separately(store, state):
    # 1) alerted and delivered, then target hit
    s1, r1, o1 = report(store, state)
    dispatcher(store, Recorder(), Clock(NOW + dt.timedelta(seconds=2))).run_once()
    store.finalize_opportunity(o1.opportunity_id, "TARGET_HIT", NOW + dt.timedelta(minutes=4), 126.0, "t")
    # 2) rejected by validation, 3) blocked by risk, 4) skipped by the active lock, 5) expired
    for sid, disposition in (("VX-V", "VALIDATION_REJECTED"), ("VX-R", "RISK_BLOCKED"), ("VX-S", "SKIPPED_ACTIVE"), ("VX-E", "EXPIRED")):
        store.record_vx_signal(make_signal(stop_level=25970.0, signal_id=sid), NOW)
        assert store.finalize_vx_signal(sid, disposition, f"{disposition} reason", NOW)
    store.record_vx_signal(make_signal(stop_level=25960.0, signal_id="VX-P"), NOW)            # still pending
    # manual trade log (optional)
    store.record_manual_execution(o1.opportunity_id, "ENTRY", NOW + dt.timedelta(seconds=40), 100.5, 65, "filled by hand")
    store.record_manual_execution(o1.opportunity_id, "EXIT", NOW + dt.timedelta(minutes=4), 125.0, 65)
    funnel = store.vx_funnel(NOW.date())
    assert funnel["detected"] == 6 and funnel["pending"] == 1 and funnel["alerted"] == 1
    assert (funnel["validation_rejected"], funnel["risk_blocked"], funnel["skipped_active"], funnel["expired"]) == (1, 1, 1, 1)
    assert funnel["alerts_sent"] == 1 and funnel["manual_executions"] == 1
    assert funnel["opportunity_outcomes"] == {"TARGET_HIT": 1}
    assert store.vx_funnel(dt.date(2026, 12, 1))["detected"] == 0
    with pytest.raises(StoreError):
        store.record_manual_execution("NO-SUCH", "ENTRY", NOW, 100.0)
    with pytest.raises(StoreError):
        store.finalize_vx_signal("VX-P", "DETECTED", "x", NOW)


def test_recording_the_same_setup_twice_is_idempotent(store):
    signal = make_signal()
    assert store.record_vx_signal(signal, NOW) is True
    assert store.record_vx_signal(signal, NOW) is False
    assert store.vx_funnel()["detected"] == 1
