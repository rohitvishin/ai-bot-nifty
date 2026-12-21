"""Market structure: meaningful support/resistance and remaining directional room.

Levels
------
Raw candidates come from fractal swings on the 15m (weight 2) and 5m (weight 1)
series, the previous session's high/low (weight 3) and close (1.5), today's
opening range (2) and today's session high/low (2). Candidates closer than
`level_cluster_atr` x ATR merge into one zone whose score is the sum of its
members, so repeated or coinciding evidence is stronger. Only zones scoring at
least `min_level_score` count as meaningful, which keeps a lone 5m wiggle from
being treated as resistance.

Swings are detected inside one session at a time: a candle never pairs with a
neighbour from another day, so the overnight gap cannot create a fake swing.

Room
----
For a CE the next meaningful level above spot (PE: below) limits the move.
`room_ratio = distance to that level / underlying stop distance`. When no
meaningful level lies in the trade direction the room is open (reported as
such, never as an invented distance). Missing inputs make the assessment
unavailable instead of neutral.
"""
from __future__ import annotations

import datetime as dt
import math
import typing
from dataclasses import dataclass

from intelligence.strategy_settings import StrategySettings

CE = "CE"
PE = "PE"


@dataclass(frozen=True)
class Level:
    price: float
    score: float
    sources: tuple[str, ...]


@dataclass(frozen=True)
class StructureSnapshot:
    ready: bool
    reason: str
    levels: tuple[Level, ...] = ()
    previous_high: float | None = None
    previous_low: float | None = None
    previous_close: float | None = None
    open_price: float | None = None
    gap_points: float | None = None
    gap_percent: float | None = None
    opening_range_high: float | None = None
    opening_range_low: float | None = None
    session_high: float | None = None
    session_low: float | None = None
    atr: float | None = None


@dataclass(frozen=True)
class RoomAssessment:
    available: bool
    reason: str
    direction: str | None = None
    spot: float | None = None
    stop_distance: float | None = None
    level_price: float | None = None
    level_score: float | None = None
    level_sources: tuple[str, ...] = ()
    room_points: float | None = None
    room_ratio: float | None = None
    open_room: bool = False  # no meaningful opposing level in the trade direction


def fractal_swings(
    candles: typing.Sequence[typing.Any], neighbors: int
) -> tuple[list[tuple[float, dt.datetime]], list[tuple[float, dt.datetime]]]:
    """Swing highs and lows as (price, candle start), session by session."""
    highs: list[tuple[float, dt.datetime]] = []
    lows: list[tuple[float, dt.datetime]] = []
    by_day: dict[dt.date, list[typing.Any]] = {}
    for candle in sorted(candles, key=lambda c: c.start):
        by_day.setdefault(candle.start.date(), []).append(candle)
    for day_candles in by_day.values():
        for index in range(neighbors, len(day_candles) - neighbors):
            left = day_candles[index - neighbors : index]
            right = day_candles[index + 1 : index + neighbors + 1]
            candle = day_candles[index]
            # Strictly above the left side, at least level with the right side:
            # a plateau of equal highs yields one swing (its first candle).
            if float(candle.high) > max(float(c.high) for c in left) and float(
                candle.high
            ) >= max(float(c.high) for c in right):
                highs.append((float(candle.high), candle.start))
            if float(candle.low) < min(float(c.low) for c in left) and float(
                candle.low
            ) <= min(float(c.low) for c in right):
                lows.append((float(candle.low), candle.start))
    return highs, lows


def cluster_levels(
    raw: typing.Sequence[tuple[float, float, str]], tolerance: float
) -> list[Level]:
    """Merge (price, score, source) candidates within `tolerance` into zones."""
    ordered = sorted(raw, key=lambda item: item[0])
    zones: list[list[tuple[float, float, str]]] = []
    for item in ordered:
        if zones:
            members = zones[-1]
            anchor = sum(p * w for p, w, _ in members) / sum(w for _, w, _ in members)
            if abs(item[0] - anchor) <= tolerance:
                members.append(item)
                continue
        zones.append([item])
    result = []
    for members in zones:
        weight = sum(w for _, w, _ in members)
        price = sum(p * w for p, w, _ in members) / weight
        sources = tuple(sorted({source for _, _, source in members}))
        result.append(Level(price=round(price, 2), score=round(weight, 2), sources=sources))
    return result


def _sessions_back(days: typing.Iterable[dt.date], today: dt.date, count: int) -> set[dt.date]:
    ordered = sorted({d for d in days if d <= today}, reverse=True)
    return set(ordered[:count])


def build_structure_snapshot(
    candles_5m: typing.Sequence[typing.Any],
    candles_15m: typing.Sequence[typing.Any],
    candles_1m_today: typing.Sequence[typing.Any],
    now: dt.datetime,
    atr: float | None,
    settings: StrategySettings,
    session_open: str = "09:15",
    session_closes: typing.Mapping[dt.date, float] | None = None,
) -> StructureSnapshot:
    """Assemble levels and session context from merged multi-session candles.

    `session_closes` holds official closes (Upstox post-close prints); when the
    previous session has one it is used instead of the last candle's close,
    which differs from the official index close.
    """
    if atr is None or atr <= 0 or not math.isfinite(atr):
        return StructureSnapshot(False, "ATR unavailable; level tolerance undefined")
    today = now.date()
    needed = 2 * settings.swing_neighbors + 1
    if len(candles_15m) < needed and len(candles_5m) < needed:
        return StructureSnapshot(
            False,
            f"insufficient higher-timeframe candles for swing detection "
            f"(15m {len(candles_15m)}, 5m {len(candles_5m)}, need {needed})",
            atr=atr,
        )

    raw: list[tuple[float, float, str]] = []
    keep_15 = _sessions_back((c.start.date() for c in candles_15m), today, settings.lookback_sessions)
    highs, lows = fractal_swings(
        [c for c in candles_15m if c.start.date() in keep_15], settings.swing_neighbors
    )
    raw += [(p, 2.0, "15m_swing") for p, _ in highs + lows]
    keep_5 = _sessions_back((c.start.date() for c in candles_5m), today, 2)
    highs, lows = fractal_swings(
        [c for c in candles_5m if c.start.date() in keep_5], settings.swing_neighbors
    )
    raw += [(p, 1.0, "5m_swing") for p, _ in highs + lows]

    # Previous session: the latest trading day before today in the best series.
    reference_series = candles_15m or candles_5m
    previous_days = sorted({c.start.date() for c in reference_series if c.start.date() < today})
    previous_high = previous_low = previous_close = None
    if previous_days:
        previous = [c for c in reference_series if c.start.date() == previous_days[-1]]
        previous_high = max(float(c.high) for c in previous)
        previous_low = min(float(c.low) for c in previous)
        previous_close = float(max(previous, key=lambda c: c.start).close)
        official = (session_closes or {}).get(previous_days[-1])
        if official:
            previous_close = float(official)
        raw += [
            (previous_high, 3.0, "prev_high"),
            (previous_low, 3.0, "prev_low"),
            (previous_close, 1.5, "prev_close"),
        ]

    today_5m = [c for c in candles_5m if c.start.date() == today]
    today_1m = [c for c in candles_1m_today if c.start.date() == today]
    session_high = session_low = open_price = None
    highs_today = [float(c.high) for c in today_5m] + [float(c.high) for c in today_1m]
    lows_today = [float(c.low) for c in today_5m] + [float(c.low) for c in today_1m]
    if highs_today:
        session_high, session_low = max(highs_today), min(lows_today)
        raw += [(session_high, 2.0, "session_high"), (session_low, 2.0, "session_low")]
    first_candles = sorted(today_1m or today_5m, key=lambda c: c.start)
    if first_candles:
        open_price = float(first_candles[0].open)

    opening_range_high = opening_range_low = None
    open_hour, open_minute = (int(x) for x in session_open.split(":"))
    session_start = dt.datetime.combine(today, dt.time(open_hour, open_minute), tzinfo=now.tzinfo)
    range_end = session_start + dt.timedelta(minutes=settings.opening_range_minutes)
    if now >= range_end:
        in_range = [c for c in today_5m if session_start <= c.start < range_end]
        wanted = settings.opening_range_minutes // 5
        if wanted and len(in_range) >= wanted:  # every opening 5m candle present
            opening_range_high = max(float(c.high) for c in in_range)
            opening_range_low = min(float(c.low) for c in in_range)
            raw += [
                (opening_range_high, 2.0, "or_high"),
                (opening_range_low, 2.0, "or_low"),
            ]

    gap_points = gap_percent = None
    if open_price is not None and previous_close:
        gap_points = round(open_price - previous_close, 2)
        gap_percent = round(gap_points / previous_close * 100.0, 4)

    levels = cluster_levels(raw, settings.level_cluster_atr * atr)
    return StructureSnapshot(
        ready=True,
        reason=f"{len(levels)} level zone(s) from {len(raw)} candidates",
        levels=tuple(levels),
        previous_high=previous_high,
        previous_low=previous_low,
        previous_close=previous_close,
        open_price=open_price,
        gap_points=gap_points,
        gap_percent=gap_percent,
        opening_range_high=opening_range_high,
        opening_range_low=opening_range_low,
        session_high=session_high,
        session_low=session_low,
        atr=atr,
    )


def assess_room(
    direction: str,
    spot: float | None,
    invalidation: float | None,
    snapshot: StructureSnapshot,
    settings: StrategySettings,
) -> RoomAssessment:
    """Distance from spot to the next meaningful opposing level."""
    if direction not in (CE, PE):
        raise ValueError("direction must be 'CE' or 'PE'")
    if not snapshot.ready:
        return RoomAssessment(False, f"market structure unavailable: {snapshot.reason}")
    if spot is None or spot <= 0 or invalidation is None or invalidation <= 0:
        return RoomAssessment(False, "spot or invalidation level unavailable")
    stop_distance = abs(spot - invalidation)
    if stop_distance <= 0:
        return RoomAssessment(False, "underlying stop distance is zero")
    meaningful = [lv for lv in snapshot.levels if lv.score >= settings.min_level_score]
    if direction == CE:
        ahead = [lv for lv in meaningful if lv.price > spot]
        level = min(ahead, key=lambda lv: lv.price) if ahead else None
    else:
        ahead = [lv for lv in meaningful if lv.price < spot]
        level = max(ahead, key=lambda lv: lv.price) if ahead else None
    if level is None:
        return RoomAssessment(
            True, "no meaningful opposing level in the trade direction (open room)",
            direction=direction, spot=spot, stop_distance=stop_distance, open_room=True,
        )
    room = abs(level.price - spot)
    return RoomAssessment(
        True,
        f"next {'resistance' if direction == CE else 'support'} {level.price:g} "
        f"({', '.join(level.sources)}) is {room:.1f} points away",
        direction=direction,
        spot=spot,
        stop_distance=stop_distance,
        level_price=level.price,
        level_score=level.score,
        level_sources=level.sources,
        room_points=round(room, 2),
        room_ratio=round(room / stop_distance, 3),
    )


def underlying_move_for_premium_gain(
    premium_gain: float, delta: float, gamma: float | None = None
) -> tuple[float | None, str]:
    """Underlying move needed for an option's premium to gain `premium_gain`.

    Uses gain = delta*x + 0.5*gamma*x^2 when a positive gamma is supplied and
    gain = delta*x otherwise. Theta and IV changes are not modelled, so this is
    an estimate; with no usable delta no move is invented.
    """
    d = abs(float(delta)) if delta is not None else 0.0
    if d <= 0 or premium_gain <= 0 or not math.isfinite(premium_gain):
        return None, "unavailable"
    if gamma is not None and math.isfinite(gamma) and gamma > 0:
        move = (-d + math.sqrt(d * d + 2.0 * gamma * premium_gain)) / gamma
        return move, "delta+gamma"
    return premium_gain / d, "delta"
