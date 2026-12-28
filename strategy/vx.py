"""VX: volatility-expansion state machine (frozen research rules).

Pure functions over COMPLETED 1-minute candles. No I/O, no clock, no broker, no
options: it answers one question, "did the latest completed candle confirm or
reject an expansion candle?". Everything downstream (contract choice, premium
risk, alert, persistence) lives elsewhere.

The rules are the frozen research implementation (`vx_signals` plus the
`clamp_stop` stage of the research simulator), unchanged:

  Expansion candle X (the second-to-last completed candle):
    * range(X) >= 2.0 x the mean range of the 10 candles immediately before X;
    * X's high breaks the highest high (or its low the lowest low) of those 10;
    * X closes in its outer third: close location (close-low)/range >= 2/3 for an
      up expansion, <= 1/3 for a down expansion.
  Next completed candle R decides, with CONTINUE tested first so one expansion
  can never produce signals in both directions:
    CONTINUE (up):  R.close > X.close  and  R.low  > X.midpoint     -> trade the expansion direction
    REJECT   (up):  R.close < X.midpoint
                    or (R.high >= X.high and R.close < X.close and R closes in its lower half)
                                                                   -> trade the opposite direction
    mirrored for a down expansion. Anything else: NO SIGNAL, the setup is discarded.
  Underlying stop (invalidation):
    CONTINUE: X midpoint -/+ 0.25 ATR(R);   REJECT: extreme of (X, R) +/- 0.25 ATR(R).
  The stop distance from the entry price is clamped to [1, 4] ATR by `clamp_stop`
  (below 1 ATR it is widened to 1 ATR; above 4 ATR the signal is skipped).
  ATR is Wilder(14) over the supplied series, seeded with the first true range.
  Target is 2R (applied to the option premium by the risk layer, never by
  translating index points into premium).

Session rules from the research: X must start at 09:30 or later, R must start no
later than 14:45, and at least 10 candles of the same session must precede X.

Live-safety additions that do not change any rule: candles must be complete,
contiguous one-minute candles of one session (a missing minute inside the
12-candle window means no evaluation, never an invented candle).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import typing

BULLISH = "BULLISH"
BEARISH = "BEARISH"
CONTINUE = "CONTINUE"
REJECT = "REJECT"
MINUTE = dt.timedelta(minutes=1)


@dataclasses.dataclass(frozen=True)
class VXSettings:
    """Frozen research parameters. Do not tune; changing them is a new strategy."""

    lookback: int = 10
    size_multiple: float = 2.0
    outer_fraction: float = 2.0 / 3.0
    stop_buffer_atr: float = 0.25
    atr_period: int = 14
    min_stop_atr: float = 1.0
    max_stop_atr: float = 4.0
    first_expansion_time: str = "09:30"
    last_confirmation_time: str = "14:45"

    def validate(self) -> None:
        if self.lookback < 2 or self.size_multiple <= 1.0:
            raise ValueError("lookback must be >= 2 and size_multiple > 1")
        if not 0.5 < self.outer_fraction < 1.0:
            raise ValueError("outer_fraction must be within (0.5, 1)")
        if self.stop_buffer_atr < 0 or self.atr_period < 2:
            raise ValueError("stop buffer must be non-negative and the ATR period >= 2")
        if not 0 < self.min_stop_atr <= self.max_stop_atr:
            raise ValueError("stop clamp must satisfy 0 < min <= max")


FROZEN_SETTINGS = VXSettings()


@dataclasses.dataclass(frozen=True)
class CandleView:
    """Immutable OHLC copy of a completed candle, safe to persist."""

    start: dt.datetime
    open: float
    high: float
    low: float
    close: float

    @property
    def range(self) -> float:
        return self.high - self.low

    @property
    def midpoint(self) -> float:
        return (self.high + self.low) / 2.0

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "start": self.start.isoformat(), "open": self.open, "high": self.high,
            "low": self.low, "close": self.close,
        }


def view_of(candle: typing.Any) -> CandleView:
    return CandleView(
        start=candle.start, open=float(candle.open), high=float(candle.high),
        low=float(candle.low), close=float(candle.close),
    )


@dataclasses.dataclass(frozen=True)
class VXSignal:
    """One VX signal: an expansion candle plus the candle that confirmed or rejected it."""

    signal_id: str
    module: str  # CONTINUE or REJECT
    direction: str  # BULLISH or BEARISH (the TRADE direction)
    expansion_direction: str  # direction of the expansion candle
    expansion: CandleView
    confirmation: CandleView
    atr: float  # Wilder ATR at the confirmation candle
    stop_level: float  # raw underlying invalidation level, before the 1-4 ATR clamp
    mean_prior_range: float
    signal_time: dt.datetime  # close of the confirmation candle = when the alert is raised

    @property
    def sign(self) -> int:
        return 1 if self.direction == BULLISH else -1

    @property
    def option_type(self) -> str:
        return "CE" if self.direction == BULLISH else "PE"

    def evidence(self) -> tuple[str, ...]:
        x, r = self.expansion, self.confirmation
        return (
            f"expansion candle {x.start:%H:%M}: range {x.range:.1f} = "
            f"{x.range / self.mean_prior_range:.2f}x the prior-10 mean {self.mean_prior_range:.1f}, "
            f"{self.expansion_direction.lower()} break of the 10-candle range",
            f"confirmation candle {r.start:%H:%M}: close {r.close:.1f} vs expansion close "
            f"{x.close:.1f} and midpoint {x.midpoint:.1f} -> {self.module}",
        )


def _minutes_of(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def wilder_atr(candles: typing.Sequence[typing.Any], period: int = 14) -> list[float]:
    """Wilder ATR at every candle. True range uses the previous candle's close
    (including across days, as in the research); the first candle seeds with its range."""
    out: list[float] = []
    atr = 0.0
    previous_close: float | None = None
    for index, candle in enumerate(candles):
        high, low = float(candle.high), float(candle.low)
        if previous_close is None:
            true_range = high - low
        else:
            true_range = max(high - low, abs(high - previous_close), abs(low - previous_close))
        atr = true_range if index == 0 else (atr * (period - 1) + true_range) / period
        out.append(atr)
        previous_close = float(candle.close)
    return out


def clamp_stop(
    entry: float, stop: float, atr: float, direction: str, settings: VXSettings = FROZEN_SETTINGS
) -> float | None:
    """Apply the frozen 1-4 ATR stop-distance clamp.

    Returns the stop to use, or None when the stop is farther than `max_stop_atr`
    (the signal is skipped). A stop on the wrong side of the entry is also None.
    """
    if atr is None or atr <= 0:
        return None
    bullish = direction == BULLISH
    risk = abs(entry - stop)
    if risk < settings.min_stop_atr * atr:
        stop = entry - settings.min_stop_atr * atr if bullish else entry + settings.min_stop_atr * atr
    elif risk > settings.max_stop_atr * atr:
        return None
    if (bullish and stop >= entry) or (not bullish and stop <= entry):
        return None
    return stop


def _contiguous_session(candles: typing.Sequence[typing.Any]) -> bool:
    """Candles are one session of consecutive, complete one-minute candles."""
    for left, right in zip(candles, candles[1:]):
        if right.start - left.start != MINUTE or right.start.date() != left.start.date():
            return False
    return all(getattr(c, "complete", True) for c in candles)


def evaluate_pair(
    candles: typing.Sequence[typing.Any],
    index_of_confirmation: int,
    atr_series: typing.Sequence[float],
    settings: VXSettings = FROZEN_SETTINGS,
) -> VXSignal | None:
    """Evaluate expansion candle `index-1` and confirmation candle `index`.

    `candles` must contain every completed candle up to the confirmation candle
    (earlier ones are the lookback); nothing after it is ever read.
    """
    n = settings.lookback
    r_idx = index_of_confirmation
    x_idx = r_idx - 1
    window_start = x_idx - n
    if window_start < 0:
        return None
    segment = candles[window_start: r_idx + 1]
    if not _contiguous_session(segment):
        return None
    x_candle, r_candle = candles[x_idx], candles[r_idx]
    x_minutes = x_candle.start.hour * 60 + x_candle.start.minute
    r_minutes = r_candle.start.hour * 60 + r_candle.start.minute
    if x_minutes < _minutes_of(settings.first_expansion_time):
        return None
    if r_minutes > _minutes_of(settings.last_confirmation_time):
        return None
    prior = candles[window_start:x_idx]
    mean_range = sum(float(c.high) - float(c.low) for c in prior) / n
    x_high, x_low, x_close = float(x_candle.high), float(x_candle.low), float(x_candle.close)
    x_range = x_high - x_low
    if mean_range <= 0 or x_range < settings.size_multiple * mean_range:
        return None
    location = (x_close - x_low) / x_range
    if location >= settings.outer_fraction and x_high > max(float(c.high) for c in prior):
        expansion_sign = 1
    elif location <= 1 - settings.outer_fraction and x_low < min(float(c.low) for c in prior):
        expansion_sign = -1
    else:
        return None
    mid = (x_high + x_low) / 2.0
    r_high, r_low, r_close = float(r_candle.high), float(r_candle.low), float(r_candle.close)
    r_range = (r_high - r_low) or 1e-9
    r_location = (r_close - r_low) / r_range
    atr = float(atr_series[r_idx])
    buffer = settings.stop_buffer_atr * atr
    if expansion_sign == 1:
        cont = r_close > x_close and r_low > mid
        rej = r_close < mid or (r_high >= x_high and r_close < x_close and r_location <= 0.5)
    else:
        cont = r_close < x_close and r_high < mid
        rej = r_close > mid or (r_low <= x_low and r_close > x_close and r_location >= 0.5)
    if cont:
        module, trade_sign = CONTINUE, expansion_sign
        stop = (mid - buffer) if expansion_sign == 1 else (mid + buffer)
    elif rej:
        module, trade_sign = REJECT, -expansion_sign
        high_ext, low_ext = max(x_high, r_high), min(x_low, r_low)
        stop = (high_ext + buffer) if expansion_sign == 1 else (low_ext - buffer)
    else:
        return None
    direction = BULLISH if trade_sign == 1 else BEARISH
    signal_time = r_candle.start + MINUTE
    return VXSignal(
        signal_id=f"VX-{x_candle.start:%Y%m%d-%H%M}-{module}-{'UP' if trade_sign == 1 else 'DN'}",
        module=module,
        direction=direction,
        expansion_direction=BULLISH if expansion_sign == 1 else BEARISH,
        expansion=view_of(x_candle),
        confirmation=view_of(r_candle),
        atr=atr,
        stop_level=float(stop),
        mean_prior_range=mean_range,
        signal_time=signal_time,
    )


def detect_signals(
    candles: typing.Sequence[typing.Any], settings: VXSettings = FROZEN_SETTINGS
) -> list[VXSignal]:
    """Every VX signal in a completed-candle series (replay and tests).

    Each signal is evaluated using only candles up to its confirmation candle.
    """
    settings.validate()
    atr_series = wilder_atr(candles, settings.atr_period)
    out: list[VXSignal] = []
    for r_idx in range(settings.lookback + 1, len(candles)):
        signal = evaluate_pair(candles, r_idx, atr_series, settings)
        if signal is not None:
            out.append(signal)
    return out


@dataclasses.dataclass
class VXCounters:
    """Funnel counters for logging (reset-free, in memory)."""

    evaluated: int = 0
    signals: int = 0
    continue_signals: int = 0
    reject_signals: int = 0


class VXEngine:
    """Stateful live wrapper: evaluates each newly completed candle exactly once."""

    def __init__(self, settings: VXSettings = FROZEN_SETTINGS):
        settings.validate()
        self.settings = settings
        self.counters = VXCounters()
        self._last_evaluated: dt.datetime | None = None

    def update(self, candles: typing.Sequence[typing.Any]) -> list[VXSignal]:
        """Return the signal (0 or 1) produced by the newest completed candle.

        Safe to call every loop iteration: a candle is evaluated once, and an
        incomplete or stale series is ignored.
        """
        if len(candles) < self.settings.lookback + 2:
            return []
        latest = candles[-1]
        if not getattr(latest, "complete", True):
            return []
        if self._last_evaluated is not None and latest.start <= self._last_evaluated:
            return []
        # A restart or a data gap may leave candles unevaluated; only the newest pair
        # is considered live (an older signal would already be stale).
        self._last_evaluated = latest.start
        self.counters.evaluated += 1
        atr_series = wilder_atr(candles, self.settings.atr_period)
        signal = evaluate_pair(candles, len(candles) - 1, atr_series, self.settings)
        if signal is None:
            return []
        self.counters.signals += 1
        if signal.module == CONTINUE:
            self.counters.continue_signals += 1
        else:
            self.counters.reject_signals += 1
        return [signal]


@dataclasses.dataclass(frozen=True)
class VXCandidate:
    """Minimal candidate object the shared contract selector needs (id, direction, validity)."""

    candidate_id: str
    direction: str
    expiry: dt.datetime  # last moment the alert may still be raised

    def is_expired_as_of(self, exchange_now: dt.datetime) -> bool:
        return exchange_now is not None and exchange_now > self.expiry


def candidate_for(signal: VXSignal, validity_seconds: float) -> VXCandidate:
    return VXCandidate(
        candidate_id=signal.signal_id,
        direction=signal.direction,
        expiry=signal.signal_time + dt.timedelta(seconds=validity_seconds),
    )
