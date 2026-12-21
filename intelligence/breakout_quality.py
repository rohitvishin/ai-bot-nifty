"""Breakout / retest quality on top of the existing setup candidates.

The setup engine decides that a breakout-and-retest (or a failed-breakout
rejection) exists. This module judges how good it is and whether it is still
valid at the moment an alert would be sent.

Classes
-------
CLEAN_BREAKOUT_RETEST   decisive breakout candle, retest held, level intact
WEAK_BREAKOUT           breakout candle body below `breakout_weak_body_atr` x ATR
LATE_CONTINUATION       entered long after the break or far beyond the level
REVERSAL_REJECTION      failed-breakout rejection setup (a reversal by nature)
FAILED_BREAKOUT         a completed 1m candle closed back through the level
                        (or spot sits back through it); hard reject
IMMEDIATE_REJECTION     the same reclaim within three candles of the breakout

A reclaim is exactly the condition the alert's own exit rule triggers on
("exit if a completed 1m candle closes back through the level"). The test is
deliberately strict (no tolerance) so that it matches the tracker, and an alert
is never sent for a setup whose exit rule has already fired.
"""
from __future__ import annotations

import datetime as dt
import math
import typing
from dataclasses import dataclass

from intelligence.strategy_settings import StrategySettings

CLEAN = "CLEAN_BREAKOUT_RETEST"
WEAK = "WEAK_BREAKOUT"
LATE = "LATE_CONTINUATION"
REVERSAL = "REVERSAL_REJECTION"
FAILED = "FAILED_BREAKOUT"
IMMEDIATE = "IMMEDIATE_REJECTION"

MINUTE = dt.timedelta(minutes=1)


@dataclass(frozen=True)
class BreakoutAssessment:
    available: bool
    reason: str
    classification: str | None = None
    quality: float | None = None  # 0..1
    reclaimed: bool = False
    reject: bool = False
    reject_reason: str = ""
    breakout_body_atr: float | None = None
    extension_atr: float | None = None
    seconds_since_breakout: float | None = None
    evidence: tuple[str, ...] = ()


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def assess_breakout(
    candidate: typing.Any,
    candles_1m: typing.Sequence[typing.Any],
    spot: float | None,
    atr: float | None,
    now: dt.datetime,
    settings: StrategySettings,
) -> BreakoutAssessment:
    if candidate is None:
        return BreakoutAssessment(False, "no setup candidate")
    if not atr or atr <= 0 or not math.isfinite(atr) or spot is None or spot <= 0:
        return BreakoutAssessment(False, "ATR or spot unavailable")
    bullish = candidate.direction == "BULLISH"
    sign = 1.0 if bullish else -1.0
    reference = float(candidate.reference_level)
    breakout_at = getattr(candidate, "breakout_at", None)
    is_reversal = candidate.setup_type == "FAILED_BREAKOUT_REJECTION"
    evidence: list[str] = []

    after = [
        c for c in candles_1m
        if isinstance(breakout_at, dt.datetime) and c.start > breakout_at
    ]
    reclaim_candle_index = None
    for index, candle in enumerate(after, start=1):
        if sign * (float(candle.close) - reference) < 0:
            reclaim_candle_index = index
            break
    spot_back = sign * (spot - reference) < 0
    if reclaim_candle_index is not None or spot_back:
        immediate = reclaim_candle_index is not None and reclaim_candle_index <= 3
        classification = IMMEDIATE if immediate else FAILED
        where = (
            f"a completed 1m candle closed back through {reference:g}"
            if reclaim_candle_index is not None
            else f"spot {spot:g} is back through {reference:g}"
        )
        return BreakoutAssessment(
            True, f"{classification}: {where}", classification, 0.0,
            reclaimed=True, reject=True,
            reject_reason=f"breakout level reclaimed: {where}",
            evidence=(where,),
        )

    breakout_candle = None
    if isinstance(breakout_at, dt.datetime):
        breakout_candle = next((c for c in candles_1m if c.start == breakout_at), None)
    body_atr = None
    if breakout_candle is not None:
        body_atr = abs(float(breakout_candle.close) - float(breakout_candle.open)) / atr
        evidence.append(f"breakout candle body {body_atr:.2f} ATR")
    seconds = None
    if isinstance(breakout_at, dt.datetime):
        seconds = (now - (breakout_at + MINUTE)).total_seconds()
    extension_atr = sign * (spot - reference) / atr
    retest = getattr(candidate, "retest_price", None)
    tightness = 0.5
    if retest is not None:
        shortfall = max(0.0, -sign * (float(retest) - reference))
        tightness = 1.0 - _clamp01(shortfall / (0.5 * atr))
        evidence.append(f"retest held within {shortfall:.1f} points of the level")

    if is_reversal:
        pierce = 0.0
        if retest is not None:
            pierce = max(0.0, -sign * (float(retest) - reference))
        confirmed = bool(after)
        quality = 0.5 + 0.3 * _clamp01(pierce / atr) + 0.2 * (1.0 if confirmed else 0.0)
        evidence.append(f"rejection probe {pierce:.1f} points beyond the level")
        return BreakoutAssessment(
            True, f"{REVERSAL}: quality {quality:.2f}", REVERSAL, round(quality, 3),
            breakout_body_atr=body_atr, extension_atr=round(extension_atr, 3),
            seconds_since_breakout=seconds, evidence=tuple(evidence),
        )

    late = (
        (seconds is not None and seconds > settings.breakout_late_seconds)
        or extension_atr > settings.breakout_late_extension_atr
    )
    if late:
        classification, quality = LATE, 0.4
        evidence.append(
            f"late: {0 if seconds is None else seconds:.0f}s after the break, "
            f"{extension_atr:.2f} ATR beyond the level"
        )
    elif body_atr is not None and body_atr < settings.breakout_weak_body_atr:
        classification, quality = WEAK, 0.4
    else:
        body_score = 0.5 if body_atr is None else _clamp01(body_atr / 1.0)
        classification = CLEAN
        quality = 0.6 + 0.2 * body_score + 0.2 * tightness
    return BreakoutAssessment(
        True, f"{classification}: quality {quality:.2f}", classification,
        round(quality, 3), breakout_body_atr=None if body_atr is None else round(body_atr, 3),
        extension_atr=round(extension_atr, 3), seconds_since_breakout=seconds,
        evidence=tuple(evidence),
    )
