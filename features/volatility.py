"""Volatility measurements (pure functions, Phase 4).

- Realized volatility: standard deviation of per-minute log returns over a
  window of completed 1m closes, expressed in points-per-minute (callers
  may rescale). Requires at least `min_observations` closes.
- Volatility expansion: ratio of the most recent half-window's realized
  volatility to the preceding half-window's; >1 means dispersion is
  expanding. Requires enough observations for both halves.

Correlation policy: these measures and ATR describe the same underlying
dispersion; consumers must treat them as one volatility evidence group.

Both functions return FeatureResult with explicit availability metadata and
never fabricate values from partial windows.
"""

from __future__ import annotations

import math
import typing

from features.technical import FeatureResult, unavailable

REALIZED_VOL_WINDOW = 30
MIN_OBSERVATIONS = 10


def _std_log_returns(closes: list[float]) -> float | None:
    if len(closes) < MIN_OBSERVATIONS:
        return None
    returns: list[float] = []
    for previous, current in zip(closes, closes[1:]):
        if previous <= 0:
            return None
        returns.append(math.log(current / previous))
    if len(returns) < MIN_OBSERVATIONS - 1:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / len(returns)
    return math.sqrt(variance)


def realized_volatility(
    closes: list[float],
    window: int = REALIZED_VOL_WINDOW,
) -> FeatureResult:
    recent = closes[-window:]
    value = _std_log_returns(recent)
    if value is None:
        return unavailable(
            "realized_volatility",
            f"warm-up unmet: {len(recent)} closes in window, need "
            f"{MIN_OBSERVATIONS}",
        )
    return FeatureResult("realized_volatility", value, True)


def volatility_expansion(
    closes: list[float],
    window: int = REALIZED_VOL_WINDOW,
) -> FeatureResult:
    half = max(window // 2, MIN_OBSERVATIONS)
    if len(closes) < 2 * half:
        return unavailable(
            "volatility_expansion",
            f"warm-up unmet: {len(closes)} closes, need {2 * half}",
        )
    recent_half = closes[-half:]
    prior_half = closes[-2 * half : -half]
    recent_vol = _std_log_returns(recent_half)
    prior_vol = _std_log_returns(prior_half)
    if recent_vol is None or prior_vol is None:
        return unavailable(
            "volatility_expansion", "insufficient returns in comparison halves"
        )
    if prior_vol == 0.0:
        return unavailable(
            "volatility_expansion", "baseline half-window has zero dispersion"
        )
    return FeatureResult("volatility_expansion", recent_vol / prior_vol, True)


def build_volatility_features(closes: list[float]) -> dict[str, FeatureResult]:
    return {
        "realized_volatility": realized_volatility(closes),
        "volatility_expansion": volatility_expansion(closes),
    }
