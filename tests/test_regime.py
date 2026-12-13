"""Market-regime classifier tests (Phase 5): fixtures for trend, range,
volatility, insufficient data, determinism and hysteresis."""

from __future__ import annotations

import pytest

from features.technical import FeatureResult
from intelligence.market_regime import (
    REGIME_HIGH_VOLATILITY_UNCERTAIN,
    REGIME_INSUFFICIENT_DATA,
    REGIME_RANGING,
    REGIME_TRENDING_BULLISH,
    REGIME_TRENDING_BEARISH,
    MarketRegimeClassifier,
    RegimeInputs,
    RegimeThresholds,
)


def feature(name, value):
    return FeatureResult(name, value, True)


def unavailable_feature(name):
    return FeatureResult(name, None, False, "fixture-unavailable")


def inputs_for(closes, *, expansion=None, expansion_available=True,
               atr=2.0, session_range=60.0, rv=0.4,
               ema=(101.0, 99.0)) -> RegimeInputs:
    return RegimeInputs(
        closes=tuple(closes),
        ema20=feature("ema20", ema[0]) if ema else unavailable_feature("ema20"),
        ema50=feature("ema50", ema[1]) if ema else unavailable_feature("ema50"),
        atr=feature("atr", atr),
        realized_volatility=feature("realized_volatility", rv),
        volatility_expansion=(
            feature("volatility_expansion", expansion)
            if expansion_available
            else unavailable_feature("volatility_expansion")
        ),
        session_range=feature("session_range", session_range),
        swing_levels=feature("swing_levels", {"highs": [], "lows": []}),
    )


def rising_closes(n=40, step=1.0, base=100.0):
    return [base + step * i for i in range(n)]


def falling_closes(n=40, step=1.0, base=200.0):
    return [base - step * i for i in range(n)]


def oscillating_closes(n=40, amplitude=2.0, base=100.0):
    return [base + (amplitude if i % 2 == 0 else -amplitude) for i in range(n)]


def test_thresholds_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        RegimeThresholds(trend_consistency=0.1).validate()
    with pytest.raises(ValueError):
        RegimeThresholds(volatility_expansion_threshold=1.0).validate()
    with pytest.raises(ValueError):
        RegimeThresholds(confirm_cycles=0).validate()


def test_insufficient_data_for_empty_and_short_history():
    classifier = MarketRegimeClassifier(RegimeThresholds(min_candles=30))
    result = classifier.evaluate(inputs_for([]))
    assert result.regime == REGIME_INSUFFICIENT_DATA
    assert "closes_window" in result.data_available
    assert result.data_available["closes_window"] is False
    assert any("required regime inputs" in line for line in result.evidence)

    short = classifier.evaluate(inputs_for(rising_closes(10)))
    assert short.regime == REGIME_INSUFFICIENT_DATA


def test_missing_required_features_block_as_insufficient_data():
    classifier = MarketRegimeClassifier(RegimeThresholds(min_candles=30))
    base = inputs_for(rising_closes())
    blocked = RegimeInputs(
        closes=base.closes,
        ema20=base.ema20,
        ema50=base.ema50,
        atr=base.atr,
        realized_volatility=unavailable_feature("realized_volatility"),
        volatility_expansion=base.volatility_expansion,
        session_range=unavailable_feature("session_range"),
        swing_levels=base.swing_levels,
    )
    result = classifier.evaluate(blocked)
    assert result.regime == REGIME_INSUFFICIENT_DATA
    assert result.data_available["realized_volatility"] is False
    assert result.data_available["session_range"] is False


def test_trending_bullish_and_bearish_classification_with_evidence():
    thresholds = RegimeThresholds(min_candles=30, confirm_cycles=1)
    bullish = MarketRegimeClassifier(thresholds)
    result = bullish.evaluate(inputs_for(rising_closes()))
    assert result.regime == REGIME_TRENDING_BULLISH
    assert any("directional consistency" in line for line in result.evidence)
    assert any("EMA20" in line for line in result.evidence)
    assert result.held_by_hysteresis is False

    bearish = MarketRegimeClassifier(thresholds)
    result = bearish.evaluate(inputs_for(falling_closes(), ema=(99.0, 101.0)))
    assert result.regime == REGIME_TRENDING_BEARISH
    assert any("net move" in line for line in result.evidence)


def test_trending_label_works_without_optional_ema_evidence():
    thresholds = RegimeThresholds(min_candles=30, confirm_cycles=1)
    classifier = MarketRegimeClassifier(thresholds)
    result = classifier.evaluate(inputs_for(rising_closes(), ema=None))
    assert result.regime == REGIME_TRENDING_BULLISH
    assert any("EMA pair unavailable" in line for line in result.evidence)


def test_ranging_classification_for_contained_structure():
    thresholds = RegimeThresholds(min_candles=30, confirm_cycles=1)
    classifier = MarketRegimeClassifier(thresholds)
    # Gentle low-flip drift: net ~0, alternation well below the whipsaw bar.
    deltas = [0.6, 0.6, -0.6, -0.6] * 10
    closes = [100.0]
    for delta in deltas:
        closes.append(closes[-1] + delta)
    result = classifier.evaluate(inputs_for(closes, atr=4.0, expansion=1.0))
    assert result.regime == REGIME_RANGING
    assert any("stays within" in line for line in result.evidence)


def test_volatility_expansion_switches_immediately_on_blowout():
    classifier = MarketRegimeClassifier(RegimeThresholds(min_candles=30))
    classifier.evaluate(inputs_for(rising_closes()))  # establish trending
    result = classifier.evaluate(inputs_for(rising_closes(), expansion=2.4))
    assert result.regime == REGIME_HIGH_VOLATILITY_UNCERTAIN
    assert result.held_by_hysteresis is False
    assert any("immediate volatility-regime switch" in line for line in result.evidence)


def test_moderate_expansion_requires_confirmation_not_instant_flip():
    classifier = MarketRegimeClassifier(
        RegimeThresholds(min_candles=30, confirm_cycles=2)
    )
    classifier.evaluate(inputs_for(rising_closes()))
    first = classifier.evaluate(inputs_for(rising_closes(), expansion=1.6))
    assert first.regime == REGIME_TRENDING_BULLISH
    assert first.held_by_hysteresis is True
    second = classifier.evaluate(inputs_for(rising_closes(), expansion=1.6))
    assert second.regime == REGIME_HIGH_VOLATILITY_UNCERTAIN


def test_whipsaw_signature_maps_to_uncertain_without_expansion():
    classifier = MarketRegimeClassifier(
        RegimeThresholds(min_candles=30, confirm_cycles=1)
    )
    classifier.evaluate(inputs_for(rising_closes()))
    result = classifier.evaluate(inputs_for(oscillating_closes(), atr=6.0,
                                             expansion_available=False))
    assert result.regime == REGIME_HIGH_VOLATILITY_UNCERTAIN
    assert any("whipsaw signature" in line for line in result.evidence)
    assert any("volatility expansion unavailable" in line for line in result.evidence)


def test_trend_exit_is_held_then_confirmed_by_hysteresis():
    classifier = MarketRegimeClassifier(
        RegimeThresholds(min_candles=30, confirm_cycles=2)
    )
    classifier.evaluate(inputs_for(rising_closes()))
    deltas = [0.4, 0.4, -0.4, -0.4] * 10
    closes = [100.0]
    for delta in deltas:
        closes.append(closes[-1] + delta)
    range_inputs = inputs_for(closes, atr=4.0)
    first_exit = classifier.evaluate(range_inputs)
    assert first_exit.regime == REGIME_TRENDING_BULLISH
    assert first_exit.held_by_hysteresis is True
    assert any("held" in line for line in first_exit.evidence)
    second_exit = classifier.evaluate(range_inputs)
    assert second_exit.regime == REGIME_TRENDING_BULLISH  # still pending 2nd of 2
    third_exit = classifier.evaluate(range_inputs)
    assert third_exit.regime == REGIME_RANGING
    assert third_exit.previous_regime == REGIME_TRENDING_BULLISH


def test_direct_trend_flip_demands_surviving_confirmation_window():
    classifier = MarketRegimeClassifier(
        RegimeThresholds(min_candles=30, confirm_cycles=2)
    )
    classifier.evaluate(inputs_for(rising_closes()))
    flip_inputs = inputs_for(falling_closes(), ema=(99.0, 101.0))
    held = classifier.evaluate(flip_inputs)
    assert held.regime == REGIME_TRENDING_BULLISH
    assert any("direct trend flip held" in line for line in held.evidence)
    confirmed = classifier.evaluate(flip_inputs)
    assert confirmed.regime == REGIME_TRENDING_BULLISH  # pending cycles
    confirmed_again = classifier.evaluate(flip_inputs)
    assert confirmed_again.regime == REGIME_TRENDING_BEARISH


def test_evaluation_is_deterministic_for_identical_replays():
    thresholds = RegimeThresholds(min_candles=30, confirm_cycles=2)
    sequence_one = [
        inputs_for(rising_closes()),
        inputs_for(rising_closes(), expansion=1.6),
        inputs_for(rising_closes(), expansion=1.6),
        inputs_for(oscillating_closes(), atr=6.0),
    ]
    sequence_two = [
        inputs_for(rising_closes()),
        inputs_for(rising_closes(), expansion=1.6),
        inputs_for(rising_closes(), expansion=1.6),
        inputs_for(oscillating_closes(), atr=6.0),
    ]
    first_run = [
        result.regime
        for result in (MarketRegimeClassifier(thresholds).evaluate(i)
                       for i in sequence_one)
    ]
    replay = [
        result.regime
        for result in (MarketRegimeClassifier(thresholds).evaluate(i)
                       for i in sequence_two)
    ]
    assert first_run == replay


def test_regime_output_carries_availability_metadata_only():
    classifier = MarketRegimeClassifier(RegimeThresholds(min_candles=30))
    result = classifier.evaluate(inputs_for(rising_closes()))
    assert set(result.data_available) >= {
        "closes_window", "ema20", "ema50", "atr", "realized_volatility",
        "volatility_expansion", "session_range", "swing_levels",
    }
    # The result is a classification: it exposes no signal-like directives.
    assert not hasattr(result, "action")
    assert not hasattr(result, "direction_signal")


def test_regime_inputs_from_parts_maps_feature_snapshot_keys():
    price = {
        "ema20": feature("ema20", 1.0),
        "ema50": feature("ema50", 2.0),
        "atr": feature("atr", 3.0),
        "session_range": feature("session_range", 4.0),
        "swing_levels": feature("swing_levels", {}),
    }
    volatility = {
        "realized_volatility": feature("realized_volatility", 0.5),
        "volatility_expansion": feature("volatility_expansion", 1.2),
    }
    inputs = RegimeInputs.from_parts([1.0, 2.0], price, volatility)
    assert inputs.closes == (1.0, 2.0)
    assert inputs.ema20.value == 1.0
    assert inputs.volatility_expansion.value == 1.2
    assert inputs.session_range.value == 4.0
