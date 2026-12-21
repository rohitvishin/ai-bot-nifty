"""Opportunity scoring engine, version 2.0.

What changed from 1.0
---------------------
- VWAP is gone. The NIFTY spot feed carries no traded volume, so a spot VWAP
  was always unavailable; it is neither scored nor required.
- The score is POINTS OUT OF 100, summed over evidence groups. It is not
  renormalised over the available groups, so a missing input can only lower a
  score, never raise it (1.0 divided by available weight, which let sparse data
  look strong).
- "How attractive is the setup" (signal quality) and "how complete is the
  evidence" (data confidence) are separate numbers. Missing critical inputs
  make an opportunity ineligible regardless of its quality.
- New groups for leg maturity, remaining room and higher-timeframe alignment,
  which v1 did not measure, so late entries into exhausted moves lose points.

Evidence groups and default weights (configurable hypotheses, not proven optimal)
-------------------------------------------------------------------------------
  market structure / regime           10  1m regime vs direction (trending aligned 1,
                                          ranging 0.5, contrary 0)
  breakout / retest quality           15  setup class and candle quality from
                                          intelligence.breakout_quality
  momentum                            10  1m EMA20/EMA50 + RSI, one bundle
  leg maturity                        15  FRESH 1, DEVELOPING 0.75, MATURE 0.3, EXHAUSTED 0
  remaining room                      15  room ratio from min (0) to full-credit (1);
                                          open room 0.85
  higher-timeframe alignment          10  STRONG 1, PARTIAL 0.65, NEUTRAL 0.4, COUNTER 0.15
  option contract quality             10  spread, quote freshness, delta, days to expiry
  participation (OI / volume / premium) 10 one bundle of option-chain confirmation
  volatility suitability               5  expansion ratio bands

No evidence is counted twice: the 1m regime, the 1m momentum bundle and the 5m/15m
trend use different series; leg maturity and room use different measurements
(distance already travelled versus distance still available); option quality
looks only at the selected contract.

Critical groups (missing means not eligible): breakout, momentum, leg, room,
timeframe, option. Structure, participation and volatility are non-critical.

Data confidence is the share of weight whose inputs were available, with a group
that had only part of its inputs counting by the share present.

Participation caveat: OI changes cannot tell writing from buying, so the OI
reading (put OI falling and call OI rising read as bullish, mirrored for bearish)
is treated as weak confirmation inside a 10-point bundle, never as a driver.
"""
from __future__ import annotations

import typing
from dataclasses import dataclass, field

SCORING_VERSION = "2.0"

DIRECTION_CE = "CE"
DIRECTION_PE = "PE"

BAND_HIGH = "HIGH"
BAND_GOOD = "GOOD"
BAND_FAIR = "FAIR"
BAND_LOW = "LOW"
BAND_THRESHOLDS = ((85.0, BAND_HIGH), (75.0, BAND_GOOD), (60.0, BAND_FAIR))

STRUCTURE = "market_structure_regime"
BREAKOUT = "breakout_retest_quality"
MOMENTUM = "momentum"
LEG = "leg_maturity"
ROOM = "remaining_room"
MTF = "timeframe_alignment"
OPTION = "option_contract_quality"
PARTICIPATION = "participation_oi_volume"
VOLATILITY = "volatility_suitability"

CRITICAL_COMPONENTS = frozenset({BREAKOUT, MOMENTUM, LEG, ROOM, MTF, OPTION})

LEG_STRENGTH = {"FRESH": 1.0, "DEVELOPING": 0.75, "MATURE": 0.3, "EXHAUSTED": 0.0}
MTF_STRENGTH = {"STRONG": 1.0, "PARTIAL": 0.65, "NEUTRAL": 0.4, "COUNTER_REGIME": 0.15}
OPEN_ROOM_STRENGTH = 0.85


@dataclass(frozen=True)
class ScoringWeights:
    structure: float = 10.0
    breakout: float = 15.0
    momentum: float = 10.0
    leg: float = 15.0
    room: float = 15.0
    mtf: float = 10.0
    option: float = 10.0
    participation: float = 10.0
    volatility: float = 5.0

    def as_mapping(self) -> dict[str, float]:
        return {
            STRUCTURE: self.structure, BREAKOUT: self.breakout,
            MOMENTUM: self.momentum, LEG: self.leg, ROOM: self.room,
            MTF: self.mtf, OPTION: self.option,
            PARTICIPATION: self.participation, VOLATILITY: self.volatility,
        }

    @property
    def total(self) -> float:
        return sum(self.as_mapping().values())

    def validate(self) -> None:
        values = self.as_mapping().values()
        if any(value < 0 for value in values):
            raise ValueError("scoring weights must be non-negative")
        if abs(self.total - 100.0) > 0.01:
            raise ValueError(
                f"scoring weights must total 100 (got {self.total:g}): scores are "
                "points out of 100 and are never renormalised"
            )


@dataclass(frozen=True)
class ScoringSettings:
    weights: ScoringWeights
    alert_threshold: float = 75.0
    min_data_confidence: float = 70.0
    min_option_contracts: int = 5
    max_spread_percent: float = 5.0  # spread that earns zero in the option group
    max_quote_age_seconds: float = 10.0
    scoring_version: str = SCORING_VERSION


# -------------------------------------------------------------- input contexts
@dataclass(frozen=True)
class StructureContext:
    regime: str | None
    regime_available: bool


@dataclass(frozen=True)
class BreakoutContext:
    quality: float | None  # 0..1, None when unavailable
    classification: str | None = None


@dataclass(frozen=True)
class MomentumContext:
    direction_agreement: float | None  # 0..1 bundle strength over correlated indicators
    contributing_indicators: tuple[str, ...] = ()


@dataclass(frozen=True)
class LegContext:
    maturity: str | None  # FRESH / DEVELOPING / MATURE / EXHAUSTED


@dataclass(frozen=True)
class RoomContext:
    available: bool
    room_ratio: float | None = None
    open_room: bool = False
    min_ratio: float = 1.0
    full_credit_ratio: float = 3.0


@dataclass(frozen=True)
class MtfContext:
    alignment: str | None  # STRONG / PARTIAL / NEUTRAL / COUNTER_REGIME / None


@dataclass(frozen=True)
class OptionQualityContext:
    spread_percent: float | None = None
    quote_age_seconds: float | None = None
    delta_abs: float | None = None
    days_to_expiry: int | None = None


@dataclass(frozen=True)
class ParticipationContext:
    oi_alignment: float | None  # 0..1
    volume_alignment: float | None  # 0..1
    premium_alignment: float | None = None  # 0..1
    premium_contracts: int = 0


@dataclass(frozen=True)
class VolatilityContext:
    expansion_ratio: float | None
    expansion_available: bool = False


@dataclass(frozen=True)
class ComponentScore:
    earned: float
    maximum: float
    available: bool
    detail: str
    confidence: float = 1.0  # share of this group's inputs that were present


@dataclass(frozen=True)
class OpportunityScore:
    direction: str
    raw_score: float
    normalized_score: float  # == raw_score; kept for the persistence/alert contract
    band: str
    coverage_percent: float  # data confidence, 0..100
    available_weight: float
    component_scores: dict[str, ComponentScore]
    unavailable_components: list[str]
    explanations: list[str]
    scoring_version: str
    coverage_sufficient: bool
    alert_eligible_by_score: bool
    critical_missing: list[str] = field(default_factory=list)

    @property
    def signal_quality(self) -> float:
        return self.normalized_score

    @property
    def data_confidence(self) -> float:
        return self.coverage_percent


def scoring_settings_from_config(config: typing.Any) -> "ScoringSettings":
    """Build scoring settings from the typed application config."""
    scoring = config.scoring
    options = getattr(config, "options", None)
    return ScoringSettings(
        weights=ScoringWeights(
            structure=float(scoring.weight_structure),
            breakout=float(scoring.weight_breakout),
            momentum=float(scoring.weight_momentum),
            leg=float(scoring.weight_leg),
            room=float(scoring.weight_room),
            mtf=float(scoring.weight_mtf),
            option=float(scoring.weight_option),
            participation=float(scoring.weight_participation),
            volatility=float(scoring.weight_volatility),
        ),
        alert_threshold=float(scoring.alert_threshold),
        min_data_confidence=float(scoring.min_data_confidence),
        min_option_contracts=int(scoring.min_option_contracts),
        max_spread_percent=float(options.max_spread_percent) if options else 5.0,
        max_quote_age_seconds=float(options.max_quote_age_seconds) if options else 10.0,
    )


def _clamp01(value: float | None) -> float:
    if value is None:
        return 0.0
    return max(0.0, min(1.0, float(value)))


def band_for(score: float) -> str:
    for threshold, name in BAND_THRESHOLDS:
        if score >= threshold:
            return name
    return BAND_LOW


def _record(
    components: dict[str, ComponentScore],
    unavailable: list[str],
    name: str,
    maximum: float,
    strength: float | None,
    detail: str,
    confidence: float = 1.0,
) -> None:
    if strength is None or maximum <= 0:
        components[name] = ComponentScore(0.0, maximum, False, detail, 0.0)
        if maximum > 0:
            unavailable.append(name)
        return
    components[name] = ComponentScore(
        earned=_clamp01(strength) * maximum,
        maximum=maximum,
        available=True,
        detail=detail,
        confidence=max(0.0, min(1.0, confidence)),
    )


def score_opportunity(
    direction: str,
    market_context: StructureContext,
    breakout_context: BreakoutContext,
    momentum_features: MomentumContext,
    leg_context: LegContext,
    room_context: RoomContext,
    mtf_context: MtfContext,
    option_context: OptionQualityContext,
    participation_context: ParticipationContext,
    volatility_context: VolatilityContext,
    config: ScoringSettings,
) -> OpportunityScore:
    if direction not in (DIRECTION_CE, DIRECTION_PE):
        raise ValueError("direction must be 'CE' or 'PE'")
    config.weights.validate()
    weights = config.weights
    components: dict[str, ComponentScore] = {}
    unavailable: list[str] = []
    explanations: list[str] = []

    # --- market structure / regime (1m series).
    regime_strength: float | None = None
    detail = "regime unavailable"
    if market_context.regime_available:
        regime = market_context.regime
        desired = "TRENDING_BULLISH" if direction == DIRECTION_CE else "TRENDING_BEARISH"
        contrary = "TRENDING_BEARISH" if direction == DIRECTION_CE else "TRENDING_BULLISH"
        if regime == desired:
            regime_strength, detail = 1.0, f"regime {regime} aligns with the {direction}"
        elif regime == contrary:
            regime_strength, detail = 0.0, f"regime {regime} is contrary to the {direction}"
        elif regime == "RANGING":
            regime_strength, detail = 0.5, "ranging regime gives partial credit"
        else:
            regime_strength, detail = 0.0, f"regime {regime} grants no directional credit"
    _record(components, unavailable, STRUCTURE, weights.structure, regime_strength, detail)

    # --- breakout / retest quality.
    _record(
        components, unavailable, BREAKOUT, weights.breakout,
        breakout_context.quality,
        f"{breakout_context.classification or 'no setup'} quality "
        f"{'n/a' if breakout_context.quality is None else f'{breakout_context.quality:.2f}'}",
    )

    # --- momentum bundle (1m EMA20/EMA50 and RSI count once).
    momentum_strength = None
    momentum_detail = "momentum bundle unavailable"
    if momentum_features.direction_agreement is not None:
        momentum_strength = _clamp01(momentum_features.direction_agreement)
        names = ", ".join(momentum_features.contributing_indicators) or "bundle"
        momentum_detail = f"momentum bundle ({names}) strength {momentum_strength:.2f}"
    _record(components, unavailable, MOMENTUM, weights.momentum, momentum_strength, momentum_detail)

    # --- leg maturity.
    leg_strength = LEG_STRENGTH.get(leg_context.maturity) if leg_context.maturity else None
    _record(
        components, unavailable, LEG, weights.leg, leg_strength,
        f"leg {leg_context.maturity or 'unavailable'}",
    )

    # --- remaining room.
    room_strength = None
    room_detail = "room unavailable (market structure not ready)"
    if room_context.available:
        if room_context.open_room:
            room_strength, room_detail = OPEN_ROOM_STRENGTH, "no meaningful opposing level ahead"
        elif room_context.room_ratio is not None:
            span = max(room_context.full_credit_ratio - room_context.min_ratio, 1e-9)
            room_strength = _clamp01((room_context.room_ratio - room_context.min_ratio) / span)
            room_detail = f"room ratio {room_context.room_ratio:.2f}"
    _record(components, unavailable, ROOM, weights.room, room_strength, room_detail)

    # --- higher-timeframe alignment.
    mtf_strength = MTF_STRENGTH.get(mtf_context.alignment) if mtf_context.alignment else None
    _record(
        components, unavailable, MTF, weights.mtf, mtf_strength,
        f"5m/15m alignment {mtf_context.alignment or 'unavailable'}",
    )

    # --- option contract quality (selected contract only).
    option_strength = None
    option_detail = "no evaluated option contract"
    if option_context.spread_percent is not None:
        spread = 1.0 - _clamp01(option_context.spread_percent / max(config.max_spread_percent, 1e-9))
        parts, weights_used = [(spread, 0.4)], 0.4
        if option_context.quote_age_seconds is not None:
            fresh = 1.0 - _clamp01(option_context.quote_age_seconds / max(config.max_quote_age_seconds, 1e-9))
            parts.append((fresh, 0.2))
        if option_context.delta_abs is not None:
            d = option_context.delta_abs
            delta_score = 1.0 if 0.35 <= d <= 0.65 else _clamp01(
                1.0 - (0.35 - d) / 0.15 if d < 0.35 else 1.0 - (d - 0.65) / 0.15
            )
            parts.append((delta_score, 0.2))
        if option_context.days_to_expiry is not None:
            dte = option_context.days_to_expiry
            parts.append((1.0 if dte >= 2 else 0.6 if dte == 1 else 0.3, 0.2))
        total = sum(w for _, w in parts)
        option_strength = sum(v * w for v, w in parts) / total
        option_detail = (
            f"spread {option_context.spread_percent:.2f}% quote age "
            f"{option_context.quote_age_seconds if option_context.quote_age_seconds is not None else 'n/a'}s "
            f"delta {option_context.delta_abs if option_context.delta_abs is not None else 'n/a'} "
            f"dte {option_context.days_to_expiry if option_context.days_to_expiry is not None else 'n/a'}"
        )
        option_confidence = total / 1.0
    else:
        option_confidence = 0.0
    _record(
        components, unavailable, OPTION, weights.option, option_strength, option_detail,
        confidence=option_confidence,
    )

    # --- participation: OI, volume and chain premium confirmation as one bundle.
    parts_available = []
    if participation_context.oi_alignment is not None:
        parts_available.append(("OI", _clamp01(participation_context.oi_alignment)))
    if participation_context.volume_alignment is not None:
        parts_available.append(("volume", _clamp01(participation_context.volume_alignment)))
    if (
        participation_context.premium_alignment is not None
        and participation_context.premium_contracts >= config.min_option_contracts
    ):
        parts_available.append(("premium", _clamp01(participation_context.premium_alignment)))
    participation_strength = (
        sum(v for _, v in parts_available) / len(parts_available) if parts_available else None
    )
    _record(
        components, unavailable, PARTICIPATION, weights.participation,
        participation_strength,
        "participation " + (
            ", ".join(f"{name} {value:.2f}" for name, value in parts_available)
            if parts_available else "evidence unavailable"
        ),
        confidence=len(parts_available) / 3.0,
    )

    # --- volatility suitability.
    volatility_strength = None
    volatility_detail = "volatility expansion unavailable"
    if volatility_context.expansion_available and volatility_context.expansion_ratio is not None:
        ratio = float(volatility_context.expansion_ratio)
        if ratio >= 2.0:
            volatility_strength, volatility_detail = 0.0, f"expansion {ratio:.2f}: blow-out"
        elif ratio >= 1.5:
            volatility_strength, volatility_detail = 0.4, f"expansion {ratio:.2f}: elevated"
        elif ratio >= 0.8:
            volatility_strength, volatility_detail = 1.0, f"expansion {ratio:.2f}: suitable"
        else:
            volatility_strength, volatility_detail = 0.5, f"expansion {ratio:.2f}: compressed"
    _record(
        components, unavailable, VOLATILITY, weights.volatility,
        volatility_strength, volatility_detail,
    )

    signal_quality = sum(c.earned for c in components.values())
    total_weight = weights.total
    available_weight = sum(c.maximum for c in components.values() if c.available)
    data_confidence = (
        sum(c.maximum * c.confidence for c in components.values()) / total_weight * 100.0
        if total_weight > 0 else 0.0
    )
    critical_missing = [
        name for name in unavailable if name in CRITICAL_COMPONENTS
    ]
    band = band_for(signal_quality)
    confidence_ok = data_confidence >= config.min_data_confidence
    eligible = (
        confidence_ok and not critical_missing and signal_quality >= config.alert_threshold
    )
    explanations += [f"[{name}] {c.detail}" for name, c in components.items()]
    explanations.append(
        f"signal quality {signal_quality:.1f}/100 ({band}); data confidence "
        f"{data_confidence:.0f}%"
        + (f"; critical inputs missing: {', '.join(critical_missing)}" if critical_missing else "")
    )
    return OpportunityScore(
        direction=direction,
        raw_score=round(signal_quality, 4),
        normalized_score=round(signal_quality, 4),
        band=band,
        coverage_percent=round(data_confidence, 4),
        available_weight=round(available_weight, 4),
        component_scores=components,
        unavailable_components=unavailable,
        explanations=explanations,
        scoring_version=config.scoring_version,
        coverage_sufficient=confidence_ok and not critical_missing,
        alert_eligible_by_score=eligible,
        critical_missing=critical_missing,
    )


# ------------------------------------------------ runtime context assembly
def _momentum_context(direction: str, price: typing.Mapping[str, typing.Any]) -> MomentumContext:
    contributing: list[str] = []
    strengths: list[float] = []
    sign = 1.0 if direction == DIRECTION_CE else -1.0
    ema20 = price.get("ema20")
    ema50 = price.get("ema50")
    if getattr(ema20, "available", False) and getattr(ema50, "available", False):
        diff = float(ema20.value) - float(ema50.value)
        strengths.append(_clamp01(0.5 + 0.5 * (1.0 if diff * sign > 0 else (-1.0 if diff * sign < 0 else 0.0))))
        contributing.append("EMA20/EMA50")
    rsi_result = price.get("rsi")
    if getattr(rsi_result, "available", False):
        oriented = (float(rsi_result.value) - 50.0) / 25.0 * sign
        strengths.append(_clamp01(0.5 + 0.5 * max(-1.0, min(1.0, oriented))))
        contributing.append("RSI")
    agreement = (sum(strengths) / len(strengths)) if strengths else None
    return MomentumContext(
        direction_agreement=agreement, contributing_indicators=tuple(contributing)
    )


def _premium_alignment(direction: str, chain: typing.Any):
    rows = [
        row for row in getattr(chain, "strikes", ())
        if row.option_type == direction and row.premium_change is not None
    ]
    if not rows:
        return None, 0
    positives = sum(1 for row in rows if row.premium_change > 0)
    negatives = sum(1 for row in rows if row.premium_change < 0)
    alignment = (positives - negatives) / len(rows)
    return (alignment + 1.0) / 2.0, len(rows)


def _participation_alignments(direction: str, chain: typing.Any):
    rows = list(getattr(chain, "strikes", ()))
    ce_oi = sum(r.oi_change for r in rows if r.option_type == "CE" and r.oi_change is not None)
    pe_oi = sum(r.oi_change for r in rows if r.option_type == "PE" and r.oi_change is not None)
    ce_vol = sum(r.volume_change for r in rows if r.option_type == "CE" and r.volume_change is not None)
    pe_vol = sum(r.volume_change for r in rows if r.option_type == "PE" and r.volume_change is not None)
    oi_alignment = None
    denominator = abs(ce_oi) + abs(pe_oi)
    if denominator > 0:
        oriented = -pe_oi if direction == DIRECTION_CE else -ce_oi
        oi_alignment = _clamp01(0.5 + 0.5 * (oriented / denominator))
    volume_alignment = None
    vol_denominator = abs(ce_vol) + abs(pe_vol)
    if vol_denominator > 0:
        side = ce_vol if direction == DIRECTION_CE else pe_vol
        other = pe_vol if direction == DIRECTION_CE else ce_vol
        volume_alignment = _clamp01(0.5 + 0.5 * ((side - other) / vol_denominator))
    return oi_alignment, volume_alignment


def _option_context(selection: typing.Any | None) -> OptionQualityContext:
    selected = getattr(selection, "selected", None) if selection is not None else None
    metrics = getattr(selected, "metrics", None) or {}
    delta = metrics.get("delta")
    return OptionQualityContext(
        spread_percent=metrics.get("spread_percent"),
        quote_age_seconds=metrics.get("quote_age_seconds"),
        delta_abs=abs(float(delta)) if delta is not None else None,
        days_to_expiry=metrics.get("days_to_expiry"),
    )


def build_scoring_contexts(
    direction: str,
    snapshot: typing.Any,
    regime_result: typing.Any,
    candidates: typing.Sequence[typing.Any],
    last_close: float | None,
    assessment: typing.Any | None = None,
    selection: typing.Any | None = None,
    strategy_settings: typing.Any | None = None,
) -> dict[str, typing.Any]:
    """Derive scoring input contexts from in-memory artifacts (no IO)."""
    price = snapshot.price
    volatility = snapshot.volatility
    chain = snapshot.chain

    regime_available = bool(
        getattr(regime_result, "regime", "INSUFFICIENT_DATA") not in ("INSUFFICIENT_DATA",)
    )
    structure = StructureContext(
        regime=getattr(regime_result, "regime", None), regime_available=regime_available
    )

    breakout = BreakoutContext(None)
    leg = LegContext(None)
    room = RoomContext(False)
    mtf = MtfContext(None)
    if assessment is not None:
        b = assessment.breakout
        if b.available:
            breakout = BreakoutContext(b.quality, b.classification)
        if assessment.leg.available:
            leg = LegContext(assessment.leg.maturity)
        r = assessment.room
        min_ratio = getattr(strategy_settings, "room_min_ratio", 1.0)
        full = getattr(strategy_settings, "room_full_credit_ratio", 3.0)
        if r.available:
            room = RoomContext(True, r.room_ratio, r.open_room, min_ratio, full)
        if assessment.mtf.alignment != "INSUFFICIENT_DATA":
            mtf = MtfContext(assessment.mtf.alignment)

    premium_alignment, premium_count = _premium_alignment(direction, chain)
    oi_alignment, volume_alignment = _participation_alignments(direction, chain)
    participation = ParticipationContext(
        oi_alignment=oi_alignment,
        volume_alignment=volume_alignment,
        premium_alignment=premium_alignment,
        premium_contracts=premium_count,
    )

    expansion = volatility.get("volatility_expansion") if volatility else None
    volatility_context = VolatilityContext(
        expansion_ratio=getattr(expansion, "value", None),
        expansion_available=bool(getattr(expansion, "available", False)),
    )
    return {
        "direction": direction,
        "market_context": structure,
        "breakout_context": breakout,
        "momentum_features": _momentum_context(direction, price),
        "leg_context": leg,
        "room_context": room,
        "mtf_context": mtf,
        "option_context": _option_context(selection),
        "participation_context": participation,
        "volatility_context": volatility_context,
    }
