"""Directional setup tests (Phase 6): positive, negative, borderline and
insufficient-data fixtures for breakout-retest, failed-breakout/rejection,
OI-unwinding evidence and the setup engine (expiry/dedup/no persistence)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import pytest

from intelligence.breakout import detect_breakout_retest
from intelligence.directional_engine import DirectionalSetupEngine
from intelligence.failed_breakout import detect_failed_breakout_rejection
from intelligence.oi_unwinding import evaluate_oi_unwinding
from intelligence.setup_schema import (
    DIRECTION_BULLISH,
    SETUP_BREAKOUT_RETEST,
    SETUP_FAILED_BREAKOUT_REJECTION,
    SetupThresholds,
    setup_thresholds_from_config,
)

ZONE = ZoneInfo("Asia/Kolkata")
BASE_TIME = dt.datetime(2026, 12, 15, 9, 30, tzinfo=ZONE)


@dataclass(frozen=True)
class C:
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None = None


def at(minute_offset: int) -> dt.datetime:
    return BASE_TIME + dt.timedelta(minutes=minute_offset)


def thresholds(**overrides) -> SetupThresholds:
    params = dict(
        lookback_candles=10,
        breakout_buffer_points=5.0,
        retest_tolerance_points=5.0,
        max_retest_candles=4,
        expiry_minutes=45,
        rejection_buffer_points=4.0,
        confirm_candles=1,
        min_oi_contracts=3,
    )
    params.update(overrides)
    return SetupThresholds(**params)


def series(candle_specs: list[tuple[float, float, float, float]]) -> list[C]:
    return [
        C(start=at(index), open=o, high=h, low=l, close=c)
        for index, (o, h, l, c) in enumerate(candle_specs)
    ]


def flat_specs(n: int, price: float = 100.0, wiggle: float = 1.0):
    return [
        (price, price + wiggle, price - wiggle, price) for _ in range(n)
    ]


def test_thresholds_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        SetupThresholds(lookback_candles=2).validate()
    with pytest.raises(ValueError):
        SetupThresholds(confirm_candles=4).validate()
    with pytest.raises(ValueError):
        SetupThresholds(breakout_buffer_points=0.0).validate()


# ------------------------------------------------------- breakout (bullish)
def bullish_breakout_specs() -> list[tuple[float, float, float, float]]:
    specs = flat_specs(12)                      # reference window: high ~101
    specs += [(100.0, 112.0, 99.0, 111.0)]      # breakout candle closes 111
    specs += [(111.0, 112.0, 103.0, 106.0)]      # retest candle: low 103 zone, close >= ref
    specs += [(106.0, 108.0, 105.0, 107.0)]     # confirming candle holds above
    return specs


def test_breakout_bullish_positive_fixture():
    candles = series(bullish_breakout_specs())
    outcome = detect_breakout_retest(candles, DIRECTION_BULLISH, thresholds())
    assert outcome.candidate is not None
    candidate = outcome.candidate
    assert candidate.direction == DIRECTION_BULLISH
    assert candidate.setup_type == SETUP_BREAKOUT_RETEST
    assert candidate.reference_level == pytest.approx(101.0)
    assert candidate.entry_trigger == pytest.approx(107.0)
    assert candidate.invalidation_level < candidate.reference_level
    assert candidate.expiry is not None and candidate.expiry > candidate.detected_at
    assert any("breakout candle closed" in line for line in candidate.evidence)
    assert any("retest candle" in line for line in candidate.evidence)
    assert "hold above the broken level" in candidate.exit_logic


def test_breakout_bullish_negative_no_break():
    candles = series(flat_specs(16))
    outcome = detect_breakout_retest(candles, DIRECTION_BULLISH, thresholds())
    assert outcome.candidate is None
    assert any("no completed candle closed above" in r for r in outcome.reasons)


def test_breakout_bullish_borderline_break_without_retest():
    specs = flat_specs(12)
    specs += [(100.0, 112.0, 99.0, 111.0)]     # breakout occurs
    specs += flat_specs(3)                       # but no candle returns to zone
    outcome = detect_breakout_retest(
        series(specs), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is None
    assert any("no completed candle retested" in r for r in outcome.reasons)


def test_breakout_bullish_borderline_retest_closes_back_below_reference():
    specs = flat_specs(12)
    specs += [(100.0, 112.0, 99.0, 111.0)]
    specs += [(111.0, 112.0, 103.0, 99.5)]      # retest candle closes below ref
    specs += [(99.0, 100.0, 98.0, 99.0)]        # confirming close below reference
    outcome = detect_breakout_retest(
        series(specs), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is None


def test_breakout_insufficient_history():
    outcome = detect_breakout_retest(
        series(flat_specs(5)), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is None
    assert any("insufficient history" in r for r in outcome.reasons)


# ------------------------------------------------------- breakout (bearish)
def test_breakout_bearish_positive_fixture():
    specs = [(100.0, 101.0, 99.0, 100.0)] * 12  # reference low ~99
    specs += [(100.0, 101.0, 92.0, 93.0)]        # breakdown closes 93 (< 99-5)
    specs += [(93.0, 97.0, 94.0, 96.0)]          # retest high 97 in zone, close <= ref
    specs += [(96.0, 96.5, 95.0, 95.0)]          # confirming close below ref
    outcome = detect_breakout_retest(series(specs), "BEARISH", thresholds())
    assert outcome.candidate is not None
    candidate = outcome.candidate
    assert candidate.direction == "BEARISH"
    assert candidate.reference_level == pytest.approx(99.0)
    assert candidate.invalidation_level > candidate.reference_level
    assert "hold below the broken level" in candidate.exit_logic


# ------------------------------------------------------ failed breakout
def test_rejection_bullish_positive_fixture():
    specs = flat_specs(12)                       # reference low ~99
    specs += [(100.0, 101.0, 92.0, 100.5)]       # pierce 7 pts, close back above
    specs += [(100.5, 102.0, 100.0, 101.0)]      # confirming close >= rejection close
    outcome = detect_failed_breakout_rejection(
        series(specs), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is not None
    candidate = outcome.candidate
    assert candidate.setup_type == SETUP_FAILED_BREAKOUT_REJECTION
    assert candidate.direction == DIRECTION_BULLISH
    assert candidate.reference_level == pytest.approx(99.0)
    assert candidate.invalidation_level == pytest.approx(92.0 - 4.0)
    assert any("pierced reference low" in line for line in candidate.evidence)
    assert "hold above the defended level" in candidate.exit_logic


def test_rejection_bullish_borderline_insufficient_pierce():
    specs = flat_specs(12)
    specs += [(100.0, 101.0, 96.5, 100.5)]      # pierce only 2.5 pts (< buffer 4)
    specs += [(100.5, 102.0, 100.0, 101.0)]
    outcome = detect_failed_breakout_rejection(
        series(specs), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is None
    assert any("no completed candle rejected" in r for r in outcome.reasons)


def test_rejection_bullish_negative_real_breakdown_closes_below():
    specs = flat_specs(12)
    specs += [(100.0, 101.0, 92.0, 95.0)]        # pierce but closes below reference
    specs += [(95.0, 96.0, 94.0, 95.5)]
    outcome = detect_failed_breakout_rejection(
        series(specs), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is None


def test_rejection_bearish_positive_fixture():
    specs = [(100.0, 101.0, 99.0, 100.0)] * 12   # reference high ~101
    specs += [(100.0, 108.0, 99.0, 100.5)]        # pierce 7 pts above, close back below
    specs += [(100.5, 101.0, 99.5, 100.0)]        # confirming close <= rejection close
    outcome = detect_failed_breakout_rejection(
        series(specs), "BEARISH", thresholds()
    )
    assert outcome.candidate is not None
    candidate = outcome.candidate
    assert candidate.direction == "BEARISH"
    assert candidate.reference_level == pytest.approx(101.0)
    assert candidate.invalidation_level == pytest.approx(108.0 + 4.0)
    assert any("pierced reference high" in line for line in candidate.evidence)


def test_rejection_insufficient_history():
    outcome = detect_failed_breakout_rejection(
        series(flat_specs(6)), DIRECTION_BULLISH, thresholds()
    )
    assert outcome.candidate is None
    assert any("insufficient history" in r for r in outcome.reasons)


# --------------------------------------------------------- OI unwinding
def test_oi_unwinding_supportive_bearish_and_unavailable_paths():
    evidence = evaluate_oi_unwinding(
        direction="BEARISH",
        ce_oi_change_total=-50.0,
        pe_oi_change_total=200.0,
        ce_change_contracts=5,
        pe_change_contracts=6,
        min_oi_contracts=3,
    )
    assert evidence.available and evidence.supportive
    assert "supports the setup" in evidence.detail

    low_coverage = evaluate_oi_unwinding(
        direction="BULLISH",
        ce_oi_change_total=100.0,
        pe_oi_change_total=-50.0,
        ce_change_contracts=5,
        pe_change_contracts=2,
        min_oi_contracts=3,
    )
    assert low_coverage.available is False
    assert "OI-unwinding evidence unavailable" in low_coverage.detail

    missing = evaluate_oi_unwinding(
        direction="BULLISH", ce_oi_change_total=None, pe_oi_change_total=None,
        ce_change_contracts=0, pe_change_contracts=0, min_oi_contracts=3,
    )
    assert missing.available is False


def test_oi_unwinding_neutral_and_contrary_readings_stay_non_gating():
    neutral = evaluate_oi_unwinding(
        direction="BULLISH", ce_oi_change_total=10.0, pe_oi_change_total=10.0,
        ce_change_contracts=4, pe_change_contracts=4, min_oi_contracts=3,
    )
    assert neutral.available and not neutral.supportive
    assert "neutral" in neutral.detail

    contrary = evaluate_oi_unwinding(
        direction="BULLISH", ce_oi_change_total=-10.0, pe_oi_change_total=40.0,
        ce_change_contracts=4, pe_change_contracts=4, min_oi_contracts=3,
    )
    assert contrary.available and not contrary.supportive
    assert "contrary" in contrary.detail
    assert "non-gating" in contrary.detail


# ------------------------------------------------------------- engine
@dataclass(frozen=True)
class ChainRow:
    instrument_key: str
    option_type: str
    strike: float
    oi: float | None
    oi_change: float | None
    volume_today: int | None
    volume_change: int | None
    premium: float | None
    premium_change: float | None


@dataclass(frozen=True)
class ChainMetrics:
    strikes: tuple
    pcr: object = None
    ce_oi_total: float | None = None
    pe_oi_total: float | None = None
    coverage: dict = None


def chain_with_changes(ce_change: float, pe_change: float) -> ChainMetrics:
    rows = []
    for index in range(4):
        rows.append(
            ChainRow(f"CE{index}", "CE", 26000.0 + index, 1000.0,
                     ce_change, 10, 1, 50.0, 1.0)
        )
        rows.append(
            ChainRow(f"PE{index}", "PE", 26000.0 + index, 1200.0,
                     pe_change, 10, 1, 40.0, -1.0)
        )
    return ChainMetrics(strikes=tuple(rows), coverage={})


def test_engine_returns_candidate_with_oi_evidence_attached():
    engine = DirectionalSetupEngine(thresholds())
    candles = series(bullish_breakout_specs())
    metrics = chain_with_changes(ce_change=100.0, pe_change=-80.0)
    candidates = engine.evaluate(candles, chain_metrics=metrics)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.direction == DIRECTION_BULLISH
    assert any("OI participation supports the setup" in line for line in candidate.evidence)
    assert candidate.oi_unwinding_evidence is not None


def test_engine_attaches_unavailable_oi_evidence_when_coverage_low():
    engine = DirectionalSetupEngine(thresholds(min_oi_contracts=6))
    candles = series(bullish_breakout_specs())
    metrics = chain_with_changes(ce_change=100.0, pe_change=-80.0)
    candidates = engine.evaluate(candles, chain_metrics=metrics)
    assert len(candidates) == 1
    assert "OI-unwinding evidence unavailable" in candidates[0].oi_unwinding_evidence


def test_engine_without_chain_metrics_still_returns_candidate():
    engine = DirectionalSetupEngine(thresholds())
    candidates = engine.evaluate(series(bullish_breakout_specs()))
    assert len(candidates) == 1
    assert candidates[0].oi_unwinding_evidence is None


def test_engine_excludes_expired_candidates_and_records_reason():
    engine = DirectionalSetupEngine(thresholds())
    candles = series(bullish_breakout_specs())
    candidates = engine.evaluate(candles)
    assert len(candidates) == 1
    candidate = candidates[0]
    future = candidate.expiry + dt.timedelta(minutes=1)
    assert engine.evaluate(candles, exchange_now=future) == []
    assert any("expired" in reason for reason in engine.last_reasons)
    # Status marker exists for lifecycle consumers even though the active
    # list drops expired candidates.
    assert candidate.is_expired_as_of(future)


def test_engine_deduplicates_repeated_evaluation_of_same_structure():
    engine = DirectionalSetupEngine(thresholds())
    candles = series(bullish_breakout_specs())
    first = engine.evaluate(candles)
    second = engine.evaluate(candles)
    assert len(first) == 1 and len(second) == 1
    assert first[0].candidate_id == second[0].candidate_id


def test_engine_records_rejection_reasons_for_flat_market():
    engine = DirectionalSetupEngine(thresholds())
    candidates = engine.evaluate(series(flat_specs(20)))
    assert candidates == []
    assert engine.last_reasons
    assert any(
        "no completed candle" in reason or "no completed candle rejected" in reason
        for reason in engine.last_reasons
    )


def test_setup_thresholds_bridge_from_typed_config():
    from dataclasses import asdict

    from config import load_config

    class Holder:
        def __init__(self, value):
            self.setup = value

    env = {
        "UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t",
        "TELEGRAM_CHAT_ID": "c",
    }
    config = load_config(env=env)
    bridged = setup_thresholds_from_config(Holder(config.setup))
    assert bridged == SetupThresholds(**asdict(config.setup))
