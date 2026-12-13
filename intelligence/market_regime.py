"""Market-regime classifier (Phase 5).

Regimes:
- TRENDING_BULLISH / TRENDING_BEARISH: sustained directional structure over
  the recent 1m close window (net move beyond an ATR-scaled threshold with
  directional consistency), optionally corroborated by EMA alignment.
- RANGING: small net move relative to dispersion, contained price structure.
- HIGH_VOLATILITY_UNCERTAIN: volatility expansion beyond threshold, or a
  whipsaw signature (high alternation with a small net move).
- INSUFFICIENT_DATA: required inputs missing/stale/unwarmed; this is a
  blocked state, not a market opinion.

Rules honoured:
- Deterministic: identical inputs (and identical evaluation history) always
  produce identical outputs; no randomness and no wall-clock dependence.
- Only a small set of price-structure inputs drives classification. EMA
  alignment, swing detail and expansion are corroborating evidence only —
  indicators never act as a mandatory checklist.
- Hysteresis: regime switches require `confirm_cycles` consecutive
  agreeing evaluations (volatility blow-outs switch immediately); direct
  trend flips additionally demand strong reversal evidence. This keeps
  minor noise from oscillating the regime.
- The classifier only labels market condition. It never creates, gate or
  sends any trade signal by itself.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass, field

REGIME_TRENDING_BULLISH = "TRENDING_BULLISH"
REGIME_TRENDING_BEARISH = "TRENDING_BEARISH"
REGIME_RANGING = "RANGING"
REGIME_HIGH_VOLATILITY_UNCERTAIN = "HIGH_VOLATILITY_UNCERTAIN"
REGIME_INSUFFICIENT_DATA = "INSUFFICIENT_DATA"

TRENDING_REGIMES = {REGIME_TRENDING_BULLISH, REGIME_TRENDING_BEARISH}

STRUCTURE_WINDOW = 20


@dataclass(frozen=True)
class RegimeThresholds:
    min_candles: int = 30
    trend_consistency: float = 0.6
    trend_atr_multiple: float = 1.5
    ranging_atr_multiple: float = 0.8
    volatility_expansion_threshold: float = 1.5
    volatility_immediate_threshold: float = 2.0
    whipsaw_alternation: float = 0.6
    confirm_cycles: int = 2

    def validate(self) -> None:
        if self.min_candles < 5:
            raise ValueError("min_candles must be at least 5")
        if not 0.3 <= self.trend_consistency <= 1.0:
            raise ValueError("trend_consistency must be within [0.3, 1.0]")
        if self.trend_atr_multiple <= 0 or self.ranging_atr_multiple <= 0:
            raise ValueError("ATR multiples must be positive")
        if self.volatility_expansion_threshold <= 1.0:
            raise ValueError("expansion threshold must exceed 1.0")
        if not 0.0 <= self.whipsaw_alternation <= 1.0:
            raise ValueError("whipsaw alternation must be within [0, 1]")
        if self.confirm_cycles < 1:
            raise ValueError("confirm_cycles must be at least 1")


@dataclass(frozen=True)
class RegimeInputs:
    """Input contract: completed 1m closes plus feature results."""

    closes: tuple[float, ...] = ()
    ema20: typing.Any = None
    ema50: typing.Any = None
    atr: typing.Any = None
    realized_volatility: typing.Any = None
    volatility_expansion: typing.Any = None
    session_range: typing.Any = None
    swing_levels: typing.Any = None

    @classmethod
    def from_parts(
        cls,
        closes: typing.Sequence[float],
        price_features: typing.Mapping[str, typing.Any],
        volatility_features: typing.Mapping[str, typing.Any],
    ) -> "RegimeInputs":
        return cls(
            closes=tuple(closes),
            ema20=price_features.get("ema20"),
            ema50=price_features.get("ema50"),
            atr=price_features.get("atr"),
            realized_volatility=volatility_features.get("realized_volatility"),
            volatility_expansion=volatility_features.get("volatility_expansion"),
            session_range=price_features.get("session_range"),
            swing_levels=price_features.get("swing_levels"),
        )


@dataclass(frozen=True)
class RegimeResult:
    regime: str
    evidence: tuple[str, ...]
    data_available: dict[str, bool] = field(default_factory=dict)
    previous_regime: str | None = None
    held_by_hysteresis: bool = False


def thresholds_from_config(config: typing.Any) -> "RegimeThresholds":
    """Build classifier thresholds from the typed application config."""
    return RegimeThresholds(
        min_candles=int(config.regime.min_candles),
        trend_consistency=float(config.regime.trend_consistency),
        trend_atr_multiple=float(config.regime.trend_atr_multiple),
        ranging_atr_multiple=float(config.regime.ranging_atr_multiple),
        volatility_expansion_threshold=float(
            config.regime.volatility_expansion_threshold
        ),
        volatility_immediate_threshold=float(
            config.regime.volatility_immediate_threshold
        ),
        whipsaw_alternation=float(config.regime.whipsaw_alternation),
        confirm_cycles=int(config.regime.confirm_cycles),
    )


def _available(feature: typing.Any) -> bool:

    return bool(feature is not None and getattr(feature, "available", False))


def _value(feature: typing.Any) -> typing.Any:
    return getattr(feature, "value", None) if feature is not None else None


class MarketRegimeClassifier:
    """Stateful, deterministic regime classifier with transition safeguards."""

    def __init__(self, thresholds: RegimeThresholds | None = None):
        self.thresholds = thresholds or RegimeThresholds()
        self.thresholds.validate()
        self._current: str | None = None
        self._pending_candidate: str | None = None
        self._pending_count: int = 0

    def reset(self) -> None:
        """Clear session-scoped state (new trading day / restart)."""
        self._current = None
        self._pending_candidate = None
        self._pending_count = 0

    def evaluate(self, inputs: RegimeInputs) -> RegimeResult:
        previous = self._current
        availability = {
            "closes_window": len(inputs.closes) >= self.thresholds.min_candles,
            "ema20": _available(inputs.ema20),
            "ema50": _available(inputs.ema50),
            "atr": _available(inputs.atr),
            "realized_volatility": _available(inputs.realized_volatility),
            "volatility_expansion": _available(inputs.volatility_expansion),
            "session_range": _available(inputs.session_range),
            "swing_levels": _available(inputs.swing_levels),
        }

        candidate, evidence = self._classify(inputs, availability)

        held = False
        if candidate == REGIME_INSUFFICIENT_DATA:
            self._current = REGIME_INSUFFICIENT_DATA
            self._pending_candidate = None
            self._pending_count = 0
        elif previous is None or previous == REGIME_INSUFFICIENT_DATA:
            self._current = candidate
            self._pending_candidate = None
            self._pending_count = 0
        elif candidate == REGIME_HIGH_VOLATILITY_UNCERTAIN and self._blowout(
            inputs
        ):
            self._current = candidate
            self._pending_candidate = None
            self._pending_count = 0
            evidence.append(
                "immediate volatility-regime switch: expansion beyond the "
                "immediate threshold"
            )
        elif candidate != previous:
            required_cycles = self._required_cycles(previous, candidate)
            if self._pending_candidate != candidate:
                self._pending_candidate = candidate
                self._pending_count = 1
            else:
                self._pending_count += 1
            if self._pending_count >= required_cycles:
                self._current = candidate
                self._pending_candidate = None
                self._pending_count = 0
                evidence.append(
                    "regime switch confirmed after consecutive agreeing "
                    "evaluations"
                )
            else:
                held = True
                evidence.append(
                    self._hold_reason(
                        previous, candidate, self._pending_count, required_cycles
                    )
                )
        else:
            self._pending_candidate = None
            self._pending_count = 0

        return RegimeResult(
            regime=self._current or REGIME_INSUFFICIENT_DATA,
            evidence=tuple(evidence),
            data_available=availability,
            previous_regime=previous,
            held_by_hysteresis=held,
        )

    # ------------------------------------------------------------------ core
    def _classify(
        self, inputs: RegimeInputs, availability: dict[str, bool]
    ) -> tuple[str, list[str]]:
        thresholds = self.thresholds
        closes = list(inputs.closes)
        evidence: list[str] = []

        required_missing = [
            name
            for name in ("closes_window", "session_range", "realized_volatility")
            if not availability[name]
        ]
        if required_missing:
            evidence.append(
                "required regime inputs unavailable or unwarmed: "
                + ", ".join(required_missing)
            )
            return REGIME_INSUFFICIENT_DATA, evidence

        window = closes[-STRUCTURE_WINDOW:]
        net = window[-1] - window[0]
        reference_price = max(abs(window[-1]), 1e-9)
        changes = [b - a for a, b in zip(window, window[1:])]
        direction = 1 if net >= 0 else -1
        agreeing = sum(1 for change in changes if (change > 0) == (direction > 0) and change != 0)
        consistency = agreeing / len(changes) if changes else 0.0
        alternations = sum(
            1 for a, b in zip(changes, changes[1:]) if (a > 0) != (b > 0)
        )
        alternation_ratio = (
            alternations / (len(changes) - 1) if len(changes) > 1 else 0.0
        )
        mean_abs_change = sum(abs(change) for change in changes) / len(changes)

        atr_value = _value(inputs.atr)
        if atr_value is not None and atr_value > 0:
            dispersion = float(atr_value)
            dispersion_basis = "ATR"
        else:
            dispersion = mean_abs_change * STRUCTURE_WINDOW / 3.0
            dispersion_basis = "mean absolute close-to-close change (ATR unavailable)"

        session_range_value = _value(inputs.session_range) or 0.0
        evidence.append(
            f"structure window: net move {net:+.2f} points "
            f"({net / reference_price * 100:.3f}% of price) over "
            f"{len(window)} completed 1m closes; directional consistency "
            f"{consistency:.2f}; dispersion basis {dispersion_basis}"
        )

        expansion = _value(inputs.volatility_expansion)
        expansion_available = availability["volatility_expansion"]
        if expansion_available and expansion is not None:
            evidence.append(
                f"volatility expansion ratio {expansion:.2f} "
                f"(threshold {thresholds.volatility_expansion_threshold:.2f})"
            )
            if expansion >= thresholds.volatility_immediate_threshold:
                return REGIME_HIGH_VOLATILITY_UNCERTAIN, evidence
        else:
            evidence.append(
                "volatility expansion unavailable; dispersion evidence "
                "carries the volatility assessment"
            )
        if (
            alternation_ratio >= thresholds.whipsaw_alternation
            and abs(net) <= thresholds.ranging_atr_multiple * dispersion
        ):
            evidence.append(
                f"whipsaw signature: alternation ratio {alternation_ratio:.2f} "
                f"with net move only {abs(net):.2f} points"
            )
            return REGIME_HIGH_VOLATILITY_UNCERTAIN, evidence

        if expansion_available and expansion is not None:
            if expansion >= thresholds.volatility_expansion_threshold:
                return REGIME_HIGH_VOLATILITY_UNCERTAIN, evidence

        trending = (
            abs(net) >= thresholds.trend_atr_multiple * dispersion
            and consistency >= thresholds.trend_consistency
        )
        if trending:
            regime = (
                REGIME_TRENDING_BULLISH if net > 0 else REGIME_TRENDING_BEARISH
            )
            evidence.append(
                f"net move {abs(net):.2f} points exceeds "
                f"{thresholds.trend_atr_multiple:g}x dispersion "
                f"({dispersion:.2f}); consistency {consistency:.2f} meets "
                f"{thresholds.trend_consistency:.2f}"
            )
            if availability["ema20"] and availability["ema50"]:
                ema20_value = float(_value(inputs.ema20))
                ema50_value = float(_value(inputs.ema50))
                aligned = (
                    ema20_value > ema50_value
                    if regime == REGIME_TRENDING_BULLISH
                    else ema20_value < ema50_value
                )
                evidence.append(
                    "EMA20 "
                    + (">" if ema20_value > ema50_value else "<")
                    + f" EMA50 ({ema20_value:.2f} vs {ema50_value:.2f}): "
                    + ("aligned with direction" if aligned
                       else "divergent (corroborating evidence only)")
                )
            else:
                evidence.append(
                    "EMA pair unavailable; trend labelled from price structure"
                )
            return regime, evidence

        evidence.append(
            f"net move {abs(net):.2f} points stays within "
            f"{thresholds.ranging_atr_multiple:g}x dispersion "
            f"({dispersion:.2f}); session range {session_range_value:.2f} points"
        )
        return REGIME_RANGING, evidence

    # -------------------------------------------------------------- guards
    def _blowout(self, inputs: RegimeInputs) -> bool:
        expansion = _value(inputs.volatility_expansion)
        return (
            _available(inputs.volatility_expansion)
            and expansion is not None
            and expansion >= self.thresholds.volatility_immediate_threshold
        )

    def _required_cycles(self, previous: str, candidate: str) -> int:
        """Confirmation cycles a candidate must survive before switching.

        Costly transitions (leaving a trend into a range, or flipping trend
        direction outright) demand one extra confirming evaluation so minor
        noise cannot oscillate the regime.
        """
        base = self.thresholds.confirm_cycles
        costly_exit = previous in TRENDING_REGIMES and candidate == REGIME_RANGING
        costly_flip = (
            previous in TRENDING_REGIMES and candidate in TRENDING_REGIMES
        )
        return base + 1 if (costly_exit or costly_flip) else base

    def _hold_reason(
        self, previous: str, candidate: str, count: int, required: int
    ) -> str:
        if previous in TRENDING_REGIMES and candidate in TRENDING_REGIMES:
            return (
                "direct trend flip held: reversal must survive the "
                f"confirmation window ({count}/{required}) before switching "
                "direction"
            )
        if previous in TRENDING_REGIMES and candidate == REGIME_RANGING:
            return (
                "trend exit held this evaluation: range label awaits "
                f"confirmation ({count}/{required}) so minor pullbacks cannot "
                "flap the regime"
            )
        return (
            "regime transition pending confirmation "
            f"({count}/{required})"
        )
