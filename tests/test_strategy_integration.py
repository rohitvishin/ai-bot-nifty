"""A real StrategyAssessment flows through report_opportunity into SQLite."""
from __future__ import annotations

import dataclasses
import datetime as dt
from types import SimpleNamespace

import pytest

import main as app_main
from data.operational_store import OperationalStore, signal_id_for
from intelligence import mtf_context as mtf
from intelligence.strategy_assessment import assess_candidate, build_market_context
from intelligence.strategy_settings import StrategySettings
from signals.opportunity_context import build_opportunity_context
from signals.signal_manager import SqliteSignalState
from test_opportunities import SIGNAL_TIME, Clock, make_monitor
from test_strategy_context import ATR, candidate, session

S = StrategySettings()


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


def uptrend(days, per_day, interval, start_price, step, today_candles):
    """Seeded sessions on `days` plus today's live candles, one continuous uptrend."""
    seeded, price = [], start_price
    for day in days:
        closes = [price + step * (i + 1) for i in range(per_day)]
        seeded += session(day, closes, minutes=interval)
        price = closes[-1]
    live = session(14, [price + step * (i + 1) for i in range(today_candles)], minutes=interval)
    return seeded, live


def real_assessment(bundle):
    seeds = mtf.HigherTimeframeSeeds()
    seed5, live5 = uptrend([9, 10, 11], 75, 5, 25400.0, 0.8, 15)       # live to 10:25
    seed15, live15 = uptrend([9, 10, 11], 25, 15, 25400.0, 2.4, 4)     # live to 10:15
    seeds.seed("5m", seed5, "ok")
    seeds.seed("15m", seed15, "ok")
    ctx = build_market_context(seeds, live5, live15, [], ATR, SIGNAL_TIME, S)
    zone = SIGNAL_TIME.tzinfo
    base = candidate()
    cand = SimpleNamespace(**{
        **vars(base), "candidate_id": bundle.candidate.candidate_id,
        "reference_level": 25990.0, "entry_trigger": 26000.0, "invalidation_level": 25980.0,
        "breakout_at": dt.datetime(2026, 12, 14, 10, 24, tzinfo=zone), "retest_price": 25989.0,
        "evidence": ("breakout candle closed above 25990.00", "retest held the broken level"),
    })
    # a leg that starts at the open (dip, then rally) and a clean breakout candle after it
    dip = [SimpleNamespace(start=dt.datetime(2026, 12, 14, 9, 15, tzinfo=zone) + dt.timedelta(minutes=i),
                           open=25980.0 - i, high=25981.0 - i, low=25979.0 - i, close=25979.0 - i)
           for i in range(8)]
    rally = [SimpleNamespace(start=dt.datetime(2026, 12, 14, 9, 23, tzinfo=zone) + dt.timedelta(minutes=i),
                             open=25972.0 + i * 1.5, high=25973.0 + i * 1.5, low=25971.0 + i * 1.5,
                             close=25973.0 + i * 1.5) for i in range(7)]
    breakout = SimpleNamespace(start=cand.breakout_at, open=25984.0, high=26002.0, low=25983.0, close=25994.0)
    after = [SimpleNamespace(start=cand.breakout_at + dt.timedelta(minutes=i), open=25994.0, high=26002.0,
                             low=25991.0, close=26000.0) for i in range(1, 5)]
    candles = dip + rally + [breakout] + after
    assessment = assess_candidate(
        "CE", cand, ctx, 26000.0, ATR, 25990.0, candles, [], SIGNAL_TIME, dt.time(9, 15), S,
    )
    return cand, assessment, ctx


def test_assessment_fields_validate_against_the_store_columns(bundle, store):
    cand, assessment, _ = real_assessment(bundle)
    decision = dataclasses.replace(bundle.decision, assessment=assessment)
    context, seed = build_opportunity_context(
        decision, cand, bundle.score, bundle.selection, bundle.spot)
    assert context["exit_invalidation_level"] == decision.plan.spot_invalidation
    assert context["exit_reference_level"] == cand.reference_level
    assert context["breakout_at"].startswith("2026-12-14T10:24")
    assert context["option_bid"] == 99.0 and context["option_ask"] == 100.0
    assert seed == {"entry_underlying": 26000.0, "entry_premium": 100.0}
    outcome, signal_id = store.record_signal(
        decision, 5, app_main.OpportunityDraft(
            "TRENDING_BULLISH", {"normalized_score": 81.0, "coverage_percent": 90.0,
                                 "version": "2.0", "components": {}, "unavailable": []},
            "NIFTY SIGNAL ENGINE\nBUY NIFTY CE", context=context, excursion_seed=seed))
    saved = store.get_opportunity_context(signal_id)
    assert saved["mtf_alignment"] in {"STRONG", "PARTIAL", "NEUTRAL"} and saved["leg_maturity"]
    assert saved["scoring_version"] == "2.0" and saved["entry_spot"] == 26000.0


def test_report_opportunity_persists_context_exit_rules_and_alert_lines(bundle, store):
    cand, assessment, _ = real_assessment(bundle)
    decision = dataclasses.replace(bundle.decision, assessment=assessment)
    state = SqliteSignalState(store, 2)
    monitor, _ = make_monitor(store, Clock(SIGNAL_TIME + dt.timedelta(seconds=30)))
    recorded = app_main.report_opportunity(
        decision=decision, store=store, signal_state=state, monitor=monitor,
        regime=SimpleNamespace(regime="TRENDING_BULLISH"), candidates=[cand],
        scores_by_type={"CE": bundle.score}, selections_by_type={"CE": bundle.selection},
        spot=bundle.spot, blocked_alert_keys=set())
    assert recorded is True
    signal_id = signal_id_for(decision.idempotency_key)
    context = store.get_opportunity_context(signal_id)
    assert context["exit_invalidation_level"] == 25980.0 and context["exit_reference_level"] == 25990.0
    assert store.get_excursions(signal_id)["entry_premium"] == 100.0
    text = store.get_notification(f"alert:{signal_id}")["message_text"]
    assert "Leg:" in text and "Timeframes:" in text and "Data confidence: 90%" in text
    breakdown = store.get_opportunity(signal_id)["score_breakdown_json"]
    assert '"signal_quality":81.0' in breakdown and '"data_confidence":90.0' in breakdown


def test_data_health_script_still_imports_with_the_new_scoring_api():
    import importlib
    assert importlib.import_module("scripts.data_health")
