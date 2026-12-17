"""Failed-breakout/rejection setup detection in both directions.

Rules (completed candles only):
- Bullish rejection (failed breakdown): a completed candle pierces below the
  reference low by at least the rejection buffer yet closes back above the
  reference; optional confirmation requires the following completed candle(s)
  to close at/above the rejection candle's close. Invalidation sits beyond
  the pierced extreme.
- Bearish rejection (failed breakout) mirrors the above at the reference
  high.
- Candidates always carry explicit trigger, invalidation, expiry and numeric
  evidence; borderline pierces (below buffer) and clean breakdowns/breakouts
  are rejected with reasons instead of being forced into setups.
"""

from __future__ import annotations

import typing

from intelligence.setup_schema import (
    SetupCandidate,
    SetupThresholds,
    DetectionOutcome,
    DIRECTION_BULLISH,
    SETUP_FAILED_BREAKOUT_REJECTION,
)


def _reference(candles: typing.Sequence[typing.Any], direction: str) -> float | None:
    if not candles:
        return None
    if direction == DIRECTION_BULLISH:
        return min(float(c.low) for c in candles)
    return max(float(c.high) for c in candles)


def detect_failed_breakout_rejection(
    candles: typing.Sequence[typing.Any],
    direction: str,
    thresholds: SetupThresholds,
    candidate_id_prefix: str = "rejection",
) -> DetectionOutcome:
    outcome = DetectionOutcome()
    lookback = thresholds.lookback_candles
    confirm_needed = max(thresholds.confirm_candles, 1)
    detection_tail = confirm_needed + 1
    required_history = detection_tail + lookback + 1
    if len(candles) < required_history:
        outcome.reasons.append(
            f"insufficient history: {len(candles)} completed candles, need "
            f"{required_history}"
        )
        return outcome

    # Reference excludes the rejection candle and its confirming candles so
    # the pierce itself can never define the defended level.
    reference_candles = candles[:-detection_tail][-lookback:]
    reference = _reference(reference_candles, direction)
    if reference is None:
        outcome.reasons.append("reference window produced no level")
        return outcome
    buffer = thresholds.rejection_buffer_points

    best = None
    rejection_index = len(candles) - detection_tail
    rejection_candle = candles[rejection_index]
    following = candles[rejection_index + 1 :]
    if len(following) >= confirm_needed:
        if direction == DIRECTION_BULLISH:
            pierced = reference - float(rejection_candle.low)
            if pierced >= buffer and float(rejection_candle.close) > reference:
                confirmed = all(
                    float(fc.close) >= float(rejection_candle.close)
                    for fc in following[:confirm_needed]
                )
                if confirmed:
                    best = (rejection_candle, pierced, float(rejection_candle.low))
        else:
            pierced = float(rejection_candle.high) - reference
            if pierced >= buffer and float(rejection_candle.close) < reference:
                confirmed = all(
                    float(fc.close) <= float(rejection_candle.close)
                    for fc in following[:confirm_needed]
                )
                if confirmed:
                    best = (rejection_candle, pierced, float(rejection_candle.high))

    if best is None:
        outcome.reasons.append(
            f"no completed candle rejected the reference {reference:.2f} by at "
            f"least {buffer:g} points and closed back on the safe side with "
            f"{confirm_needed} confirming candle(s)"
        )
        return outcome

    rejection_candle, pierced, extreme = best
    confirming_candle = candles[-1]
    if direction == DIRECTION_BULLISH:
        invalidation = extreme - buffer
        exit_logic = (
            "Manual exit reference: hold above the defended level "
            f"{reference:.2f}; exit if a completed 1m candle closes below it "
            f"or the invalidation level {invalidation:.2f} trades."
        )
        evidence = (
            f"breakdown pierced reference low {reference:.2f} by "
            f"{pierced:.2f} points (candle low {extreme:.2f}) but closed back "
            f"above the reference at {float(rejection_candle.close):.2f}",
            f"{confirm_needed} following completed candle(s) closed at/above "
            f"the rejection close, confirming the failure",
        )
    else:
        invalidation = extreme + buffer
        exit_logic = (
            "Manual exit reference: hold below the defended level "
            f"{reference:.2f}; exit if a completed 1m candle closes above it "
            f"or the invalidation level {invalidation:.2f} trades."
        )
        evidence = (
            f"breakout pierced reference high {reference:.2f} by "
            f"{pierced:.2f} points (candle high {extreme:.2f}) but closed back "
            f"below the reference at {float(rejection_candle.close):.2f}",
            f"{confirm_needed} following completed candle(s) closed at/below "
            f"the rejection close, confirming the failure",
        )

    outcome.candidate = SetupCandidate(
        candidate_id=(
            f"{candidate_id_prefix}-{'bull' if direction == DIRECTION_BULLISH else 'bear'}-"
            f"{reference:.2f}-{rejection_candle.start.isoformat()}"
        ),
        direction=direction,
        setup_type=SETUP_FAILED_BREAKOUT_REJECTION,
        detected_at=confirming_candle.start,
        reference_level=reference,
        entry_trigger=float(confirming_candle.close),
        invalidation_level=invalidation,
        exit_logic=exit_logic,
        evidence=evidence,
        expiry=confirming_candle.start + _expiry(thresholds),
        breakout_at=rejection_candle.start,
        retest_price=extreme,
    )
    return outcome


def _expiry(thresholds: SetupThresholds):
    from datetime import timedelta

    return timedelta(minutes=thresholds.expiry_minutes)
