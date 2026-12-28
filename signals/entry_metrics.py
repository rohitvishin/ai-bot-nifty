"""Entry-quality instrumentation (analysis only; never used by any decision).

Pure functions that describe an opportunity at signal time and at its
outcome. Nothing here can block, alter or delay a signal: callers treat any
failure as "not measured" and store NULL. A value that cannot be measured
from real data is None, never an estimate.

All price inputs are NIFTY index values from completed 1m candles built from
the live feed. ATR and EMA20 are the engine's own 1m features (Wilder ATR(14)
and EMA(20) on completed 1m closes) - the same values the pipeline already
computes each cycle.

Definitions (direction-signed: positive = in the trade's direction)
------------------------------------------------------------------
Market leg (zigzag with an ATR-scaled reversal threshold):
  R = LEG_REVERSAL_ATR_MULTIPLE x ATR_at_signal.
  Walk backwards over today's completed 1m candles that closed at or before
  the signal. For a bullish signal keep the running lowest low L; the leg
  starts at L as soon as an earlier candle's high is >= L + R (price fell at
  least R into L, so L is a confirmed swing low). Bearish mirrors this with
  the running highest high H and an earlier low <= H - R.
  If the walk reaches the first available candle without that confirmation:
  when that candle is the session's first (it starts at MARKET_OPEN) the leg
  starts at the running extreme (a leg from the open); otherwise history is
  incomplete (for example after a mid-session restart) and every leg field
  is None.
  Pullbacks inside the leg do not end it. The zigzag above would end a
  breakout/retest leg at the retest low (the retest is itself a reversal of
  at least R), so the leg of a breakout setup would be measured from the
  retest and almost always look FRESH. After the start is found, it is moved
  back to the previous swing low whenever the swing into the start is only a
  pullback: the start is a higher low and the pullback retraced at most
  LEG_MAX_RETRACEMENT (0.5) of the preceding advance. Bearish mirrors this.
  The merge repeats; a deeper retracement, or a lower low, ends the leg.
  leg_direction is the signal's direction; leg_move_points = spot - L
  (bullish) or H - spot (bearish); leg_move_atr = leg_move_points / ATR.
EMA20 distance: spot - EMA20 (bullish) or EMA20 - spot (bearish); _atr = / ATR.
breakout_extension_points: spot - reference (bullish) or reference - spot
  (bearish). By design this equals the report script's ext_pts, computed
  here from exact values instead of alert text.
underlying_risk_points: |spot - invalidation level| (the script's risk_pts).
breakout_to_signal_seconds: decision time minus the CLOSE of the breakout
  candle (rejection setups: the rejection candle), i.e. start + 60 s. The
  script's brk_to_sig_min is measured from the candle START, so
  brk_to_sig_min * 60 = breakout_to_signal_seconds + 60.
retest_price: breakout setups - lowest retest low (bullish) / highest retest
  high (bearish); rejection setups - the probe extreme beyond the reference.
Outcome:
  outcome_duration_seconds = outcome time - signal time.
  completed_candles_before_outcome = number of 1m candle closes (minute
    boundaries) strictly after the signal and at or before the outcome.
  underlying_price_at_outcome = latest NIFTY LTP when the outcome was
    recorded, only if that quote is fresh and the outcome is being recorded
    live (not a later restart catch-up); otherwise None.
  breakout_level_reclaimed = whether NIFTY was back on the wrong side of the
    breakout reference AT the outcome moment: below it for CE, above it for
    PE. None if either value is missing.
  five_minute_market_regime = the engine's regime classifier evaluated once,
    without hysteresis, on today's completed 5m NIFTY candles (features
    computed on 5m candles; min_candles FIVE_MINUTE_MIN_CANDLES, other
    thresholds from config). INSUFFICIENT_DATA is a real value (too little
    5m history), not a missing one.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import typing

from features.technical import build_price_features
from features.volatility import build_volatility_features
from intelligence.market_regime import (
    MarketRegimeClassifier,
    RegimeInputs,
    RegimeThresholds,
)

METRICS_VERSION = 1
LEG_REVERSAL_ATR_MULTIPLE = 1.5
LEG_MAX_RETRACEMENT = 0.5  # pullback up to this fraction of the prior swing stays inside the leg
FIVE_MINUTE_MIN_CANDLES = 20  # EMA20 needs 20 closes; 100 minutes of 5m data
MINUTE = dt.timedelta(minutes=1)
BULLISH = "BULLISH"
BEARISH = "BEARISH"


def _positive(value: typing.Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _r(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _signed(value: float, reference: float, bullish: bool) -> float:
    return value - reference if bullish else reference - value


Bar = tuple[dt.datetime, float, float]  # (start, high, low) in direction-signed prices


def _walk_back(bars: typing.Sequence[Bar], threshold: float) -> tuple[dt.datetime, float, bool] | None:
    """The plain reversal walk on bars signed so the leg is bullish.
    Returns (time, price, confirmed): `confirmed` is False when the walk reached
    the first bar without finding a reversal of `threshold`."""
    extreme: tuple[dt.datetime, float] | None = None
    for start, high, low in reversed(bars):
        if extreme is not None and high >= extreme[1] + threshold:
            return extreme[0], extreme[1], True
        if extreme is None or low < extreme[1]:
            extreme = (start, low)
    if extreme is None:
        return None
    return extreme[0], extreme[1], False


def _swing_pivots(
    bars: typing.Sequence[Bar], threshold: float
) -> list[tuple[dt.datetime, float, str]]:
    """Alternating zigzag pivots (time, price, "H"/"L") over signed bars.
    A swing needs two different bars; the final pivot is the running extreme."""
    hi = lo = None
    state: str | None = None
    ext: tuple[dt.datetime, float] | None = None
    pivots: list[tuple[dt.datetime, float, str]] = []
    for start, high, low in bars:
        if state is None:
            if hi is None or high > hi[1]:
                hi = (start, high)
            if lo is None or low < lo[1]:
                lo = (start, low)
            if hi[0] != lo[0] and hi[1] - lo[1] >= threshold:
                if hi[0] > lo[0]:
                    pivots.append((lo[0], lo[1], "L"))
                    state, ext = "up", hi
                else:
                    pivots.append((hi[0], hi[1], "H"))
                    state, ext = "down", lo
        elif state == "up":
            if high > ext[1]:
                ext = (start, high)
            elif ext[1] - low >= threshold:
                pivots.append((ext[0], ext[1], "H"))
                state, ext = "down", (start, low)
        else:
            if low < ext[1]:
                ext = (start, low)
            elif high - ext[1] >= threshold:
                pivots.append((ext[0], ext[1], "L"))
                state, ext = "up", (start, high)
    if state is not None:
        pivots.append((ext[0], ext[1], "H" if state == "up" else "L"))
    return pivots


def _merge_pullbacks(
    bars: typing.Sequence[Bar],
    start: tuple[dt.datetime, float],
    threshold: float,
    max_retracement: float,
    history_from_open: bool,
) -> tuple[dt.datetime, float]:
    """Extend the leg start back over pullbacks that did not retrace the prior swing.
    Works on zigzag swing pivots. The latest swing low is moved back to the
    previous swing low while it is a higher low and the pullback into it was at
    most `max_retracement` of the advance before it. The result is never later
    than `start`: the plain reversal walk's answer is the floor (it can be fooled
    by a few noisy candles into a tiny leg; the swing pivots are not)."""
    pivots = _swing_pivots(bars, threshold)
    lows = [i for i, pivot in enumerate(pivots) if pivot[2] == "L"]
    if not lows:
        return start
    index = lows[-1]
    merged = index
    while merged >= 2:
        earlier_low, peak, latest = pivots[merged - 2], pivots[merged - 1], pivots[merged]
        swing = peak[1] - earlier_low[1]
        if (
            swing > 0
            and latest[1] >= earlier_low[1]
            and peak[1] - latest[1] <= max_retracement * swing
        ):
            merged -= 2
        else:
            break
    if merged == 0 and not history_from_open:
        return start  # the earliest pivot is only the edge of the data we hold
    origin = pivots[merged]
    return (origin[0], origin[1]) if origin[0] < start[0] else start


def find_leg_start(
    candles_1m: typing.Sequence[typing.Any],
    direction: str,
    signal_at: dt.datetime,
    atr_value: float | None,
    session_open: dt.time,
    max_retracement: float | None = LEG_MAX_RETRACEMENT,
) -> tuple[dt.datetime, float] | None:
    """(start time, start price) of the leg ending at the signal, or None.

    `max_retracement=None` is the plain reversal walk (a pullback of one
    reversal threshold ends the leg); otherwise pullbacks of at most that
    fraction of the preceding swing are absorbed into the leg (see the module
    docstring)."""
    atr_value = _positive(atr_value)
    if atr_value is None or direction not in (BULLISH, BEARISH):
        return None
    day = signal_at.date()
    candles = [
        c for c in candles_1m
        if c.start.date() == day and c.start + MINUTE <= signal_at
    ]
    if not candles:
        return None
    threshold = LEG_REVERSAL_ATR_MULTIPLE * atr_value
    bullish = direction == BULLISH
    # bearish is the bullish problem on negated prices
    if bullish:
        bars = [(c.start, float(c.high), float(c.low)) for c in candles]
    else:
        bars = [(c.start, -float(c.low), -float(c.high)) for c in candles]
    walked = _walk_back(bars, threshold)
    first = candles[0].start
    from_open = (first.hour, first.minute) == (session_open.hour, session_open.minute)
    if walked is None or (not walked[2] and not from_open):
        return None  # history incomplete; the true start may lie earlier
    start = (walked[0], walked[1])
    if max_retracement is not None and walked[2]:
        start = _merge_pullbacks(bars, start, threshold, max_retracement, from_open)
    return (start[0], start[1] if bullish else -start[1])


def build_entry_metrics(
    *,
    direction: str,
    signal_at: dt.datetime,
    spot: float | None,
    reference: float | None,
    invalidation: float | None,
    breakout_at: dt.datetime | None,
    retest_price: float | None,
    candles_1m: typing.Sequence[typing.Any],
    atr_value: float | None,
    ema20_value: float | None,
    session_open: dt.time,
) -> dict[str, typing.Any]:
    """Entry-quality values for one signal; unmeasurable values are None."""
    bullish = direction == BULLISH
    spot = _positive(spot)
    atr_value = _positive(atr_value)
    ema20_value = _positive(ema20_value)
    reference = _positive(reference)
    invalidation = _positive(invalidation)
    metrics: dict[str, typing.Any] = {
        "metrics_version": METRICS_VERSION,
        "spot_at_signal": _r(spot, 2),
        "breakout_reference": _r(reference, 2),
        "retest_price": _r(_positive(retest_price), 2),
        "atr_at_signal": _r(atr_value),
        "ema20_at_signal": _r(ema20_value),
        "breakout_extension_points": None,
        "underlying_risk_points": None,
        "breakout_to_signal_seconds": None,
        "ema20_distance_points": None,
        "ema20_distance_atr": None,
        "leg_start_time": None,
        "leg_start_price": None,
        "leg_direction": None,
        "leg_move_points": None,
        "leg_move_atr": None,
    }
    if spot is not None and reference is not None:
        metrics["breakout_extension_points"] = _r(_signed(spot, reference, bullish), 2)
    if spot is not None and invalidation is not None:
        metrics["underlying_risk_points"] = _r(abs(spot - invalidation), 2)
    if isinstance(breakout_at, dt.datetime):
        metrics["breakout_to_signal_seconds"] = _r(
            (signal_at - (breakout_at + MINUTE)).total_seconds(), 3
        )
    if spot is not None and ema20_value is not None:
        distance = _signed(spot, ema20_value, bullish)
        metrics["ema20_distance_points"] = _r(distance, 2)
        if atr_value is not None:
            metrics["ema20_distance_atr"] = _r(distance / atr_value)
    if spot is not None:
        leg = find_leg_start(candles_1m, direction, signal_at, atr_value, session_open)
        if leg is not None:
            move = _signed(spot, leg[1], bullish)
            metrics.update(
                leg_start_time=leg[0].isoformat(),
                leg_start_price=_r(leg[1], 2),
                leg_direction=direction,
                leg_move_points=_r(move, 2),
                leg_move_atr=_r(move / atr_value) if atr_value else None,
            )
    return metrics


def completed_candles_between(start: dt.datetime, end: dt.datetime) -> int:
    """Number of minute boundaries b with start < b <= end."""
    if end <= start:
        return 0
    first = start.replace(second=0, microsecond=0) + MINUTE
    last = end.replace(second=0, microsecond=0)
    if last < first:
        return 0
    return int((last - first) / MINUTE) + 1


def build_outcome_metrics(
    *,
    signal_at: dt.datetime,
    outcome_at: dt.datetime,
    buy_direction: str,
    breakout_reference: float | None,
    underlying_price: float | None,
    five_minute_regime: str | None,
) -> dict[str, typing.Any]:
    underlying_price = _positive(underlying_price)
    reference = _positive(breakout_reference)
    reclaimed = None
    if underlying_price is not None and reference is not None:
        if buy_direction == "BUY_CE":
            reclaimed = underlying_price < reference
        elif buy_direction == "BUY_PE":
            reclaimed = underlying_price > reference
    return {
        "outcome_duration_seconds": _r((outcome_at - signal_at).total_seconds(), 3),
        "completed_candles_before_outcome": completed_candles_between(signal_at, outcome_at),
        "underlying_price_at_outcome": _r(underlying_price, 2),
        "breakout_level_reclaimed": reclaimed,
        "five_minute_market_regime": five_minute_regime,
    }


def five_minute_regime(
    candles_5m: typing.Sequence[typing.Any],
    thresholds: RegimeThresholds,
    as_of: dt.datetime,
) -> str:
    """One hysteresis-free regime label from today's completed 5m candles."""
    day = as_of.date()
    today = [c for c in candles_5m if c.start.date() == day]
    closes = [float(c.close) for c in today]
    inputs = RegimeInputs.from_parts(
        closes=closes,
        price_features=build_price_features(today),
        volatility_features=build_volatility_features(closes),
    )
    settings = dataclasses.replace(thresholds, min_candles=FIVE_MINUTE_MIN_CANDLES)
    return MarketRegimeClassifier(settings).evaluate(inputs).regime


class LatestValue:
    """Thread-safe holder for a value computed on one thread, read on another."""

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._value: typing.Any = None
        self._at: dt.datetime | None = None

    def set(self, value: typing.Any, at: dt.datetime) -> None:
        with self._lock:
            self._value, self._at = value, at

    def get(self, now: dt.datetime, max_age_seconds: float) -> typing.Any:
        with self._lock:
            if self._at is None or (now - self._at).total_seconds() > max_age_seconds:
                return None
            return self._value
