"""Bullish/bearish breakout setup detection with confirmation/retest.

Rules (completed candles only; the caller passes the completed 1m series):
- The reference level is the extreme of the lookback window that precedes
  the breakout window (never a level the breakout itself created).
- Bullish: a completed candle closes above reference + breakout buffer; then,
  within the retest window, a completed candle trades back to the reference
  zone (low within tolerance of reference) yet closes at/above it; the latest
  close must still hold above the reference. Bearish is the mirror.
- Every candidate carries an explicit entry trigger (the confirming candle's
  close), invalidation (beyond the retest extreme minus/plus buffer) and a
  documented exit rule tied to the reference, plus numeric evidence.
- Detection never consumes forming candles; only the supplied completed list
  is read, and the last candle of that list is the confirming candle.
"""

from __future__ import annotations

import typing

from intelligence.setup_schema import (
    DIRECTION_BULLISH,
    SETUP_BREAKOUT_RETEST,
    SetupCandidate,
    SetupThresholds,
    DetectionOutcome,
)


def _extreme(candles: typing.Sequence[typing.Any], direction: str) -> float | None:
    if not candles:
        return None
    if direction == DIRECTION_BULLISH:
        return max(float(c.high) for c in candles)
    return min(float(c.low) for c in candles)


def detect_breakout_retest(
    candles: typing.Sequence[typing.Any],
    direction: str,
    thresholds: SetupThresholds,
    candidate_id_prefix: str = "breakout",
) -> DetectionOutcome:
    outcome = DetectionOutcome()
    lookback = thresholds.lookback_candles
    confirm_needed = max(thresholds.confirm_candles, 1)
    if len(candles) < lookback + confirm_needed + 1:
        outcome.reasons.append(
            f"insufficient history: {len(candles)} completed candles, need "
            f"{lookback + confirm_needed + 1}"
        )
        return outcome

    # Reference window excludes the detection tail (breakout candle, retest
    # window and confirming candles) so the breakout itself can never define
    # the level it breaks.
    detection_tail = thresholds.max_retest_candles + confirm_needed + 1
    if len(candles) <= detection_tail:
        outcome.reasons.append(
            f"insufficient history: {len(candles)} completed candles, need "
            f"{detection_tail + 1}"
        )
        return outcome
    reference_candles = candles[:-detection_tail][-lookback:]
    reference = _extreme(reference_candles, direction)
    if reference is None:
        outcome.reasons.append("reference window produced no level")
        return outcome

    if direction == DIRECTION_BULLISH:
        breakout_buffer = thresholds.breakout_buffer_points
        breakers = [
            candle
            for candle in candles[-detection_tail:]
            if float(candle.close) > reference + breakout_buffer
        ]
        if not breakers:
            outcome.reasons.append(
                f"no completed candle closed above reference {reference:.2f} "
                f"plus breakout buffer {breakout_buffer:g} points"
            )
            return outcome
        breakout_candle = breakers[0]
        tail = candles[candles.index(breakout_candle) + 1:]
        retest_zone_low = reference - thresholds.retest_tolerance_points
        retest_zone_high = reference + thresholds.retest_tolerance_points
        retest_candidates = [
            candle
            for candle in tail[: thresholds.max_retest_candles]
            if float(candle.low) <= retest_zone_high
            and float(candle.low) >= retest_zone_low - thresholds.retest_tolerance_points
            and float(candle.close) >= reference
        ]
        if not retest_candidates:
            outcome.reasons.append(
                "breakout occurred but no completed candle retested the "
                f"reference zone [{retest_zone_low:.2f}, {retest_zone_high:.2f}] "
                f"and closed at/above it within {thresholds.max_retest_candles} candles"
            )
            return outcome
        confirming_candle = candles[-1]
        if float(confirming_candle.close) < reference:
            outcome.reasons.append(
                "retest completed but the latest completed close fell back "
                "below the broken reference; setup invalidated"
            )
            return outcome
        retest_low = min(float(c.low) for c in retest_candidates)
        invalidation = min(retest_low, reference) - thresholds.rejection_buffer_points
        candidate = SetupCandidate(
            candidate_id=(
                f"{candidate_id_prefix}-bull-{reference:.2f}-"
                f"{breakout_candle.start.isoformat()}"
            ),
            direction=DIRECTION_BULLISH,
            setup_type=SETUP_BREAKOUT_RETEST,
            detected_at=confirming_candle.start,
            reference_level=reference,
            entry_trigger=float(confirming_candle.close),
            invalidation_level=invalidation,
            exit_logic=(
                "Manual exit reference: hold above the broken level "
                f"{reference:.2f}; exit if a completed 1m candle closes below "
                f"{reference:.2f} or the invalidation level "
                f"{invalidation:.2f} trades."
            ),
            evidence=(
                f"breakout candle closed {float(breakout_candle.close):.2f} above "
                f"reference {reference:.2f} by more than "
                f"{breakout_buffer:g} points",
                f"retest candle traded into the reference zone with low "
                f"{retest_low:.2f} and closed at/above the reference",
                f"latest completed close {float(confirming_candle.close):.2f} "
                f"holds above the broken level",
            ),
            expiry=confirming_candle.start + _expiry(thresholds),
            breakout_at=breakout_candle.start,
            retest_price=retest_low,
        )
        outcome.candidate = candidate
        return outcome

    # Bearish mirror.
    breakout_buffer = thresholds.breakout_buffer_points
    breakers = [
        candle
        for candle in candles[-detection_tail:]
        if float(candle.close) < reference - breakout_buffer
    ]
    if not breakers:
        outcome.reasons.append(
            f"no completed candle closed below reference {reference:.2f} minus "
            f"breakout buffer {breakout_buffer:g} points"
        )
        return outcome
    breakout_candle = breakers[0]
    tail = candles[candles.index(breakout_candle) + 1:]
    retest_zone_low = reference - thresholds.retest_tolerance_points
    retest_zone_high = reference + thresholds.retest_tolerance_points
    retest_candidates = [
        candle
        for candle in tail[: thresholds.max_retest_candles]
        if float(candle.high) >= retest_zone_low
        and float(candle.high) <= retest_zone_high + thresholds.retest_tolerance_points
        and float(candle.close) <= reference
    ]
    if not retest_candidates:
        outcome.reasons.append(
            "breakdown occurred but no completed candle retested the "
            f"reference zone [{retest_zone_low:.2f}, {retest_zone_high:.2f}] "
            f"and closed at/below it within {thresholds.max_retest_candles} candles"
        )
        return outcome
    confirming_candle = candles[-1]
    if float(confirming_candle.close) > reference:
        outcome.reasons.append(
            "retest completed but the latest completed close recovered above "
            "the broken reference; setup invalidated"
        )
        return outcome
    retest_high = max(float(c.high) for c in retest_candidates)
    invalidation = max(retest_high, reference) + thresholds.rejection_buffer_points
    candidate = SetupCandidate(
        candidate_id=(
            f"{candidate_id_prefix}-bear-{reference:.2f}-"
            f"{breakout_candle.start.isoformat()}"
        ),
        direction="BEARISH",
        setup_type=SETUP_BREAKOUT_RETEST,
        detected_at=confirming_candle.start,
        reference_level=reference,
        entry_trigger=float(confirming_candle.close),
        invalidation_level=invalidation,
        exit_logic=(
            "Manual exit reference: hold below the broken level "
            f"{reference:.2f}; exit if a completed 1m candle closes above "
            f"{reference:.2f} or the invalidation level {invalidation:.2f} trades."
        ),
        evidence=(
            f"breakdown candle closed {float(breakout_candle.close):.2f} below "
            f"reference {reference:.2f} by more than {breakout_buffer:g} points",
            f"retest candle traded into the reference zone with high "
            f"{retest_high:.2f} and closed at/below the reference",
            f"latest completed close {float(confirming_candle.close):.2f} holds "
            f"below the broken level",
        ),
        expiry=confirming_candle.start + _expiry(thresholds),
        breakout_at=breakout_candle.start,
        retest_price=retest_high,
    )
    outcome.candidate = candidate
    return outcome


def _expiry(thresholds: SetupThresholds):
    from datetime import timedelta

    return timedelta(minutes=thresholds.expiry_minutes)
