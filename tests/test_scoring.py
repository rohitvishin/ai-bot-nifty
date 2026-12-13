"""Opportunity-scoring tests (Phase 7): full/partial/no data, conflicting
evidence, boundaries, CE/PE independence, coverage policy and configurability."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, make_dataclass
from zoneinfo import ZoneInfo

import pytest

from config import load_config
from features.technical import FeatureResult
from intelligence.opportunity_scoring import (
    BAND_MODERATE,
    BAND_POOR,
    BAND_STRONG,
    BAND_WEAK,
    DIRECTION_CE,
    DIRECTION_PE,
    MOMENTUM,
    OPTION_PREMIUM,
    PARTICIPATION,
    STRUCTURE,
    SETUP,
    VOLATILITY,
    VWAP_LOCATION,
    MomentumContext,
    OptionConfirmationContext,
    OpportunityScore,
    ParticipationContext,
    ScoringSettings,
    ScoringWeights,
    StructureContext,
    VolatilityContext,
    VwapContext,
    band_for,
    build_scoring_contexts,
    score_opportunity,
    scoring_settings_from_config,
)

ZONE = ZoneInfo("Asia/Kolkata")


def settings(**overrides) -> ScoringSettings:
    params = dict(
        weights=ScoringWeights(),
        alert_threshold=75.0,
        min_coverage_percent=70.0,
        min_option_contracts=3,
    )
    params.update(overrides)
    return ScoringSettings(**params)


@dataclass(frozen=True)
class StubCandidate:
    direction: str
    setup_type: str
    reference_level: float
    entry_trigger: float
    invalidation_level: float
    detected_at: object = None
    expiry: object = None


def full_contexts(direction=DIRECTION_CE, *, setup=True):
    return dict(
        direction=direction,
        market_context=StructureContext(
            regime=(
                "TRENDING_BULLISH" if direction == DIRECTION_CE
                else "TRENDING_BEARISH"
            ),
            regime_available=True,
            range_position=1.0 if direction == DIRECTION_CE else 0.0,
            range_position_available=True,
        ),
        setup_candidate=(
            StubCandidate(
                direction="BULLISH" if direction == DIRECTION_CE else "BEARISH",
                setup_type="BREAKOUT_RETEST",
                reference_level=100.0,
                entry_trigger=110.0,
                invalidation_level=95.0,
            )
            if setup
            else None
        ),
        momentum_features=MomentumContext(
            direction_agreement=1.0,
            contributing_indicators=("EMA20/EMA50", "RSI"),
        ),
        option_confirmation=OptionConfirmationContext(
            premium_alignment=1.0, contracts_covered=6,
        ),
        vwap_context=VwapContext(
            vwap_offset=1.0 if direction == DIRECTION_CE else -1.0,
        ),
        participation_context=ParticipationContext(
            oi_alignment=1.0, volume_alignment=1.0,
        ),
        volatility_context=VolatilityContext(
            expansion_ratio=1.0, expansion_available=True,
        ),
    )


def score(direction=DIRECTION_CE, contexts=None, config=None, **overrides):
    contexts = contexts or full_contexts(direction)
    contexts = {**contexts, **overrides}
    return score_opportunity(
        direction=contexts["direction"],
        market_context=contexts["market_context"],
        setup_candidate=contexts["setup_candidate"],
        momentum_features=contexts["momentum_features"],
        option_confirmation=contexts["option_confirmation"],
        vwap_context=contexts["vwap_context"],
        participation_context=contexts["participation_context"],
        volatility_context=contexts["volatility_context"],
        config=config or settings(),
    )


def test_weights_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        ScoringWeights(structure_regime=-1).validate()
    with pytest.raises(ValueError):
        ScoringWeights(
            structure_regime=0, setup_quality=0, momentum=0, option_premium=0,
            vwap_location=0, participation=0, volatility_suitability=0,
        ).validate()


def test_direction_must_be_ce_or_pe():
    with pytest.raises(ValueError):
        score(direction="XX")


def test_full_data_scores_ce_at_maximum_with_all_components():
    result = score(DIRECTION_CE)
    assert isinstance(result, OpportunityScore)
    assert result.raw_score == pytest.approx(100.0)
    assert result.available_weight == pytest.approx(100.0)
    assert result.normalized_score == pytest.approx(100.0)
    assert result.band == BAND_STRONG
    assert result.coverage_percent == pytest.approx(100.0)
    assert result.unavailable_components == []
    assert result.coverage_sufficient is True
    assert result.alert_eligible_by_score is True
    assert result.scoring_version == "1.0"
    for name, component in result.component_scores.items():
        assert component.available and component.earned == pytest.approx(component.maximum)
    assert {name for name in result.component_scores} == {
        STRUCTURE, SETUP, MOMENTUM, OPTION_PREMIUM, VWAP_LOCATION,
        PARTICIPATION, VOLATILITY,
    }


def test_pe_scores_independently_with_mirrored_full_contexts():
    result = score(DIRECTION_PE)
    assert result.direction == DIRECTION_PE
    assert result.normalized_score == pytest.approx(100.0)
    assert result.band == BAND_STRONG
    assert result.alert_eligible_by_score is True
    ce_result = score(DIRECTION_CE)
    pe_lines = " ".join(result.explanations)
    ce_lines = " ".join(ce_result.explanations)
    assert "TRENDING_BEARISH" in pe_lines and "TRENDING_BEARISH" not in ce_lines
    assert "TRENDING_BULLISH" in ce_lines and "TRENDING_BULLISH" not in pe_lines



def test_partial_data_excludes_unavailable_from_denominator_and_lists_them():
    contexts = full_contexts(DIRECTION_CE)
    contexts["vwap_context"] = VwapContext(vwap_offset=None)
    contexts["volatility_context"] = VolatilityContext(
        expansion_ratio=None, expansion_available=False
    )
    result = score(DIRECTION_CE, contexts=contexts)
    assert set(result.unavailable_components) == {VWAP_LOCATION, VOLATILITY}
    assert result.available_weight == pytest.approx(85.0)
    assert result.raw_score == pytest.approx(85.0)
    assert result.normalized_score == pytest.approx(100.0)
    assert result.coverage_percent == pytest.approx(85.0)
    assert result.coverage_sufficient is True
    assert result.alert_eligible_by_score is True
    assert result.component_scores[VWAP_LOCATION].earned == 0.0
    assert result.component_scores[VWAP_LOCATION].available is False


def test_low_coverage_blocks_eligibility_even_at_full_normalized_score():
    contexts = full_contexts(DIRECTION_CE)
    contexts["vwap_context"] = VwapContext(vwap_offset=None)
    contexts["volatility_context"] = VolatilityContext(
        expansion_ratio=None, expansion_available=False
    )
    strict = settings(min_coverage_percent=90.0)
    result = score(DIRECTION_CE, contexts=contexts, config=strict)
    assert result.coverage_sufficient is False
    assert result.alert_eligible_by_score is False
    assert result.normalized_score == pytest.approx(100.0)


def test_no_data_yields_zero_defined_normalized_score_and_poor_band():
    contexts = dict(
        direction=DIRECTION_CE,
        market_context=StructureContext(
            regime=None, regime_available=False,
            range_position=None, range_position_available=False,
        ),
        setup_candidate=None,
        momentum_features=MomentumContext(
            direction_agreement=None, contributing_indicators=()
        ),
        option_confirmation=OptionConfirmationContext(
            premium_alignment=None, contracts_covered=0
        ),
        vwap_context=VwapContext(vwap_offset=None),
        participation_context=ParticipationContext(
            oi_alignment=None, volume_alignment=None
        ),
        volatility_context=VolatilityContext(
            expansion_ratio=None, expansion_available=False
        ),
    )
    result = score(DIRECTION_CE, contexts=contexts)
    assert result.raw_score == 0.0
    assert result.available_weight == 0.0
    assert result.normalized_score == 0.0
    assert result.band == BAND_POOR
    assert result.coverage_percent == 0.0
    assert result.coverage_sufficient is False
    assert result.alert_eligible_by_score is False
    assert set(result.unavailable_components) == {
        STRUCTURE, SETUP, MOMENTUM, OPTION_PREMIUM, VWAP_LOCATION,
        PARTICIPATION, VOLATILITY,
    }


def test_conflicting_evidence_scores_zero_for_contradicting_components_only():
    contexts = full_contexts(DIRECTION_CE)
    contexts["momentum_features"] = MomentumContext(
        direction_agreement=0.0,
        contributing_indicators=("EMA20/EMA50", "RSI"),
    )
    contexts["market_context"] = StructureContext(
        regime="TRENDING_BEARISH", regime_available=True,
        range_position=None, range_position_available=False,
    )
    result = score(DIRECTION_CE, contexts=contexts)
    assert result.component_scores[MOMENTUM].earned == pytest.approx(0.0)
    assert result.component_scores[STRUCTURE].earned == pytest.approx(0.0)
    assert result.component_scores[SETUP].earned > 0
    assert result.normalized_score < 100.0
    assert any("contrary" in line for line in result.explanations)


def test_partial_strength_scoring_is_proportional_not_binary():
    contexts = full_contexts(DIRECTION_CE)
    contexts["momentum_features"] = MomentumContext(
        direction_agreement=0.5,
        contributing_indicators=("EMA20/EMA50",),
    )
    result = score(DIRECTION_CE, contexts=contexts)
    assert result.component_scores[MOMENTUM].earned == pytest.approx(0.5 * 15.0)
    assert result.normalized_score == pytest.approx((100.0 - 7.5) / 100.0 * 100.0)


def test_band_boundaries_follow_documented_thresholds():
    assert band_for(100.0) == BAND_STRONG
    assert band_for(75.0) == BAND_STRONG
    assert band_for(74.9) == BAND_MODERATE
    assert band_for(60.0) == BAND_MODERATE
    assert band_for(59.9) == BAND_WEAK
    assert band_for(45.0) == BAND_WEAK
    assert band_for(44.9) == BAND_POOR
    assert band_for(0.0) == BAND_POOR


def test_normalized_score_stays_within_documented_range_for_strength_extremes():
    weak = score(
        DIRECTION_CE,
        momentum_features=MomentumContext(0.0, ()),
        option_confirmation=OptionConfirmationContext(0.0, 6),
        participation_context=ParticipationContext(0.0, 0.0),
        vwap_context=VwapContext(vwap_offset=-1.0),
        volatility_context=VolatilityContext(2.5, True),
        market_context=StructureContext(
            "TRENDING_BEARISH", True, 0.0, True
        ),
        setup_candidate=None,
    )
    assert 0.0 <= weak.normalized_score <= 100.0
    assert weak.band == BAND_POOR
    assert weak.raw_score == pytest.approx(0.0)


def test_option_premium_component_requires_minimum_contract_coverage():
    contexts = full_contexts(DIRECTION_CE)
    contexts["option_confirmation"] = OptionConfirmationContext(
        premium_alignment=1.0, contracts_covered=2
    )
    result = score(DIRECTION_CE, contexts=contexts)
    assert OPTION_PREMIUM in result.unavailable_components
    assert result.component_scores[OPTION_PREMIUM].available is False


def test_volatility_suitability_bands_are_graded():
    def vol_score(ratio):
        return score(
            DIRECTION_CE,
            volatility_context=VolatilityContext(ratio, True),
        ).component_scores[VOLATILITY].earned

    assert vol_score(1.0) == pytest.approx(5.0)
    assert vol_score(1.6) == pytest.approx(0.4 * 5.0)
    assert vol_score(2.2) == pytest.approx(0.0)
    assert vol_score(0.5) == pytest.approx(0.5 * 5.0)


def test_weights_are_configurable_without_code_changes():
    custom = settings(
        weights=ScoringWeights(
            structure_regime=30.0, setup_quality=20.0, momentum=10.0,
            option_premium=15.0, vwap_location=10.0, participation=10.0,
            volatility_suitability=5.0,
        )
    )
    result = score(DIRECTION_CE, config=custom)
    assert result.component_scores[STRUCTURE].maximum == 30.0
    assert result.component_scores[MOMENTUM].maximum == 10.0
    assert result.raw_score == pytest.approx(100.0)


def test_correlated_indicator_bundle_counts_once():
    contexts = full_contexts(DIRECTION_CE)
    contexts["momentum_features"] = MomentumContext(
        direction_agreement=0.8,
        contributing_indicators=("EMA20/EMA50", "RSI"),
    )
    result = score(DIRECTION_CE, contexts=contexts)
    component = result.component_scores[MOMENTUM]
    assert component.earned == pytest.approx(0.8 * 15.0)
    assert "counted once" in component.detail


def test_score_never_claims_win_probability_and_explains_itself():
    result = score(DIRECTION_CE)
    joined = " ".join(result.explanations).lower()
    assert "probability" not in joined
    assert "normalized" in joined
    assert "coverage" in joined


# ------------------------------------------------- runtime context assembly
@dataclass(frozen=True)
class Row:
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
class Chain:
    strikes: tuple
    pcr: object = None
    ce_oi_total: float | None = None
    pe_oi_total: float | None = None
    coverage: dict = None


@dataclass(frozen=True)
class Snapshot:
    price: dict
    volatility: dict
    chain: Chain


@dataclass(frozen=True)
class RegimeResultStub:
    regime: str


def feature(name, value, available=True):
    return FeatureResult(name, value if available else None, available,
                         "" if available else "fixture-missing")


def snapshot_fixture(*, vwap=True, expansion=True):
    price = {
        "ema20": feature("ema20", 101.0),
        "ema50": feature("ema50", 100.0),
        "rsi": feature("rsi", 58.0),
        "atr": feature("atr", 2.0),
        "vwap": feature("vwap", 100.5 if vwap else None, vwap),
        "session_high": feature("session_high", 112.0),
        "session_low": feature("session_low", 98.0),
        "session_range": feature("session_range", 14.0),
        "swing_levels": feature("swing_levels", {"highs": [], "lows": []}),
        "prior_close": feature("prior_close", 99.0),
    }
    volatility = {
        "realized_volatility": feature("realized_volatility", 0.4),
        "volatility_expansion": feature(
            "volatility_expansion", 1.1 if expansion else None, expansion
        ),
    }
    rows = []
    for index in range(3):
        rows.append(Row(f"CE{index}", "CE", 26000.0, 1000.0, 40.0, 500, 120, 60.0, 2.0))
        rows.append(Row(f"PE{index}", "PE", 26000.0, 1200.0, -30.0, 400, 60, 40.0, -1.0))
    return Snapshot(price=price, volatility=volatility, chain=Chain(tuple(rows)))


def candidate_fixture(direction_word):
    return StubCandidate(
        direction=direction_word,
        setup_type="BREAKOUT_RETEST",
        reference_level=100.0,
        entry_trigger=110.0,
        invalidation_level=95.0,
        detected_at=dt.datetime(2026, 12, 15, 10, 0, tzinfo=ZONE),
        expiry=dt.datetime(2026, 12, 15, 10, 45, tzinfo=ZONE),
    )


def test_build_scoring_contexts_ce_uses_bullish_candidate_and_ce_side_chain():
    snapshot = snapshot_fixture()
    contexts = build_scoring_contexts(
        DIRECTION_CE, snapshot, RegimeResultStub("TRENDING_BULLISH"),
        [candidate_fixture("BEARISH"), candidate_fixture("BULLISH")],
        last_close=110.0,
    )
    assert contexts["setup_candidate"].setup_type == "BREAKOUT_RETEST"
    assert contexts["setup_candidate"].direction == "BULLISH"
    assert contexts["market_context"].regime == "TRENDING_BULLISH"
    assert contexts["market_context"].range_position_available is True
    assert 0.0 <= contexts["market_context"].range_position <= 1.0
    assert contexts["momentum_features"].direction_agreement > 0.5
    assert contexts["option_confirmation"].contracts_covered == 3
    assert contexts["option_confirmation"].premium_alignment > 0.5
    assert contexts["vwap_context"].vwap_offset > 0.0
    assert contexts["volatility_context"].expansion_available is True
    assert contexts["participation_context"].oi_alignment is not None


def test_build_scoring_contexts_pe_flips_side_selection_and_offset_orientation():
    snapshot = snapshot_fixture()
    contexts_pe = build_scoring_contexts(
        DIRECTION_PE, snapshot, RegimeResultStub("TRENDING_BEARISH"),
        [candidate_fixture("BEARISH")], last_close=99.0,
    )
    assert contexts_pe["setup_candidate"].direction == "BEARISH"
    # PE side rows have negative premium change -> low alignment strength.
    assert contexts_pe["option_confirmation"].premium_alignment < 0.5
    # Close below VWAP with a bearish orientation still yields a usable offset.
    assert contexts_pe["vwap_context"].vwap_offset is not None


def test_build_scoring_contexts_marks_unavailable_inputs():
    snapshot = snapshot_fixture(vwap=False, expansion=False)
    snapshot.price["ema20"] = feature("ema20", None, False)
    snapshot.price["rsi"] = feature("rsi", None, False)
    contexts = build_scoring_contexts(
        DIRECTION_CE, snapshot, RegimeResultStub("INSUFFICIENT_DATA"),
        [], last_close=None,
    )
    assert contexts["market_context"].regime_available is False
    assert contexts["market_context"].range_position_available is False
    assert contexts["momentum_features"].direction_agreement is None  # no indicator available
    assert contexts["vwap_context"].vwap_offset is None
    assert contexts["volatility_context"].expansion_available is False
    assert contexts["setup_candidate"] is None


def test_scoring_settings_bridge_from_typed_config():
    class Holder:
        def __init__(self, value):
            self.scoring = value

    env = {
        "UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t",
        "TELEGRAM_CHAT_ID": "c",
    }
    config = load_config(env=env)
    bridged = scoring_settings_from_config(Holder(config.scoring))
    assert bridged.alert_threshold == config.scoring.alert_threshold
    assert bridged.min_coverage_percent == config.scoring.min_coverage_percent
    assert bridged.weights.structure_regime == config.scoring.weight_structure
    assert bridged.weights.total == pytest.approx(100.0)
