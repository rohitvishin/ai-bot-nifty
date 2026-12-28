"""Leg maturity: how much of the current directional move has already happened.

The leg is the move that ends at the signal (start found by the existing
`find_leg_start` reversal rule on 1m candles; today's 5m candles are the
fallback after a mid-session restart). From it the module measures the move
in points and ATR, the stretch from EMA20, duration, candle count and whether
the leg is accelerating or decelerating, plus signs of exhaustion in the most
recent candles.

Classification combines several inputs and is never a single threshold:

  base (leg move in ATR): <developing 0, <mature 1, <exhausted 2, otherwise 3
  +1 when spot is stretched from EMA20 by `ema_stretch_atr`
  +1 when the latest candles show exhaustion (see below)
  +1 when the remaining room to the next opposing level is short
  -1 when room is ample, no exhaustion shows and 5m/15m both agree

  0 FRESH, 1 DEVELOPING, 2 MATURE, 3 EXHAUSTED

EXHAUSTED requires evidence beyond size: short room, exhaustion behaviour or
an invalidated breakout structure. A large leg with intact room and structure
is capped at MATURE, which carries a score penalty but no rejection. This is
deliberate: large legs sometimes continue, so size alone must not reject.

Exhaustion signs (latest completed 1m candles, in the trade direction):
  deceleration: the last 5 candles net less than 35% of the previous 5
  rejection: the newest candle has a wick against the move of at least 60% of
             its range, with a range of at least half an ATR
  reversal: the last 3 candles net at least 0.75 ATR against the move
Two signs, or a reversal, set the exhaustion flag.
"""
from __future__ import annotations

import datetime as dt
import math
import typing
from dataclasses import dataclass

from intelligence.strategy_settings import StrategySettings
from signals.entry_metrics import find_leg_start

FRESH = "FRESH"
DEVELOPING = "DEVELOPING"
MATURE = "MATURE"
EXHAUSTED = "EXHAUSTED"
_CLASSES = (FRESH, DEVELOPING, MATURE, EXHAUSTED)

ACCELERATING = "ACCELERATING"
STEADY = "STEADY"
DECELERATING = "DECELERATING"


@dataclass(frozen=True)
class LegAssessment:
    available: bool
    reason: str
    maturity: str | None = None
    direction: str | None = None
    leg_source: str | None = None  # "1m" or "5m"
    leg_start_time: dt.datetime | None = None
    leg_start_price: float | None = None
    leg_move_points: float | None = None
    leg_move_atr: float | None = None
    ema20_distance_atr: float | None = None
    duration_minutes: float | None = None
    candle_count: int | None = None
    pace: str | None = None
    exhaustion_signs: tuple[str, ...] = ()
    exhaustion_flag: bool = False
    points: int | None = None
    reject: bool = False
    reject_reason: str = ""


def _sign(direction: str) -> float:
    return 1.0 if direction == "BULLISH" else -1.0


def exhaustion_signs(
    candles: typing.Sequence[typing.Any], direction: str, atr: float
) -> tuple[tuple[str, ...], bool]:
    """Signs of a stalling or reversing move in the latest completed candles."""
    sign = _sign(direction)
    signs: list[str] = []
    reversal = False
    recent = list(candles)[-10:]
    if len(recent) >= 10:
        prior_net = sign * (float(recent[4].close) - float(recent[0].open))
        last_net = sign * (float(recent[9].close) - float(recent[5].open))
        if prior_net > 0 and last_net < 0.35 * prior_net:
            signs.append(
                f"deceleration: last 5 candles netted {last_net:.1f} vs "
                f"{prior_net:.1f} in the previous 5"
            )
    if recent:
        last = recent[-1]
        span = float(last.high) - float(last.low)
        if span >= 0.5 * atr:
            wick = (
                float(last.high) - max(float(last.open), float(last.close))
                if sign > 0
                else min(float(last.open), float(last.close)) - float(last.low)
            )
            if wick >= 0.6 * span:
                signs.append(
                    f"rejection wick of {wick:.1f} points ({wick / span:.0%} of the "
                    "latest candle range)"
                )
    if len(recent) >= 3:
        against = -sign * (float(recent[-1].close) - float(recent[-3].open))
        if against >= 0.75 * atr:
            signs.append(f"reversal: last 3 candles moved {against:.1f} points against the leg")
            reversal = True
    return tuple(signs), (len(signs) >= 2 or reversal)


def _pace(leg_candles: typing.Sequence[typing.Any], sign: float) -> str | None:
    n = len(leg_candles)
    if n < 6:
        return None
    third = n // 3
    early = leg_candles[:third]
    late = leg_candles[-third:]
    early_speed = sign * (float(early[-1].close) - float(early[0].open)) / third
    late_speed = sign * (float(late[-1].close) - float(late[0].open)) / third
    if early_speed <= 0:
        return STEADY
    ratio = late_speed / early_speed
    if ratio > 1.3:
        return ACCELERATING
    if ratio < 0.5:
        return DECELERATING
    return STEADY


def assess_leg(
    direction: str,
    candles_1m: typing.Sequence[typing.Any],
    candles_5m_today: typing.Sequence[typing.Any],
    spot: float | None,
    atr: float | None,
    ema20: float | None,
    signal_at: dt.datetime,
    session_open: dt.time,
    settings: StrategySettings,
    room: typing.Any | None = None,
    mtf: typing.Any | None = None,
    structure_invalid: bool = False,
) -> LegAssessment:
    """Classify the maturity of the leg that ends at `signal_at`."""
    if direction not in ("BULLISH", "BEARISH"):
        raise ValueError("direction must be BULLISH or BEARISH")
    if not atr or atr <= 0 or not math.isfinite(atr):
        return LegAssessment(False, "ATR unavailable; leg cannot be normalised")
    if spot is None or spot <= 0:
        return LegAssessment(False, "spot unavailable")
    sign = _sign(direction)

    source = "1m"
    retracement = settings.leg_max_retracement or None  # 0 = plain zigzag
    leg = find_leg_start(
        candles_1m, direction, signal_at, atr, session_open, max_retracement=retracement
    )
    if leg is None and candles_5m_today:
        source = "5m"
        leg = find_leg_start(
            candles_5m_today, direction, signal_at, atr * math.sqrt(5.0), session_open,
            max_retracement=retracement,
        )
    if leg is None:
        return LegAssessment(
            False, "leg start not identifiable from the available candles",
            direction=direction,
        )
    start_time, start_price = leg
    move = max(0.0, sign * (spot - start_price))
    move_atr = move / atr
    ema_distance_atr = None
    if ema20 and ema20 > 0:
        ema_distance_atr = abs(spot - ema20) / atr

    leg_candles = [
        c for c in candles_1m
        if c.start >= start_time and c.start + dt.timedelta(minutes=1) <= signal_at
    ]
    signs, flag = (
        exhaustion_signs(candles_1m, direction, atr) if candles_1m else ((), False)
    )

    if move_atr >= settings.leg_exhausted_atr:
        points = 3
    elif move_atr >= settings.leg_mature_atr:
        points = 2
    elif move_atr >= settings.leg_developing_atr:
        points = 1
    else:
        points = 0
    if ema_distance_atr is not None and ema_distance_atr >= settings.ema_stretch_atr:
        points += 1
    if flag:
        points += 1
    room_available = bool(room is not None and getattr(room, "available", False))
    room_ratio = getattr(room, "room_ratio", None) if room_available else None
    room_short = room_ratio is not None and room_ratio < settings.room_min_ratio
    if room_short:
        points += 1
    ample = room_available and (
        getattr(room, "open_room", False)
        or (room_ratio is not None and room_ratio >= settings.room_full_credit_ratio)
    )
    if ample and not flag and mtf is not None and getattr(mtf, "alignment", None) == "STRONG":
        points -= 1
    points = max(0, min(3, points))
    maturity = _CLASSES[points]

    evidence = room_short or flag or structure_invalid
    reject = False
    reject_reason = ""
    if maturity == EXHAUSTED and not evidence:
        maturity = MATURE  # size alone never rejects
    elif maturity == EXHAUSTED:
        reject = True
        causes = []
        if room_short:
            causes.append(f"room ratio {room_ratio:.2f} below {settings.room_min_ratio:g}")
        if flag:
            causes.append("exhaustion behaviour in the latest candles")
        if structure_invalid:
            causes.append("breakout structure invalidated")
        reject_reason = (
            f"leg exhausted: {move_atr:.1f} ATR move with " + "; ".join(causes)
        )

    duration = (signal_at - start_time).total_seconds() / 60.0
    return LegAssessment(
        available=True,
        reason=f"{maturity}: {move:.1f} points ({move_atr:.1f} ATR) from {start_time:%H:%M}",
        maturity=maturity,
        direction=direction,
        leg_source=source,
        leg_start_time=start_time,
        leg_start_price=start_price,
        leg_move_points=round(move, 2),
        leg_move_atr=round(move_atr, 3),
        ema20_distance_atr=None if ema_distance_atr is None else round(ema_distance_atr, 3),
        duration_minutes=round(duration, 1),
        candle_count=len(leg_candles),
        pace=_pace(leg_candles, sign),
        exhaustion_signs=signs,
        exhaustion_flag=flag,
        points=points,
        reject=reject,
        reject_reason=reject_reason,
    )
