"""Per-candidate strategy assessment: structure, room, leg, timeframes, breakout.

This is the single place where the context modules are combined. The result
carries both what the scorer needs (component inputs) and what the risk layer
enforces (hard rejections and critical-input gaps). It performs no IO.

Critical inputs (an opportunity is not eligible while any is unavailable):
  market_structure, higher_timeframes, breakout, leg
Room is critical whenever market structure is, since it is derived from it.
Participation, regime and volatility are non-critical: their absence lowers
data confidence but is never treated as a favourable or neutral reading.
"""
from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass, field

from intelligence.breakout_quality import BreakoutAssessment, assess_breakout
from intelligence.leg_maturity import LegAssessment, assess_leg
from intelligence.market_structure import (
    RoomAssessment,
    StructureSnapshot,
    assess_room,
    build_structure_snapshot,
)
from intelligence.mtf_context import (
    HigherTimeframeSeeds,
    MtfAssessment,
    TimeframeContext,
    assess_alignment,
    evaluate_timeframe,
)
from intelligence.strategy_settings import StrategySettings

CRITICAL_INPUTS = ("market_structure", "higher_timeframes", "breakout", "leg")


@dataclass(frozen=True)
class MarketContext:
    """Candidate-independent context, computed once per evaluation cycle."""

    structure: StructureSnapshot
    tf5: TimeframeContext
    tf15: TimeframeContext
    candles_5m: tuple = ()  # merged seeded + live 5m candles


@dataclass(frozen=True)
class StrategyAssessment:
    option_type: str
    candidate_id: str | None
    setup_type: str | None
    spot: float | None
    atr: float | None
    context: MarketContext
    room: RoomAssessment
    mtf: MtfAssessment
    breakout: BreakoutAssessment
    leg: LegAssessment
    hard_rejects: tuple[str, ...] = ()
    critical_missing: tuple[str, ...] = ()
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def eligible_inputs(self) -> bool:
        return not self.critical_missing and not self.hard_rejects

    def log_line(self) -> str:
        room = self.room
        room_text = (
            "unavailable" if not room.available
            else "open" if room.open_room
            else f"{room.room_points:.1f}pts/ratio {room.room_ratio:.2f}"
        )
        leg = self.leg
        leg_text = (
            "unavailable" if not leg.available
            else f"{leg.maturity} {leg.leg_move_points:.1f}pts/{leg.leg_move_atr:.1f}ATR"
            f" ema20 {leg.ema20_distance_atr if leg.ema20_distance_atr is not None else 'n/a'}ATR"
        )
        return (
            f"{self.option_type} setup={self.setup_type} leg=[{leg_text}] "
            f"room=[{room_text}] mtf=[{self.mtf.alignment}/{self.mtf.setup_class}] "
            f"breakout=[{self.breakout.classification or 'unavailable'}] "
            f"critical_missing={list(self.critical_missing)} "
            f"hard_rejects={list(self.hard_rejects)}"
        )

    def persistence_fields(self) -> dict[str, typing.Any]:
        """Flat values stored with the opportunity (None when not measurable)."""
        structure = self.context.structure
        room, leg, mtf, breakout = self.room, self.leg, self.mtf, self.breakout
        return {
            "previous_close": structure.previous_close,
            "previous_high": structure.previous_high,
            "previous_low": structure.previous_low,
            "open_price": structure.open_price,
            "gap_points": structure.gap_points,
            "gap_percent": structure.gap_percent,
            "opening_range_high": structure.opening_range_high,
            "opening_range_low": structure.opening_range_low,
            "higher_timeframe_regime": f"5m:{mtf.tf5.trend}|15m:{mtf.tf15.trend}",
            "mtf_alignment": mtf.alignment,
            "setup_class": mtf.setup_class,
            "leg_maturity": leg.maturity,
            "leg_pace": leg.pace,
            "leg_duration_minutes": leg.duration_minutes,
            "leg_candle_count": leg.candle_count,
            "exhaustion_flag": None if not leg.available else int(leg.exhaustion_flag),
            "room_points": room.room_points,
            "room_ratio": room.room_ratio,
            "room_level_price": room.level_price,
            "room_open": None if not room.available else int(room.open_room),
            "breakout_class": breakout.classification,
            "breakout_body_atr": breakout.breakout_body_atr,
        }


def build_market_context(
    seeds: HigherTimeframeSeeds,
    candles_5m_live: typing.Sequence[typing.Any],
    candles_15m_live: typing.Sequence[typing.Any],
    candles_1m_today: typing.Sequence[typing.Any],
    atr: float | None,
    now: dt.datetime,
    settings: StrategySettings,
    session_open: str = "09:15",
) -> MarketContext:
    merged_5m = seeds.merged("5m", candles_5m_live)
    merged_15m = seeds.merged("15m", candles_15m_live)
    structure = build_structure_snapshot(
        merged_5m, merged_15m, candles_1m_today, now, atr, settings, session_open,
        session_closes=seeds.session_closes,
    )
    tf5 = evaluate_timeframe("5m", merged_5m, 5, now, settings, session_open)
    tf15 = evaluate_timeframe("15m", merged_15m, 15, now, settings, session_open)
    return MarketContext(structure, tf5, tf15, tuple(merged_5m))


def assess_candidate(
    option_type: str,
    candidate: typing.Any,
    context: MarketContext,
    spot: float | None,
    atr: float | None,
    ema20: float | None,
    candles_1m: typing.Sequence[typing.Any],
    candles_5m_today: typing.Sequence[typing.Any] | None,
    now: dt.datetime,
    session_open: dt.time,
    settings: StrategySettings,
) -> StrategyAssessment:
    if candles_5m_today is None:
        candles_5m_today = [c for c in context.candles_5m if c.start.date() == now.date()]
    room = assess_room(
        option_type, spot, candidate.invalidation_level, context.structure, settings
    )
    mtf = assess_alignment(
        option_type, context.tf5, context.tf15, candidate.setup_type, settings
    )
    breakout = assess_breakout(candidate, candles_1m, spot, atr, now, settings)
    leg = assess_leg(
        candidate.direction, candles_1m, candles_5m_today, spot, atr, ema20, now,
        session_open, settings, room=room, mtf=mtf,
        structure_invalid=breakout.reclaimed,
    )

    missing: list[str] = []
    if not context.structure.ready or not room.available:
        missing.append("market_structure")
    if mtf.alignment == "INSUFFICIENT_DATA":
        missing.append("higher_timeframes")
    if not breakout.available:
        missing.append("breakout")
    if not leg.available:
        missing.append("leg")

    rejects: list[str] = []
    if breakout.reject:
        rejects.append(breakout.reject_reason)
    if leg.reject:
        rejects.append(leg.reject_reason)
    if mtf.alignment != "INSUFFICIENT_DATA" and not mtf.permitted:
        rejects.append(mtf.reason)
    if (
        room.available and room.room_ratio is not None
        and room.room_ratio < settings.room_min_ratio
    ):
        rejects.append(
            f"insufficient room: {room.reason}; room ratio {room.room_ratio:.2f} "
            f"below the minimum {settings.room_min_ratio:g}"
        )
    return StrategyAssessment(
        option_type=option_type,
        candidate_id=getattr(candidate, "candidate_id", None),
        setup_type=getattr(candidate, "setup_type", None),
        spot=spot,
        atr=atr,
        context=context,
        room=room,
        mtf=mtf,
        breakout=breakout,
        leg=leg,
        hard_rejects=tuple(rejects),
        critical_missing=tuple(missing),
    )
