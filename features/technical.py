"""Technical feature calculations (pure functions, Phase 4).

Contracts honoured:
- Every function is pure and deterministic over its inputs.
- Warm-up rules: indicators require their full look-back (EMA n needs n
  values, RSI/ATR use Wilder smoothing seeded over period+1 observations).
  Shorter inputs yield an UNAVAILABLE result, never a partial value.
- Missing inputs stay unavailable: VWAP requires session volume for every
  contributing candle; without volume the VWAP is not fabricated.
- Results expose availability metadata (available flag + reason).

Correlation policy (documented for the scoring engine):
- EMA20/EMA50 slope, RSI and price-vs-VWAP location are all derived from
  the same close series and are strongly correlated. Later phases must
  treat them as views on a shared momentum/structure evidence group, not
  as independent votes.
- ATR and realized volatility both measure dispersion; they must feed a
  single volatility evidence group.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass

EMA_FAST_PERIOD = 20
EMA_SLOW_PERIOD = 50
RSI_PERIOD = 14
ATR_PERIOD = 14
SWING_NEIGHBORS = 2



@dataclass(frozen=True)
class FeatureResult:
    name: str
    value: typing.Any
    available: bool
    detail: str = ""


def unavailable(name: str, reason: str) -> FeatureResult:
    return FeatureResult(name=name, value=None, available=False, detail=reason)


def ema(values: list[float], period: int) -> FeatureResult:
    """Exponential moving average seeded with the SMA of the first period."""
    name = f"ema{period}"
    if period <= 0:
        raise ValueError("EMA period must be positive")
    if len(values) < period:
        return unavailable(
            name, f"warm-up unmet: {len(values)} values, need {period}"
        )
    seed = sum(values[:period]) / period
    alpha = 2.0 / (period + 1.0)
    current = seed
    for value in values[period:]:
        current = current + alpha * (value - current)
    return FeatureResult(name=name, value=current, available=True)


def ema_pair(closes: list[float]) -> dict[str, FeatureResult]:
    return {
        "ema20": ema(closes, EMA_FAST_PERIOD),
        "ema50": ema(closes, EMA_SLOW_PERIOD),
    }


def rsi(closes: list[float], period: int = RSI_PERIOD) -> FeatureResult:
    """Wilder RSI seeded with average gain/loss over the first period."""
    if len(closes) < period + 1:
        return unavailable(
            "rsi", f"warm-up unmet: {len(closes)} closes, need {period + 1}"
        )
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(closes, closes[1:]):
        change = current - previous
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for index in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[index]) / period
        avg_loss = (avg_loss * (period - 1) + losses[index]) / period
    if avg_gain == 0.0 and avg_loss == 0.0:
        return unavailable("rsi", "no price movement in the window")
    if avg_loss == 0.0:
        return FeatureResult("rsi", 100.0, True)
    rs = avg_gain / avg_loss
    return FeatureResult("rsi", 100.0 - 100.0 / (1.0 + rs), True)


def atr(candles: typing.Sequence[typing.Any], period: int = ATR_PERIOD) -> FeatureResult:
    """Wilder ATR from true ranges of completed candles."""
    if len(candles) < period + 1:
        return unavailable(
            "atr", f"warm-up unmet: {len(candles)} candles, need {period + 1}"
        )
    true_ranges: list[float] = []
    for index in range(1, len(candles)):
        current = candles[index]
        previous_close = float(candles[index - 1].close)
        high = float(current.high)
        low = float(current.low)
        true_ranges.append(
            max(high - low, abs(high - previous_close), abs(low - previous_close))
        )
    value = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        value = (value * (period - 1) + tr) / period
    return FeatureResult("atr", value, True)


def vwap(candles: typing.Sequence[typing.Any]) -> FeatureResult:
    """Session VWAP over completed candles; requires volume on every candle.

    The index feed carries no traded volume, so index VWAP is expected to be
    unavailable; it must never be approximated from price alone.
    """
    if not candles:
        return unavailable("vwap", "no completed session candles")
    numerator = 0.0
    denominator = 0.0
    for candle in candles:
        volume = candle.volume
        if volume is None:
            return unavailable(
                "vwap", "session volume missing on at least one candle"
            )
        typical = (
            float(candle.high) + float(candle.low) + float(candle.close)
        ) / 3.0
        numerator += typical * volume
        denominator += volume
    if denominator <= 0:
        return unavailable("vwap", "session volume sums to zero")
    return FeatureResult("vwap", numerator / denominator, True)


def session_range(candles: typing.Sequence[typing.Any]) -> dict[str, FeatureResult]:
    """Intraday high/low/range from completed session candles."""
    if not candles:
        return {
            "session_high": unavailable("session_high", "no completed candles"),
            "session_low": unavailable("session_low", "no completed candles"),
            "session_range": unavailable("session_range", "no completed candles"),
        }
    high = max(float(c.high) for c in candles)
    low = min(float(c.low) for c in candles)
    return {
        "session_high": FeatureResult("session_high", high, True),
        "session_low": FeatureResult("session_low", low, True),
        "session_range": FeatureResult("session_range", high - low, True),
    }


def swing_levels(
    candles: typing.Sequence[typing.Any], neighbors: int = SWING_NEIGHBORS
) -> FeatureResult:
    """Fractal swing highs/lows with `neighbors` candles on each side."""
    required = 2 * neighbors + 1
    if len(candles) < required:
        return unavailable(
            "swing_levels",
            f"warm-up unmet: {len(candles)} candles, need {required}",
        )
    highs = [float(c.high) for c in candles]
    lows = [float(c.low) for c in candles]
    swing_highs: list[float] = []
    swing_lows: list[float] = []
    for index in range(neighbors, len(candles) - neighbors):
        window_high = highs[index - neighbors : index + neighbors + 1]
        window_low = lows[index - neighbors : index + neighbors + 1]
        if highs[index] == max(window_high):
            swing_highs.append(highs[index])
        if lows[index] == min(window_low):
            swing_lows.append(lows[index])
    return FeatureResult(
        "swing_levels",
        {"highs": swing_highs[-5:], "lows": swing_lows[-5:]},
        True,
        detail=f"{len(swing_highs)} highs / {len(swing_lows)} lows detected",
    )


def prior_close(quote: typing.Any | None) -> FeatureResult:
    """Previous-session close from the feed's close-price field, if supplied."""
    if quote is None:
        return unavailable("prior_close", "no quote stored")
    close = getattr(quote, "close_price", None)
    if close is None or close <= 0:
        return unavailable("prior_close", "feed did not supply a usable close price")
    return FeatureResult("prior_close", float(close), True)


def build_price_features(
    candles_1m: typing.Sequence[typing.Any],
    quote: typing.Any | None = None,
) -> dict[str, FeatureResult]:
    """Assemble the NIFTY price-feature snapshot from completed 1m candles."""
    closes = [float(c.close) for c in candles_1m]
    features: dict[str, FeatureResult] = {}
    features.update(ema_pair(closes))
    features["rsi"] = rsi(closes)
    features["atr"] = atr(candles_1m)
    features["vwap"] = vwap(candles_1m)
    features.update(session_range(candles_1m))
    features["swing_levels"] = swing_levels(candles_1m)
    features["prior_close"] = prior_close(quote)
    return features
