"""Opportunity scoring v2: points out of 100, signal quality vs data confidence,
critical inputs, non-overlapping groups, no VWAP, bands and configurability."""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from config import load_config
from features.technical import FeatureResult
from intelligence import opportunity_scoring as scoring
from intelligence.opportunity_scoring import (
    BREAKOUT,
    CRITICAL_COMPONENTS,
    DIRECTION_CE,
    DIRECTION_PE,
    LEG,
    MOMENTUM,
    MTF,
    OPTION,
    PARTICIPATION,
    ROOM,
    STRUCTURE,
    VOLATILITY,
    BreakoutContext,
    LegContext,
    MomentumContext,
    MtfContext,
    OptionQualityContext,
    ParticipationContext,
    RoomContext,
    ScoringSettings,
    ScoringWeights,
    StructureContext,
    VolatilityContext,
    band_for,
    build_scoring_contexts,
    score_opportunity,
    scoring_settings_from_config,
)


def settings(**overrides) -> ScoringSettings:
    params = dict(
        weights=ScoringWeights(), alert_threshold=75.0, min_data_confidence=70.0,
        min_option_contracts=3,
    )
    params.update(overrides)
    return ScoringSettings(**params)


def full_contexts(direction=DIRECTION_CE):
    return dict(
        direction=direction,
        market_context=StructureContext(
            "TRENDING_BULLISH" if direction == DIRECTION_CE else "TRENDING_BEARISH", True
        ),
        breakout_context=BreakoutContext(1.0, "CLEAN_BREAKOUT_RETEST"),
        momentum_features=MomentumContext(1.0, ("EMA20/EMA50", "RSI")),
        leg_context=LegContext("FRESH"),
        room_context=RoomContext(True, room_ratio=3.5, open_room=False, min_ratio=1.0, full_credit_ratio=3.0),
        mtf_context=MtfContext("STRONG"),
        option_context=OptionQualityContext(
            spread_percent=0.0, quote_age_seconds=0.0, delta_abs=0.5, days_to_expiry=5
        ),
        participation_context=ParticipationContext(1.0, 1.0, 1.0, premium_contracts=6),
        volatility_context=VolatilityContext(1.0, True),
    )


def score(direction=DIRECTION_CE, config=None, **overrides):
    contexts = {**full_contexts(direction), **overrides}
    return score_opportunity(config=config or settings(), **contexts)


def test_weights_must_total_100_and_be_non_negative():
    with pytest.raises(ValueError, match="total 100"):
        ScoringWeights(structure=20.0).validate()
    with pytest.raises(ValueError, match="non-negative"):
        ScoringWeights(structure=-1.0, breakout=26.0).validate()
    assert ScoringWeights().total == pytest.approx(100.0)


def test_direction_must_be_ce_or_pe():
    with pytest.raises(ValueError, match="direction"):
        score(direction="BUY")


def test_perfect_evidence_scores_100_with_full_confidence_and_is_eligible():
    result = score()
    assert result.normalized_score == pytest.approx(100.0)
    assert result.signal_quality == result.normalized_score
    assert result.data_confidence == pytest.approx(100.0)
    assert result.band == "HIGH" and result.alert_eligible_by_score
    assert not result.critical_missing and not result.unavailable_components
    assert result.scoring_version == "2.0"


def test_pe_scores_independently_with_mirrored_contexts():
    assert score(DIRECTION_PE).normalized_score == pytest.approx(100.0)
    contrary = score(DIRECTION_PE, market_context=StructureContext("TRENDING_BULLISH", True))
    assert contrary.component_scores[STRUCTURE].earned == 0.0
    assert contrary.normalized_score == pytest.approx(90.0)


def test_missing_inputs_lower_the_score_and_never_renormalise_it_upward():
    """v1 divided by the available weight, so sparse data could look stronger."""
    result = score(participation_context=ParticipationContext(None, None))
    assert PARTICIPATION in result.unavailable_components
    assert result.normalized_score == pytest.approx(90.0)  # 100 - the 10 missing points
    assert result.normalized_score < score().normalized_score
    assert result.data_confidence == pytest.approx(90.0)


def test_signal_quality_and_data_confidence_are_independent():
    weak_but_complete = score(breakout_context=BreakoutContext(0.2), leg_context=LegContext("MATURE"))
    sparse_but_strong = score(
        participation_context=ParticipationContext(None, None),
        volatility_context=VolatilityContext(None, False),
    )
    assert weak_but_complete.data_confidence == pytest.approx(100.0)
    assert weak_but_complete.signal_quality < sparse_but_strong.signal_quality
    assert sparse_but_strong.data_confidence == pytest.approx(85.0)


@pytest.mark.parametrize(
    "override, missing",
    [
        ({"breakout_context": BreakoutContext(None)}, BREAKOUT),
        ({"momentum_features": MomentumContext(None)}, MOMENTUM),
        ({"leg_context": LegContext(None)}, LEG),
        ({"room_context": RoomContext(False)}, ROOM),
        ({"mtf_context": MtfContext(None)}, MTF),
        ({"option_context": OptionQualityContext()}, OPTION),
    ],
)
def test_missing_critical_input_makes_the_opportunity_ineligible_whatever_its_quality(override, missing):
    result = score(**override)
    assert missing in result.critical_missing and missing in CRITICAL_COMPONENTS
    assert result.signal_quality >= 75.0   # still attractive by quality ...
    assert not result.alert_eligible_by_score and not result.coverage_sufficient  # ... but not eligible


def test_non_critical_gaps_reduce_confidence_and_quality_but_not_eligibility_by_themselves():
    gaps = dict(
        market_context=StructureContext(None, False),
        participation_context=ParticipationContext(None, None),
        volatility_context=VolatilityContext(None, False),
    )
    result = score(**gaps)
    assert not result.critical_missing
    assert result.data_confidence == pytest.approx(75.0)
    assert result.normalized_score == pytest.approx(75.0)   # 100 minus the 25 missing points
    assert result.alert_eligible_by_score                    # exactly at the 75 threshold
    assert not score(config=settings(alert_threshold=80.0), **gaps).alert_eligible_by_score


def test_low_data_confidence_blocks_eligibility():
    result = score(
        config=settings(min_data_confidence=95.0),
        participation_context=ParticipationContext(None, None),
    )
    assert result.data_confidence == pytest.approx(90.0)
    assert not result.coverage_sufficient and not result.alert_eligible_by_score


def test_partial_participation_counts_proportionally_in_confidence():
    result = score(participation_context=ParticipationContext(1.0, None, None))
    component = result.component_scores[PARTICIPATION]
    assert component.available and component.confidence == pytest.approx(1 / 3)
    assert result.data_confidence == pytest.approx(100.0 - 10.0 * (2 / 3))


def test_every_component_stays_within_its_range_for_extreme_strengths():
    extremes = [
        dict(breakout_context=BreakoutContext(7.0), momentum_features=MomentumContext(9.0)),
        dict(breakout_context=BreakoutContext(-3.0), momentum_features=MomentumContext(-1.0),
             leg_context=LegContext("EXHAUSTED"), mtf_context=MtfContext("COUNTER_REGIME")),
    ]
    for override in extremes:
        result = score(**override)
        for component in result.component_scores.values():
            assert 0.0 <= component.earned <= component.maximum + 1e-9
        assert 0.0 <= result.normalized_score <= 100.0


def test_leg_maturity_penalises_late_entries():
    values = {m: score(leg_context=LegContext(m)).component_scores[LEG].earned
              for m in ("FRESH", "DEVELOPING", "MATURE", "EXHAUSTED")}
    assert values["FRESH"] > values["DEVELOPING"] > values["MATURE"] > values["EXHAUSTED"] == 0.0


def test_room_component_scales_from_minimum_to_full_credit_and_open_room_is_capped():
    def earned(**kw):
        return score(room_context=RoomContext(True, **kw)).component_scores[ROOM].earned
    assert earned(room_ratio=1.0, min_ratio=1.0, full_credit_ratio=3.0) == pytest.approx(0.0)
    assert earned(room_ratio=2.0, min_ratio=1.0, full_credit_ratio=3.0) == pytest.approx(7.5)
    assert earned(room_ratio=6.0, min_ratio=1.0, full_credit_ratio=3.0) == pytest.approx(15.0)
    assert earned(open_room=True) == pytest.approx(0.85 * 15.0)


def test_timeframe_alignment_orders_strong_above_counter_regime():
    order = [score(mtf_context=MtfContext(a)).component_scores[MTF].earned
             for a in ("STRONG", "PARTIAL", "NEUTRAL", "COUNTER_REGIME")]
    assert order == sorted(order, reverse=True) and order[-1] > 0.0


def test_option_quality_uses_spread_freshness_delta_and_dte():
    def earned(**kw):
        params = dict(spread_percent=0.0, quote_age_seconds=0.0, delta_abs=0.5, days_to_expiry=5)
        params.update(kw)
        return score(option_context=OptionQualityContext(**params)).component_scores[OPTION].earned
    assert earned() == pytest.approx(10.0)
    assert earned(spread_percent=5.0) < earned(spread_percent=1.0) < earned()
    assert earned(quote_age_seconds=10.0) < earned()
    assert earned(delta_abs=0.2) < earned()
    assert earned(days_to_expiry=0) < earned(days_to_expiry=1) < earned()


def test_volatility_suitability_bands_are_graded():
    def strength(ratio):
        return score(volatility_context=VolatilityContext(ratio, True)).component_scores[VOLATILITY].earned
    assert strength(2.5) == 0.0 < strength(1.7) < strength(0.5) < strength(1.0) == 5.0


def test_bands_follow_the_recalibrated_thresholds():
    assert [band_for(v) for v in (100, 85, 84.9, 75, 74.9, 60, 59.9, 0)] == [
        "HIGH", "HIGH", "GOOD", "GOOD", "FAIR", "FAIR", "LOW", "LOW",
    ]
    assert not hasattr(scoring, "BAND_STRONG") and not hasattr(scoring, "BAND_MODERATE")


def test_no_vwap_component_exists():
    result = score()
    assert not any("vwap" in name for name in result.component_scores)
    assert not any("vwap" in line.lower() for line in result.explanations)
    assert not hasattr(scoring, "VwapContext")


def test_weights_are_configurable_without_code_changes():
    heavy = ScoringWeights(structure=0.0, breakout=15.0, momentum=10.0, leg=25.0,
                           room=15.0, mtf=10.0, option=10.0, participation=10.0, volatility=5.0)
    result = score(config=settings(weights=heavy), leg_context=LegContext("MATURE"))
    assert result.component_scores[LEG].maximum == 25.0
    assert result.component_scores[LEG].earned == pytest.approx(0.3 * 25.0)


def test_explanations_state_quality_and_confidence_and_never_claim_probability():
    text = " ".join(score().explanations).lower()
    assert "signal quality" in text and "data confidence" in text
    assert "probability" not in text and "guarantee" not in text


# ------------------------------------------------------------ context assembly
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


@dataclass(frozen=True)
class Snapshot:
    price: dict
    volatility: dict
    chain: Chain


def feature(name, value, available=True):
    return FeatureResult(name, value if available else None, available, "" if available else "missing")


def snapshot_fixture(expansion=True):
    price = {
        "ema20": feature("ema20", 101.0), "ema50": feature("ema50", 100.0),
        "rsi": feature("rsi", 58.0), "atr": feature("atr", 2.0),
    }
    volatility = {"volatility_expansion": feature("volatility_expansion", 1.1, expansion)}
    rows = []
    for index in range(3):
        rows.append(Row(f"CE{index}", "CE", 26000.0, 1000.0, 40.0, 500, 120, 60.0, 2.0))
        rows.append(Row(f"PE{index}", "PE", 26000.0, 1200.0, -30.0, 400, 60, 40.0, -1.0))
    return Snapshot(price, volatility, Chain(tuple(rows)))


def assessment_stub(**kw):
    base = dict(
        breakout=SimpleNamespace(available=True, quality=0.8, classification="CLEAN_BREAKOUT_RETEST"),
        leg=SimpleNamespace(available=True, maturity="DEVELOPING"),
        room=SimpleNamespace(available=True, room_ratio=2.0, open_room=False),
        mtf=SimpleNamespace(alignment="PARTIAL"),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_build_contexts_reads_the_assessment_and_the_selected_contract():
    selection = SimpleNamespace(selected=SimpleNamespace(metrics={
        "spread_percent": 1.5, "quote_age_seconds": 2.0, "delta": -0.45, "days_to_expiry": 3,
    }))
    contexts = build_scoring_contexts(
        DIRECTION_CE, snapshot_fixture(), SimpleNamespace(regime="TRENDING_BULLISH"), [],
        110.0, assessment=assessment_stub(), selection=selection,
        strategy_settings=SimpleNamespace(room_min_ratio=1.0, room_full_credit_ratio=3.0),
    )
    assert contexts["breakout_context"].quality == 0.8
    assert contexts["leg_context"].maturity == "DEVELOPING"
    assert contexts["room_context"].room_ratio == 2.0 and contexts["room_context"].available
    assert contexts["mtf_context"].alignment == "PARTIAL"
    assert contexts["option_context"].delta_abs == pytest.approx(0.45)
    assert contexts["participation_context"].premium_contracts == 3
    assert contexts["participation_context"].oi_alignment is not None
    assert contexts["market_context"].regime == "TRENDING_BULLISH"


def test_build_contexts_without_an_assessment_leaves_critical_groups_unavailable():
    contexts = build_scoring_contexts(
        DIRECTION_CE, snapshot_fixture(), SimpleNamespace(regime="INSUFFICIENT_DATA"), [], None,
    )
    assert contexts["market_context"].regime_available is False
    assert contexts["breakout_context"].quality is None
    assert contexts["leg_context"].maturity is None
    assert contexts["room_context"].available is False
    assert contexts["mtf_context"].alignment is None
    assert contexts["option_context"].spread_percent is None
    result = score_opportunity(config=settings(), **contexts)
    assert set(result.critical_missing) == {BREAKOUT, LEG, ROOM, MTF, OPTION}
    assert not result.alert_eligible_by_score


def test_insufficient_higher_timeframes_are_unavailable_not_neutral():
    contexts = build_scoring_contexts(
        DIRECTION_CE, snapshot_fixture(), SimpleNamespace(regime="RANGING"), [], 100.0,
        assessment=assessment_stub(mtf=SimpleNamespace(alignment="INSUFFICIENT_DATA")),
    )
    assert contexts["mtf_context"].alignment is None


def test_oi_orientation_is_pinned_so_a_change_is_deliberate():
    """OI change cannot tell writing from buying. The bundle treats put OI falling /
    call OI rising as bullish (mirrored for puts) and gives it low weight."""
    snap = snapshot_fixture()
    ce = build_scoring_contexts(DIRECTION_CE, snap, SimpleNamespace(regime="RANGING"), [], 1.0)
    pe = build_scoring_contexts(DIRECTION_PE, snap, SimpleNamespace(regime="RANGING"), [], 1.0)
    # fixture: CE OI +120 total, PE OI -90 total
    assert ce["participation_context"].oi_alignment > 0.5
    assert pe["participation_context"].oi_alignment < 0.5


def test_scoring_settings_bridge_from_typed_config():
    env = {"UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}
    config = load_config(env=env)
    bridged = scoring_settings_from_config(config)
    assert bridged.alert_threshold == config.scoring.alert_threshold
    assert bridged.min_data_confidence == config.scoring.min_data_confidence
    assert bridged.weights.leg == config.scoring.weight_leg
    assert bridged.weights.total == pytest.approx(100.0)
    assert bridged.max_spread_percent == config.options.max_spread_percent
