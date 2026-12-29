"""Entry-quality instrumentation: definitions, persistence, wiring, safety."""
from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3
from dataclasses import dataclass
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import main as app_main
from data.operational_store import (
    ENTRY_METRIC_COLUMNS,
    OperationalStore,
    RecordOutcome,
    StoreError,
    validate_metrics,
)
from features.technical import FeatureResult
from intelligence.breakout import detect_breakout_retest
from intelligence.failed_breakout import detect_failed_breakout_rejection
from intelligence.market_regime import RegimeThresholds
from signals.entry_metrics import (
    LEG_REVERSAL_ATR_MULTIPLE,
    build_entry_metrics,
    build_outcome_metrics,
    completed_candles_between,
    find_leg_start,
    five_minute_regime,
)
from signals.opportunity_monitor import MonitorSettings, OpportunityMonitor
from signals.signal_manager import SqliteSignalState
from test_opportunities import KEY, SIGNAL_TIME, Clock, draft_for, make_monitor, tick
from test_setups import bullish_breakout_specs, series, thresholds

ZONE = ZoneInfo("Asia/Kolkata")
OPEN = dt.time(9, 15)
DAY = dt.date(2026, 12, 14)


@dataclass(frozen=True)
class Bar:
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None = None


def bars(start_hhmm: str, lows_highs: list[tuple[float, float]]) -> list[Bar]:
    hour, minute = map(int, start_hhmm.split(":"))
    base = dt.datetime(2026, 12, 14, hour, minute, tzinfo=ZONE)
    return [
        Bar(base + dt.timedelta(minutes=i), (lo + hi) / 2, hi, lo, (lo + hi) / 2)
        for i, (lo, hi) in enumerate(lows_highs)
    ]


def t(hhmm: str, second: int = 0) -> dt.datetime:
    hour, minute = map(int, hhmm.split(":"))
    return dt.datetime(2026, 12, 14, hour, minute, second, tzinfo=ZONE)


# ------------------------------------------------------------- leg start

def test_bullish_leg_starts_at_the_swing_low_after_a_large_decline():
    # ATR 10 -> reversal threshold 15. 10:00 high 130 then a fall into 100 at
    # 10:03 (30 >= 15), then a rally with a small 5-point pullback.
    candles = bars("10:00", [(125, 130), (115, 125), (105, 115), (100, 108),
                             (104, 112), (110, 118), (108, 114), (112, 122)])
    leg = find_leg_start(candles, "BULLISH", t("10:08", 5), 10.0, OPEN)
    assert leg == (t("10:03"), 100.0)
    assert LEG_REVERSAL_ATR_MULTIPLE == 1.5


def test_a_pullback_larger_than_the_threshold_starts_a_new_leg():
    # Rally from 100, a 20-point pullback (>= 15) to 110, rally again.
    candles = bars("10:00", [(120, 135), (100, 106), (106, 120), (120, 130),
                             (110, 118), (115, 125), (122, 132)])
    leg = find_leg_start(candles, "BULLISH", t("10:07"), 10.0, OPEN)
    assert leg == (t("10:04"), 110.0)


def test_bearish_leg_mirrors_the_bullish_definition():
    candles = bars("11:00", [(70, 75), (75, 85), (85, 100), (90, 98), (80, 92), (72, 84)])
    leg = find_leg_start(candles, "BEARISH", t("11:06"), 10.0, OPEN)
    assert leg == (t("11:02"), 100.0)  # earlier low 70 <= 100 - 15


def test_incomplete_history_gives_no_leg_but_a_session_open_start_is_valid():
    rally = [(100, 104), (103, 108), (107, 112), (111, 116)]  # never a 15-pt drop
    mid_session = bars("11:00", rally)  # engine restarted at 11:00
    assert find_leg_start(mid_session, "BULLISH", t("11:04"), 10.0, OPEN) is None
    from_open = bars("09:15", rally)
    assert find_leg_start(from_open, "BULLISH", t("09:19"), 10.0, OPEN) == (t("09:15"), 100.0)


def test_leg_ignores_other_days_unfinished_candles_and_missing_atr():
    today = bars("10:00", [(125, 130), (100, 108), (104, 112)])
    yesterday = [dataclasses.replace(c, start=c.start - dt.timedelta(days=1)) for c in today]
    # The 10:02 candle has not closed at 10:02:30, so it is excluded.
    assert find_leg_start(yesterday + today, "BULLISH", t("10:02", 30), 10.0, OPEN) == (
        t("10:01"), 100.0)
    assert find_leg_start(today, "BULLISH", t("10:03"), None, OPEN) is None
    assert find_leg_start(today, "BULLISH", t("10:03"), 0.0, OPEN) is None


# ----------------------------------------------------------- entry metrics

def dec17_signal(**overrides):
    """Dec 17 10:19:00 CE signal: spot 25549.70, reference 25538.05."""
    params = dict(
        direction="BULLISH", signal_at=t("10:19"), spot=25549.70,
        reference=25538.05, invalidation=25533.05,
        breakout_at=t("10:17"), retest_price=25543.70,
        candles_1m=bars("10:00", [(25560, 25570), (25520, 25540), (25530, 25545)]),
        atr_value=8.0, ema20_value=25540.0, session_open=OPEN,
    )
    params.update(overrides)
    return build_entry_metrics(**params)


def test_entry_metrics_match_the_report_script_definitions():
    m = dec17_signal()
    assert m["breakout_extension_points"] == 11.65   # = script ext_pts
    assert m["underlying_risk_points"] == 16.65      # = script risk_pts
    # From the breakout candle CLOSE (10:18) to 10:19:00; the script's
    # brk_to_sig_min (from the START) would be 2.0 min = 60 s + 60 s.
    assert m["breakout_to_signal_seconds"] == 60.0
    assert m["retest_price"] == 25543.70 and m["breakout_reference"] == 25538.05
    assert m["spot_at_signal"] == 25549.70 and m["atr_at_signal"] == 8.0
    assert m["ema20_distance_points"] == 9.7 and m["ema20_distance_atr"] == pytest.approx(1.2125)
    # Leg: fell 25570 -> 25520 (>= 12 threshold), so it started at 10:01's low.
    assert m["leg_start_time"] == t("10:01").isoformat()
    assert m["leg_start_price"] == 25520.0 and m["leg_direction"] == "BULLISH"
    assert m["leg_move_points"] == 29.7 and m["leg_move_atr"] == pytest.approx(3.7125)
    assert validate_metrics(m, ENTRY_METRIC_COLUMNS) == m


def test_bearish_signs_are_positive_in_the_trade_direction():
    m = dec17_signal(direction="BEARISH", spot=25612.30, reference=25622.00,
                     invalidation=25627.00, ema20_value=25620.0, candles_1m=[])
    assert m["breakout_extension_points"] == 9.7
    assert m["underlying_risk_points"] == 14.7
    assert m["ema20_distance_points"] == 7.7
    assert m["leg_start_time"] is None and m["leg_move_points"] is None


def test_unmeasurable_values_are_null_not_estimated():
    m = dec17_signal(atr_value=None, ema20_value=None, breakout_at=None,
                     retest_price=None, spot=None)
    for key in ("atr_at_signal", "ema20_at_signal", "ema20_distance_points",
                "ema20_distance_atr", "breakout_to_signal_seconds", "retest_price",
                "breakout_extension_points", "underlying_risk_points",
                "leg_start_time", "leg_move_points", "leg_move_atr", "spot_at_signal"):
        assert m[key] is None, key


# ---------------------------------------------------------- outcome metrics

def test_completed_candles_between_counts_minute_closes():
    assert completed_candles_between(t("10:19", 0), t("10:19", 59)) == 0
    assert completed_candles_between(t("10:19", 0), t("10:20", 0)) == 1
    assert completed_candles_between(t("10:19", 30), t("10:23", 10)) == 4
    assert completed_candles_between(t("10:23"), t("10:19")) == 0


def test_outcome_metrics_and_breakout_reclaim():
    m = build_outcome_metrics(
        signal_at=t("10:19"), outcome_at=t("10:23", 10), buy_direction="BUY_CE",
        breakout_reference=25538.05, underlying_price=25530.0,
        five_minute_regime="RANGING")
    assert m == {
        "outcome_duration_seconds": 250.0, "completed_candles_before_outcome": 4,
        "underlying_price_at_outcome": 25530.0, "breakout_level_reclaimed": True,
        "five_minute_market_regime": "RANGING"}
    pe = build_outcome_metrics(
        signal_at=t("13:10"), outcome_at=t("13:11"), buy_direction="BUY_PE",
        breakout_reference=25622.0, underlying_price=25610.0, five_minute_regime=None)
    assert pe["breakout_level_reclaimed"] is False
    unknown = build_outcome_metrics(
        signal_at=t("13:10"), outcome_at=t("13:11"), buy_direction="BUY_PE",
        breakout_reference=None, underlying_price=25610.0, five_minute_regime=None)
    assert unknown["breakout_level_reclaimed"] is None


def test_five_minute_regime_needs_history_and_has_no_hysteresis():
    few = bars("09:15", [(100 + i, 104 + i) for i in range(5)])
    assert five_minute_regime(few, RegimeThresholds(), t("09:45")) == "INSUFFICIENT_DATA"
    base = dt.datetime(2026, 12, 14, 9, 15, tzinfo=ZONE)
    trend = [Bar(base + dt.timedelta(minutes=5 * i), 100 + 6 * i, 104 + 6 * i,
                 99 + 6 * i, 103 + 6 * i) for i in range(40)]
    label = five_minute_regime(trend, RegimeThresholds(), t("12:40"))
    assert label == five_minute_regime(trend, RegimeThresholds(), t("12:40"))
    assert isinstance(label, str) and label != "INSUFFICIENT_DATA"


# ---------------------------------------------------- detection unchanged

def test_detection_exposes_breakout_time_and_retest_without_changing_levels():
    candles = series(bullish_breakout_specs())
    candidate = detect_breakout_retest(candles, "BULLISH", thresholds()).candidate
    assert candidate.breakout_at == candles[12].start   # the breakout candle
    assert candidate.retest_price == 103.0               # retest candle low
    assert candidate.breakout_at.isoformat() in candidate.candidate_id
    specs = [(100.0, 101.0, 99.0, 100.0)] * 12
    specs += [(100.0, 101.0, 92.0, 93.0), (93.0, 97.0, 94.0, 96.0), (96.0, 96.5, 95.0, 95.0)]
    bear = detect_breakout_retest(series(specs), "BEARISH", thresholds()).candidate
    assert bear.retest_price == 97.0
    rej_specs = [(100.0, 101.0, 99.0, 100.0)] * 12
    rej_specs += [(100.0, 101.0, 92.0, 100.5), (100.5, 102.0, 100.0, 101.0)]
    rejection = detect_failed_breakout_rejection(
        series(rej_specs), "BULLISH", thresholds()).candidate
    assert rejection.retest_price == 92.0 and rejection.breakout_at.isoformat() in rejection.candidate_id


# --------------------------------------------------------------- store

@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


def variant(bundle, n, option_type="CE", minutes=0):
    plan = dataclasses.replace(
        bundle.decision.plan, option_type=option_type,
        instrument_key=f"NSE_FO|{2000 + n}", strike=float(26000 + 50 * n))
    return dataclasses.replace(
        bundle.decision, idempotency_key=f"2026-12-14:metrics-{n}:NSE_FO|{2000 + n}",
        plan=plan, option_type=option_type,
        state="BUY_CE" if option_type == "CE" else "BUY_PE",
        decided_at=SIGNAL_TIME + dt.timedelta(minutes=minutes))


def draft_with(bundle, metrics):
    return dataclasses.replace(draft_for(bundle), entry_metrics=metrics)


LEG = {"leg_start_time": "2026-12-14T10:01:00+05:30", "leg_direction": "BULLISH",
       "leg_start_price": 25520.0, "metrics_version": 1}


def test_entry_metrics_are_stored_with_the_opportunity(bundle, store):
    outcome, sid = store.record_signal(
        variant(bundle, 1), 10, draft_with(bundle, {**LEG, "atr_at_signal": 8.0}))
    assert outcome is RecordOutcome.RECORDED
    row = store.get_opportunity_metrics(sid)
    assert row["atr_at_signal"] == 8.0 and row["leg_start_price"] == 25520.0
    assert row["previous_opportunity_id"] is None and row["same_market_leg"] is None
    assert row["outcome_duration_seconds"] is None


def test_without_entry_metrics_the_row_still_carries_reentry_context(bundle, store):
    _, sid = store.record_signal(variant(bundle, 1), 10, draft_for(bundle))
    row = store.get_opportunity_metrics(sid)
    assert row is not None and row["atr_at_signal"] is None and row["leg_start_time"] is None


def test_reentry_context_after_a_target(bundle, store):
    _, first = store.record_signal(variant(bundle, 1), 10, draft_with(bundle, LEG))
    store.finalize_opportunity(first, "TARGET_HIT", SIGNAL_TIME + dt.timedelta(minutes=5),
                               120.0, "target")
    _, second = store.record_signal(variant(bundle, 2, minutes=5, ), 10,
                                    draft_with(bundle, LEG))
    row = store.get_opportunity_metrics(second)
    assert row["previous_opportunity_id"] == first
    assert row["previous_opportunity_status"] == "TARGET_HIT"
    assert row["seconds_since_previous_outcome"] == 0.0
    assert row["same_direction_as_previous"] == 1 and row["same_market_leg"] == 1
    store.finalize_opportunity(second, "STOP_LOSS_HIT", SIGNAL_TIME + dt.timedelta(minutes=8),
                               90.0, "sl")
    other_leg = {**LEG, "leg_start_time": "2026-12-14T10:30:00+05:30"}
    _, third = store.record_signal(variant(bundle, 3, minutes=10), 10,
                                   draft_with(bundle, other_leg))
    row = store.get_opportunity_metrics(third)
    assert row["seconds_since_previous_outcome"] == 120.0
    assert row["same_direction_as_previous"] == 1 and row["same_market_leg"] == 0
    store.finalize_opportunity(third, "STOP_LOSS_HIT", SIGNAL_TIME + dt.timedelta(minutes=11),
                               90.0, "sl")
    _, fourth = store.record_signal(variant(bundle, 4, "PE", minutes=12), 10, draft_for(bundle))
    row = store.get_opportunity_metrics(fourth)
    assert row["same_direction_as_previous"] == 0
    assert row["same_market_leg"] is None  # this signal's leg is unknown


def test_outcome_metrics_are_written_once_with_the_outcome(bundle, store):
    _, sid = store.record_signal(variant(bundle, 1), 10, draft_with(bundle, LEG))
    metrics = {"outcome_duration_seconds": 250.0, "completed_candles_before_outcome": 4,
               "underlying_price_at_outcome": 25530.0, "breakout_level_reclaimed": True,
               "five_minute_market_regime": "RANGING"}
    at = SIGNAL_TIME + dt.timedelta(seconds=250)
    assert store.finalize_opportunity(sid, "STOP_LOSS_HIT", at, 90.0, "sl", outcome_metrics=metrics)
    assert not store.finalize_opportunity(
        sid, "TARGET_HIT", at, 120.0, "x", outcome_metrics={"outcome_duration_seconds": 1.0})
    row = store.get_opportunity_metrics(sid)
    assert row["outcome_duration_seconds"] == 250.0 and row["breakout_level_reclaimed"] == 1
    assert row["leg_start_price"] == 25520.0  # entry values untouched
    assert row["outcome_recorded_at"] == at.isoformat()


def test_metrics_reject_unknown_columns_and_non_finite_numbers(bundle, store):
    with pytest.raises(StoreError):
        store.record_signal(variant(bundle, 1), 10, draft_with(bundle, {"opportunity_score": 1}))
    with pytest.raises(StoreError):
        store.record_signal(variant(bundle, 1), 10, draft_with(bundle, {"leg_move_atr": float("nan")}))
    with pytest.raises(StoreError):  # re-entry context is computed, never supplied
        store.record_signal(variant(bundle, 1), 10, draft_with(bundle, {"same_market_leg": 1}))
    assert store.opportunity_counts()["total"] == 0


def test_v3_database_migrates_with_backup_and_old_rows_stay_null(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    old = OperationalStore(path)
    _, sid = old.record_signal(variant(bundle, 1), 10, draft_for(bundle))
    old.close()
    # Turn it into a genuine v3 database: the v3 schema had no metrics table.
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE opportunity_metrics")
    raw.execute("DROP TABLE opportunity_context")        # v5 artifacts
    raw.execute("DROP TABLE opportunity_excursions")
    for column in ("exit_reason", "exit_price_basis", "scoring_version"):
        raw.execute(f"ALTER TABLE opportunities DROP COLUMN {column}")
    raw.execute("DROP TABLE vx_signals")                 # v6 artifacts
    raw.execute("DROP TABLE manual_executions")
    raw.execute("ALTER TABLE opportunities DROP COLUMN strategy")
    for table in ("m1_engine_state", "m1_cooldowns", "m1_setups"):   # v7 artifacts
        raw.execute(f"DROP TABLE {table}")
    raw.execute("PRAGMA user_version = 3")
    raw.commit()
    raw.close()
    migrated = OperationalStore(path)
    try:
        assert migrated.schema_version() == 7
        assert (tmp_path / "ops.sqlite3.bak-v3").exists()
        assert migrated.get_opportunity_metrics(sid) is None  # historical: NULL
        migrated.finalize_opportunity(
            sid, "TARGET_HIT", SIGNAL_TIME + dt.timedelta(minutes=3), 120.0, "t",
            outcome_metrics={"outcome_duration_seconds": 180.0})
        row = migrated.get_opportunity_metrics(sid)
        assert row["outcome_duration_seconds"] == 180.0 and row["leg_start_time"] is None
    finally:
        migrated.close()


def test_metrics_and_reentry_survive_a_restart(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    first_store = OperationalStore(path)
    _, first = first_store.record_signal(variant(bundle, 1), 10, draft_with(bundle, LEG))
    first_store.finalize_opportunity(first, "TARGET_HIT", SIGNAL_TIME + dt.timedelta(minutes=2),
                                     120.0, "t")
    first_store.close()
    reopened = OperationalStore(path)
    try:
        _, second = reopened.record_signal(variant(bundle, 2, minutes=3), 10,
                                           draft_with(bundle, LEG))
        row = reopened.get_opportunity_metrics(second)
        assert row["previous_opportunity_id"] == first and row["same_market_leg"] == 1
        assert reopened.get_opportunity_metrics(first)["leg_start_price"] == 25520.0
    finally:
        reopened.close()


def test_metrics_rows_are_removed_with_their_opportunity(bundle, store):
    _, sid = store.record_signal(variant(bundle, 1), 10, draft_for(bundle))
    store.finalize_opportunity(sid, "TARGET_HIT", SIGNAL_TIME, 120.0, "t")
    with store._tx() as conn:  # same path as retention cleanup of old signals
        conn.execute("DELETE FROM signals WHERE id = ?", (sid,))
    assert store.get_opportunity_metrics(sid) is None


# ------------------------------------------------------------- monitor

def active(bundle, store):
    _, sid = store.record_signal(bundle.decision, 10, draft_with(bundle, {
        **LEG, "breakout_reference": 25990.0}))
    return sid


def test_monitor_records_outcome_metrics_from_live_context(bundle, store):
    sid = active(bundle, store)
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=250))
    seen = []

    def context(opportunity, outcome_at):
        seen.append((opportunity["opportunity_id"], outcome_at))
        return {"underlying_price": 25985.0, "five_minute_regime": "RANGING"}

    monitor = OpportunityMonitor(
        store, MonitorSettings(), clock, segment_provider=lambda: "NORMAL_OPEN",
        outcome_context=context)
    monitor.refresh()
    tick(monitor, clock, 89.0)  # stop-loss
    assert store.get_opportunity(sid)["status"] == "STOP_LOSS_HIT"
    row = store.get_opportunity_metrics(sid)
    assert seen and seen[0][0] == sid
    assert row["underlying_price_at_outcome"] == 25985.0
    assert row["breakout_level_reclaimed"] == 1  # CE, NIFTY back below 25990
    assert row["five_minute_market_regime"] == "RANGING"
    assert row["outcome_duration_seconds"] == pytest.approx(249.0)  # tick is 1 s old
    assert row["completed_candles_before_outcome"] == 4


def test_a_failing_metrics_context_never_blocks_the_outcome(bundle, store, telegram_outbox):
    sid = active(bundle, store)
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=60))

    def exploding(_opportunity, _at):
        raise RuntimeError("feed object gone")

    monitor = OpportunityMonitor(
        store, MonitorSettings(), clock, segment_provider=lambda: "NORMAL_OPEN",
        outcome_context=exploding)
    monitor.refresh()
    tick(monitor, clock, 121.0)  # target
    assert store.get_opportunity(sid)["status"] == "TARGET_HIT"
    assert store.get_notification(f"outcome:{sid}:TARGET_HIT") is not None
    assert monitor.stats["metrics_errors"] == 1
    assert store.get_opportunity_metrics(sid)["outcome_duration_seconds"] is None


def test_monitor_without_context_still_records_timing_metrics(bundle, store):
    sid = active(bundle, store)
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=90))
    monitor, _ = make_monitor(store, clock)
    tick(monitor, clock, 121.0)
    row = store.get_opportunity_metrics(sid)
    assert row["outcome_duration_seconds"] == pytest.approx(89.0)
    assert row["underlying_price_at_outcome"] is None
    assert row["breakout_level_reclaimed"] is None


# ------------------------------------------------------------- runtime

def report(bundle, store, provider):
    state = SqliteSignalState(store, 10)
    monitor, _ = make_monitor(store, Clock(SIGNAL_TIME))
    return app_main.report_opportunity(
        bundle.decision, store, state, monitor, SimpleNamespace(regime="TRENDING_BULLISH"),
        [bundle.candidate], {"CE": bundle.score}, {"CE": bundle.selection}, bundle.spot,
        set(), set(), entry_metrics=provider)


def test_report_opportunity_stores_entry_metrics_and_skips_work_when_locked(bundle, store):
    calls = []
    assert report(bundle, store, lambda: calls.append(1) or {**LEG}) is True
    sid = app_main.signal_id_for(bundle.decision.idempotency_key)
    assert store.get_opportunity_metrics(sid)["leg_start_price"] == 25520.0
    other = dataclasses.replace(bundle.decision, idempotency_key="2026-12-14:x:NSE_FO|1")
    state = SqliteSignalState(store, 10)
    monitor, _ = make_monitor(store, Clock(SIGNAL_TIME))
    assert app_main.report_opportunity(
        other, store, state, monitor, SimpleNamespace(regime="R"), [bundle.candidate],
        {"CE": bundle.score}, {"CE": bundle.selection}, bundle.spot, set(), set(),
        entry_metrics=lambda: calls.append(2) or {}) is False  # active lock
    assert calls == [1]


def test_compute_entry_metrics_never_raises_and_alert_text_is_unchanged(bundle, store):
    features = {"atr": FeatureResult("atr", 8.0, True), "ema20": FeatureResult("ema20", 25990.0, True)}
    metrics = app_main.compute_entry_metrics(
        bundle.decision, [bundle.candidate], [], features, "09:15")
    assert metrics["breakout_extension_points"] == pytest.approx(
        bundle.decision.plan.spot_at_decision - bundle.candidate.reference_level, abs=0.01)
    assert metrics["breakout_to_signal_seconds"] is None  # stub has no breakout time
    assert app_main.compute_entry_metrics(bundle.decision, [bundle.candidate], None,
                                          features, "not-a-time") is None
    assert report(bundle, store, lambda: None) is True
    sid = app_main.signal_id_for(bundle.decision.idempotency_key)
    text = store.get_notification(f"alert:{sid}")["message_text"]
    assert text == draft_for(bundle).alert_text  # Telegram content identical


# ------------------------------------------------- retest inside a leg (retracement merge)
def retest_series(sign=1.0):
    """ATR 10 -> reversal threshold 15. Opening dip to 100 at 10:03, rally to 190 (90 pts),
    a retest pullback to 165 (25 pts, 28% of the rally), then a break back up. Bearish is the mirror."""
    path = [(110, 120), (104, 114), (100, 108), (100, 110), (110, 125), (125, 145), (145, 170), (170, 190),
            (175, 188), (168, 180), (165, 175), (170, 182), (178, 190)]
    if sign < 0:
        path = [(400 - hi, 400 - lo) for lo, hi in path]
    return bars("10:00", path)


def test_retest_does_not_restart_the_bullish_leg():
    candles = retest_series()
    plain = find_leg_start(candles, "BULLISH", t("10:13"), 10.0, OPEN, max_retracement=None)
    merged = find_leg_start(candles, "BULLISH", t("10:13"), 10.0, OPEN)
    assert plain[1] == 165.0 and plain[0] == t("10:10")      # the retest low
    assert merged == (t("10:02"), 100.0)                     # the real start of the move


def test_retest_does_not_restart_the_bearish_leg():
    candles = retest_series(-1.0)
    plain = find_leg_start(candles, "BEARISH", t("10:13"), 10.0, OPEN, max_retracement=None)
    merged = find_leg_start(candles, "BEARISH", t("10:13"), 10.0, OPEN)
    assert plain == (t("10:10"), 235.0)
    assert merged == (t("10:02"), 300.0)


def test_a_deep_pullback_still_ends_the_leg():
    candles = bars("10:00", [(110, 120), (104, 114), (100, 108), (100, 110), (110, 125), (125, 145),
                             (145, 170), (170, 190), (150, 175), (130, 150), (120, 140), (135, 150),
                             (150, 165), (160, 178)])
    # pullback 190 -> 120 retraces 78% of the 90-point rally: the leg restarts at the pullback low
    merged = find_leg_start(candles, "BULLISH", t("10:14"), 10.0, OPEN)
    assert merged[1] == 120.0


def test_a_lower_low_ends_the_leg_even_if_the_pullback_is_shallow():
    candles = bars("10:00", [(110, 120), (104, 114), (100, 108), (100, 110), (110, 125), (125, 145),
                             (145, 170), (170, 190), (160, 185), (150, 170), (95, 150), (100, 140),
                             (112, 128), (120, 135)])
    merged = find_leg_start(candles, "BULLISH", t("10:14"), 10.0, OPEN)
    # the 95 low undercuts the earlier 100 low: the leg may not reach back past it
    assert merged[0] >= t("10:10")


def test_zero_retracement_setting_restores_the_plain_walk():
    candles = retest_series()
    assert find_leg_start(candles, "BULLISH", t("10:13"), 10.0, OPEN, max_retracement=None) == (
        t("10:10"), 165.0)


def test_merge_never_runs_on_incomplete_history():
    mid_session = bars("11:00", [(110, 120), (104, 114), (100, 108), (100, 110), (110, 125), (125, 145),
                                 (145, 170), (170, 190), (175, 188), (168, 180), (165, 175), (170, 182)])
    assert find_leg_start(mid_session, "BULLISH", t("11:12"), 10.0, OPEN) is not None  # confirmed swing
    flat = bars("11:00", [(100, 105)] * 8)
    assert find_leg_start(flat, "BULLISH", t("11:08"), 10.0, OPEN) is None
