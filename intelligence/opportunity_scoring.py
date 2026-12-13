"""Opportunity scoring engine (Phase 7).

Contract (guide sections 6 and Phase 7):
- CE and PE opportunities are scored INDEPENDENTLY on a 0-100 scale.
- Evidence groups and default weights (configurable hypotheses, not proven
  optimal): market structure/regime 25, setup quality 20, momentum 15,
  option premium confirmation 15, VWAP/price location 10, participation
  (volume/OI) 10, volatility suitability 5.
- Scoring is PROPORTIONAL: each component earns a fraction of its maximum
  from a documented strength in [0, 1]; it is never purely binary.
- Correlated measurements are collapsed into ONE component per evidence
  group (e.g., EMA20/EMA50/RSI feed a single momentum strength) so they can
  never act as independent full-strength votes.
- Normalization policy (single, documented): normalized_score =
  raw_score / available_weight * 100, where unavailable components are
  excluded from BOTH numerator and denominator. Missing data therefore
  never silently earns points, and scores remain comparable at equal
  coverage. When available_weight is zero, normalized_score is defined as
  0.0 and the result is marked ineligible.
- coverage_percent / available_weight expose how much configured evidence
  was actually available; below the configurable minimum coverage the
  result is incomplete and cannot qualify for an alert by itself.
- Score thresholds are separate from hard risk/data-quality gates: a high
  score only qualifies a candidate for further checks and is never a win
  probability or a guarantee.
- This module performs pure computation only; it never calls the broker,
  database or Telegram.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass, field

SCORING_VERSION = "1.0"

DIRECTION_CE = "CE"
DIRECTION_PE = "PE"

BAND_STRONG = "STRONG"
BAND_MODERATE = "MODERATE"
BAND_WEAK = "WEAK"
BAND_POOR = "POOR"

STRUCTURE = "market_structure_regime"
SETUP = "setup_quality"
MOMENTUM = "momentum"
OPTION_PREMIUM = "option_premium_confirmation"
VWAP_LOCATION = "vwap_price_location"
PARTICIPATION = "participation_volume_oi"
VOLATILITY = "volatility_suitability"


@dataclass(frozen=True)
class ScoringWeights:
    structure_regime: float = 25.0
    setup_quality: float = 20.0
    momentum: float = 15.0
    option_premium: float = 15.0
    vwap_location: float = 10.0
    participation: float = 10.0
    volatility_suitability: float = 5.0

    @property
    def total(self) -> float:
        return (
            self.structure_regime
            + self.setup_quality
            + self.momentum
            + self.option_premium
            + self.vwap_location
            + self.participation
            + self.volatility_suitability
        )

    def validate(self) -> None:
        values = [
            self.structure_regime, self.setup_quality, self.momentum,
            self.option_premium, self.vwap_location, self.participation,
            self.volatility_suitability,
        ]
        if any(value < 0 for value in values):
            raise ValueError("scoring weights must be non-negative")
        if sum(values) <= 0:
            raise ValueError("scoring weights must sum to a positive total")


@dataclass(frozen=True)
class ScoringSettings:
    weights: ScoringWeights
    alert_threshold: float = 75.0
    min_coverage_percent: float = 70.0
    min_option_contracts: int = 5
    scoring_version: str = SCORING_VERSION


# -------------------------------------------------------------- input contexts
@dataclass(frozen=True)
class StructureContext:
    regime: str | None
    regime_available: bool
    range_position: float | None = None  # latest close position within session range, 0..1
    range_position_available: bool = False


@dataclass(frozen=True)
class MomentumContext:
    direction_agreement: float | None  # 0..1 bundle strength over correlated indicators
    contributing_indicators: tuple[str, ...] = ()


@dataclass(frozen=True)
class OptionConfirmationContext:
    premium_alignment: float | None  # 0..1 strength of premium movement alignment
    contracts_covered: int = 0


@dataclass(frozen=True)
class VwapContext:
    vwap_offset: float | None  # -1..1 normalized close-vs-VWAP offset


@dataclass(frozen=True)
class ParticipationContext:
    oi_alignment: float | None  # 0..1
    volume_alignment: float | None  # 0..1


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


@dataclass(frozen=True)
class OpportunityScore:
    direction: str
    raw_score: float
    normalized_score: float
    band: str
    coverage_percent: float
    available_weight: float
    component_scores: dict[str, ComponentScore]
    unavailable_components: list[str]
    explanations: list[str]
    scoring_version: str
    coverage_sufficient: bool
    alert_eligible_by_score: bool


def scoring_settings_from_config(config: typing.Any) -> "ScoringSettings":
    """Build scoring settings from the typed application config."""
    scoring = config.scoring
    return ScoringSettings(
        weights=ScoringWeights(
            structure_regime=float(scoring.weight_structure),
            setup_quality=float(scoring.weight_setup),
            momentum=float(scoring.weight_momentum),
            option_premium=float(scoring.weight_option_premium),
            vwap_location=float(scoring.weight_vwap),
            participation=float(scoring.weight_participation),
            volatility_suitability=float(scoring.weight_volatility),
        ),
        alert_threshold=float(scoring.alert_threshold),
        min_coverage_percent=float(scoring.min_coverage_percent),
        min_option_contracts=int(scoring.min_option_contracts),
    )


def _clamp01(value: float) -> float:

    if value is None:
        return 0.0
    return max(0.0, min(1.0, float(value)))


def band_for(normalized: float) -> str:
    if normalized >= 75.0:
        return BAND_STRONG
    if normalized >= 60.0:
        return BAND_MODERATE
    if normalized >= 45.0:
        return BAND_WEAK
    return BAND_POOR


def score_opportunity(
    direction: str,
    market_context: StructureContext,
    setup_candidate: typing.Any | None,
    momentum_features: MomentumContext,
    option_confirmation: OptionConfirmationContext,
    vwap_context: VwapContext,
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

    # --- market structure and regime (correlated location views collapsed).
    regime_strength: float | None = None
    if market_context.regime_available:
        regime = market_context.regime
        desired = (
            "TRENDING_BULLISH" if direction == DIRECTION_CE else "TRENDING_BEARISH"
        )
        contrary = (
            "TRENDING_BEARISH" if direction == DIRECTION_CE else "TRENDING_BULLISH"
        )
        if regime == desired:
            regime_strength = 1.0
            explanations.append(
                f"regime {regime} aligns fully with the {direction} opportunity"
            )
        elif regime == contrary:
            regime_strength = 0.0
            explanations.append(
                f"regime {regime} is contrary to the {direction} opportunity"
            )
        elif regime == "RANGING":
            regime_strength = 0.5
            explanations.append(
                "ranging regime gives partial structure credit only"
            )
        else:
            regime_strength = 0.0
            explanations.append(
                f"regime {regime} grants no directional structure credit"
            )
    range_strength = (
        _clamp01(market_context.range_position)
        if market_context.range_position_available
        else None
    )
    if direction == DIRECTION_PE and range_strength is not None:
        range_strength = 1.0 - range_strength
    if regime_strength is not None and range_strength is not None:
        structure_strength = 0.6 * regime_strength + 0.4 * range_strength
        detail = (
            f"regime strength {regime_strength:.2f} blended with session-range "
            f"position strength {range_strength:.2f}"
        )
    elif regime_strength is not None:
        structure_strength = regime_strength
        detail = (
            f"regime strength {regime_strength:.2f}; session-range position "
            "unavailable (correlated view excluded, partial coverage)"
        )
    elif range_strength is not None:
        structure_strength = range_strength
        detail = (
            f"session-range position strength {range_strength:.2f}; regime "
            "unavailable (correlated view excluded, partial coverage)"
        )
    else:
        structure_strength = None
        detail = "no structure or regime evidence available"
    _record(
        components, unavailable, STRUCTURE, weights.structure_regime,
        structure_strength, detail,
    )

    # --- setup quality (proportional breakout depth and reward shape).
    setup_strength: float | None = None
    setup_detail = "no directional setup candidate available for this direction"
    if setup_candidate is not None:
        reference = float(getattr(setup_candidate, "reference_level"))
        entry = float(getattr(setup_candidate, "entry_trigger"))
        invalidation = float(getattr(setup_candidate, "invalidation_level"))
        risk = abs(entry - invalidation)
        reward_leg = abs(entry - reference)
        depth = abs(entry - reference)
        shape_strength = _clamp01(risk / max(reward_leg, 1e-9))
        depth_strength = _clamp01(depth / max(reward_leg, 1e-9)) if reward_leg > 0 else 0.0
        setup_strength = 0.5 + 0.5 * shape_strength
        setup_detail = (
            f"setup {getattr(setup_candidate, 'setup_type', 'unknown')}: "
            f"breakout depth {depth_strength:.2f} with invalidation-shape "
            f"strength {shape_strength:.2f} (risk {risk:.2f} vs reward leg "
            f"{reward_leg:.2f})"
        )
    _record(
        components, unavailable, SETUP, weights.setup_quality,
        setup_strength, setup_detail,
    )

    # --- momentum (single component over correlated indicator bundle).
    momentum_detail = "momentum bundle unavailable"
    momentum_strength = None
    if momentum_features.direction_agreement is not None:
        momentum_strength = _clamp01(momentum_features.direction_agreement)
        names = ", ".join(momentum_features.contributing_indicators) or "bundle"
        momentum_detail = (
            f"correlated momentum bundle ({names}) strength "
            f"{momentum_strength:.2f}; counted once, never per indicator"
        )
    _record(
        components, unavailable, MOMENTUM, weights.momentum,
        momentum_strength, momentum_detail,
    )

    # --- option premium confirmation (direction-side premium movement).
    premium_strength = None
    premium_detail = (
        "option premium confirmation unavailable: monitored premium-change "
        f"coverage below {config.min_option_contracts} contracts"
    )
    if (
        option_confirmation.premium_alignment is not None
        and option_confirmation.contracts_covered >= config.min_option_contracts
    ):
        premium_strength = _clamp01(option_confirmation.premium_alignment)
        premium_detail = (
            f"{direction}-side premium movement alignment strength "
            f"{premium_strength:.2f} over "
            f"{option_confirmation.contracts_covered} monitored contracts"
        )
    _record(
        components, unavailable, OPTION_PREMIUM, weights.option_premium,
        premium_strength, premium_detail,
    )

    # --- VWAP / price location.
    vwap_strength = None
    vwap_detail = "VWAP unavailable (index feed carries no session volume)"
    if vwap_context.vwap_offset is not None:
        offset = max(-1.0, min(1.0, float(vwap_context.vwap_offset)))
        oriented = offset if direction == DIRECTION_CE else -offset
        vwap_strength = _clamp01(0.5 + 0.5 * oriented)
        vwap_detail = (
            f"close sits {'above' if oriented >= 0 else 'below'} VWAP "
            f"(oriented offset {oriented:+.2f}); location strength "
            f"{vwap_strength:.2f}"
        )
    _record(
        components, unavailable, VWAP_LOCATION, weights.vwap_location,
        vwap_strength, vwap_detail,
    )

    # --- participation (OI and volume collapsed into one component).
    oi = participation_context.oi_alignment
    volume = participation_context.volume_alignment
    if oi is not None and volume is not None:
        participation_strength = 0.5 * _clamp01(oi) + 0.5 * _clamp01(volume)
        participation_detail = (
            f"OI alignment {_clamp01(oi):.2f} and volume alignment "
            f"{_clamp01(volume):.2f} averaged as one participation component"
        )
    elif oi is not None:
        participation_strength = _clamp01(oi)
        participation_detail = (
            f"OI alignment {_clamp01(oi):.2f}; volume side unavailable "
            "(partial coverage)"
        )
    elif volume is not None:
        participation_strength = _clamp01(volume)
        participation_detail = (
            f"volume alignment {_clamp01(volume):.2f}; OI side unavailable "
            "(partial coverage)"
        )
    else:
        participation_strength = None
        participation_detail = "participation evidence unavailable"
    _record(
        components, unavailable, PARTICIPATION, weights.participation,
        participation_strength, participation_detail,
    )

    # --- volatility suitability.
    volatility_strength = None
    volatility_detail = "volatility expansion unavailable; suitability unscored"
    if volatility_context.expansion_available and volatility_context.expansion_ratio is not None:
        ratio = float(volatility_context.expansion_ratio)
        if ratio >= 2.0:
            volatility_strength = 0.0
            volatility_detail = (
                f"expansion ratio {ratio:.2f} indicates a volatility blow-out; "
                "suitability scores zero"
            )
        elif ratio >= 1.5:
            volatility_strength = 0.4
            volatility_detail = (
                f"expansion ratio {ratio:.2f} is elevated; partial suitability"
            )
        elif ratio >= 0.8:
            volatility_strength = 1.0
            volatility_detail = (
                f"expansion ratio {ratio:.2f} sits in the suitable band"
            )
        else:
            volatility_strength = 0.5
            volatility_detail = (
                f"expansion ratio {ratio:.2f} is compressed; premium movement "
                "may be muted, partial suitability"
            )
    _record(
        components, unavailable, VOLATILITY, weights.volatility_suitability,
        volatility_strength, volatility_detail,
    )

    raw_score = sum(component.earned for component in components.values())
    available_weight = sum(
        component.maximum for component in components.values() if component.available
    )
    total_weight = weights.total
    coverage_percent = (
        available_weight / total_weight * 100.0 if total_weight > 0 else 0.0
    )
    normalized = raw_score / available_weight * 100.0 if available_weight > 0 else 0.0
    band = band_for(normalized)
    coverage_sufficient = coverage_percent >= config.min_coverage_percent
    alert_eligible = (
        coverage_sufficient
        and normalized >= config.alert_threshold
        and available_weight > 0
    )
    explanations = explanations + [
        f"component detail [{name}]: {component.detail}"
        for name, component in components.items()
    ]
    explanations.append(
        f"raw {raw_score:.1f} of available weight {available_weight:.1f} "
        f"-> normalized {normalized:.1f} ({band}); coverage "
        f"{coverage_percent:.0f}% of configured evidence"
    )
    return OpportunityScore(
        direction=direction,
        raw_score=round(raw_score, 4),
        normalized_score=round(normalized, 4),
        band=band,
        coverage_percent=round(coverage_percent, 4),
        available_weight=round(available_weight, 4),
        component_scores=components,
        unavailable_components=unavailable,
        explanations=explanations,
        scoring_version=config.scoring_version,
        coverage_sufficient=coverage_sufficient,
        alert_eligible_by_score=alert_eligible,
    )


def _record(
    components: dict[str, ComponentScore],
    unavailable: list[str],
    name: str,
    maximum: float,
    strength: float | None,
    detail: str,
) -> None:
    if strength is None or maximum <= 0:
        components[name] = ComponentScore(
            earned=0.0, maximum=maximum, available=False, detail=detail
        )
        if maximum > 0:
            unavailable.append(name)
        return
    clamped = _clamp01(strength)
    components[name] = ComponentScore(
        earned=clamped * maximum,
        maximum=maximum,
        available=True,
        detail=detail,
    )


# ------------------------------------------------ runtime context assembly
def build_scoring_contexts(
    direction: str,
    snapshot: typing.Any,
    regime_result: typing.Any,
    candidates: typing.Sequence[typing.Any],
    last_close: float | None,
) -> dict[str, typing.Any]:
    """Derive scoring input contexts from existing in-memory artifacts.

    Pure derivation only: reads the Phase 4 snapshot, the Phase 5 regime
    result, Phase 6 candidates and the latest index close; performs no IO.
    """
    price = snapshot.price
    volatility = snapshot.volatility
    chain = snapshot.chain

    regime_available = bool(
        getattr(regime_result, "regime", "INSUFFICIENT_DATA")
        not in ("INSUFFICIENT_DATA",)
    )
    structure = StructureContext(
        regime=getattr(regime_result, "regime", None),
        regime_available=regime_available,
        range_position=(
            _range_position(price, last_close) if last_close is not None else None
        ),
        range_position_available=(
            price.get("session_high").available
            and price.get("session_low").available
            and last_close is not None
        ),
    )

    setup_candidate = None
    wanted = "BULLISH" if direction == DIRECTION_CE else "BEARISH"
    for candidate in candidates:
        if getattr(candidate, "direction", None) == wanted:
            setup_candidate = candidate
            break

    momentum = _momentum_context(direction, price)

    premium_alignment, premium_count = _premium_alignment(direction, chain)
    option_confirmation = OptionConfirmationContext(
        premium_alignment=premium_alignment,
        contracts_covered=premium_count,
    )

    vwap_result = price.get("vwap")
    vwap_value = getattr(vwap_result, "value", None)
    offset = None
    if vwap_result is not None and getattr(vwap_result, "available", False) \
            and vwap_value and last_close:
        span = getattr(price.get("session_range"), "value", 0.0) or 0.0
        scale = max(0.25 * span, 1e-9)
        offset = max(-1.0, min(1.0, (last_close - vwap_value) / scale))
    vwap_context = VwapContext(vwap_offset=offset)

    oi_alignment, volume_alignment = _participation_alignments(direction, chain)
    participation = ParticipationContext(
        oi_alignment=oi_alignment, volume_alignment=volume_alignment
    )

    expansion_result = volatility.get("volatility_expansion")
    volatility_context = VolatilityContext(
        expansion_ratio=getattr(expansion_result, "value", None),
        expansion_available=bool(getattr(expansion_result, "available", False)),
    )
    return dict(
        direction=direction,
        market_context=structure,
        setup_candidate=setup_candidate,
        momentum_features=momentum,
        option_confirmation=option_confirmation,
        vwap_context=vwap_context,
        participation_context=participation,
        volatility_context=volatility_context,
    )


def _range_position(price: typing.Mapping[str, typing.Any], last_close: float) -> float | None:
    high_result = price.get("session_high")
    low_result = price.get("session_low")
    if not (getattr(high_result, "available", False) and getattr(low_result, "available", False)):
        return None
    span = float(high_result.value) - float(low_result.value)
    if span <= 0:
        return 0.5
    return _clamp01((last_close - float(low_result.value)) / span)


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
        rsi_value = float(rsi_result.value)
        oriented = (rsi_value - 50.0) / 25.0 * sign
        strengths.append(_clamp01(0.5 + 0.5 * max(-1.0, min(1.0, oriented))))
        contributing.append("RSI")
    agreement = (sum(strengths) / len(strengths)) if strengths else None
    return MomentumContext(
        direction_agreement=agreement,
        contributing_indicators=tuple(contributing),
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
        if direction == DIRECTION_CE:
            oriented = -pe_oi
        else:
            oriented = -ce_oi
        oi_alignment = _clamp01(0.5 + 0.5 * (oriented / denominator))
    volume_alignment = None
    vol_denominator = abs(ce_vol) + abs(pe_vol)
    if vol_denominator > 0:
        side = ce_vol if direction == DIRECTION_CE else pe_vol
        other = pe_vol if direction == DIRECTION_CE else ce_vol
        volume_alignment = _clamp01(0.5 + 0.5 * ((side - other) / vol_denominator))
    return oi_alignment, volume_alignment
