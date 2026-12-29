"""M1-CONF: one-minute stretch-reversal setup with two-close confirmation.

Pure functions and an explicit-state engine over COMPLETED 1-minute candles. No
I/O, no clock, no broker, no options, no database. The caller persists `M1State`
and everything downstream (contract choice, premium risk, alert) lives elsewhere.
This module imports nothing from the VX strategy.

SOURCE AND LIMITATION
  The frozen research file (`/tmp/research/early/models.py`) was not available, so
  its checksum could not be verified. These rules implement the documented M1-CONF
  specification and the owner-approved decisions D1, D3, D4, D6, D7, D8, D9 in
  `docs/M1_CONF_IMPLEMENTATION_PLAN.md`. Exact reproduction of the historical
  research results is NOT claimed.

  Docstring discrepancy: the research docstring said "no setup bar in the prior 5
  bars", but its executable code checked only the previous bar. This module follows
  the code: only the immediately preceding bar is checked (D4).

RULES (bullish; bearish is the exact mirror)
  Indicators (whole series, carried across sessions):
    EMA20: ema[0] = close[0]; ema[i] = ema[i-1] + (2/21) * (close[i] - ema[i-1]).
    ATR14: Wilder. TR[0] = high-low; TR[i] uses close[i-1] (also across days);
           atr[0] = TR[0]; atr[i] = (13 * atr[i-1] + TR[i]) / 14.
    Setup detection needs >= 5 earlier sessions in the series (D9 warm-up).
  Setup candle s (all inclusive, D1), using EMA20 and ATR at s:
    (EMA - close) / ATR >= 2.0
    lower wick (min(open, close) - low) / range >= 0.5
    close in the top 40%: (high - close) / range <= 0.4
    range >= 0.8 * ATR
    session bar index k >= 25 (25 completed regular-session candles precede s, D3)
    candle s-1 is not itself a setup candle of the same direction (D4)
  One armed setup per direction; later same-direction setups are ignored while it
  is armed (D7). Directions are independent.
  On each later completed candle i (offset = i - s):
    CANCEL   close[i] < low[s]                        (any offset >= 1; checked first)
    CONFIRM  2 <= offset <= 5 and close[i] > high[s] and close[i-1] > high[s]
    EXPIRE   offset == 5 without confirmation
  Stop (confirmation candle c):
    raw  = min(low[s..c]) - 0.25 * ATR[c]
    distance from entry (close[c]) is clamped to [1, 4] * ATR[c] (D8).
  Cooldown (D6): after an ALERTED signal confirmed on candle c, the next 10
  completed candles (c+1 .. c+10) cannot produce a same-direction signal. The signal
  candle is not counted. Directions are independent.
  Signal time: close of candle c = start[c] + 1 minute.

OWNER DECISIONS (see docs/M1_CONF_IMPLEMENTATION_PLAN.md)
  P1 (D2)  EMA20 and ATR are taken at the setup candle itself.
  P2 (D10) A setup still armed when a new session starts expires
           ("session ended"). No confirmation crosses a session boundary.
  P3 (D11) The cooldown starts only when the signal passed contract validation and
           risk checks and its alert was recorded. The engine never starts it on
           its own: the caller applies `M1State.with_alert` after the alert. A
           rejected or blocked signal does not consume the cooldown.
  P4       A confirmation inside the cooldown ends the setup as CANCELLED with
           reason COOLDOWN_BLOCKED; the setup does not wait for a later candle.
  P5       After cancellation or expiry on candle i, candle i may arm a new setup,
           subject to every setup rule including the previous-bar rule (D4).
  P6       The 1-4 ATR clamp measures the stop distance from the confirmation
           close; the stop itself is the setup..confirmation extreme +/- 0.25 ATR.
  Ordering on one candle: cancellation, then confirmation (setup+2..setup+5,
  inclusive), then expiry. A valid confirmation on setup+5 is accepted, not expired.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import typing

STRATEGY_NAME = "M1-CONF"
BULLISH = "BULLISH"
BEARISH = "BEARISH"
DIRECTIONS = (BULLISH, BEARISH)
MINUTE = dt.timedelta(minutes=1)

# Strategy-level outcomes. Downstream statuses (ALERTED, VALIDATION_REJECTED,
# RISK_BLOCKED, SKIPPED_ACTIVE) are assigned by the integration layer.
ARMED = "ARMED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"
CONFIRMED = "CONFIRMED"
# Reason code (not a status) for a confirmation that fell inside the cooldown (P4).
COOLDOWN_BLOCKED = "COOLDOWN_BLOCKED"


@dataclasses.dataclass(frozen=True)
class M1Settings:
    """Specified M1-CONF constants. Not tunable: changing them is a new strategy."""

    ema_period: int = 20
    atr_period: int = 14
    min_stretch_atr: float = 2.0
    min_wick_fraction: float = 0.5
    close_zone_fraction: float = 0.4
    min_range_atr: float = 0.8
    min_session_bars: int = 25
    confirm_first_offset: int = 2
    confirm_last_offset: int = 5
    stop_buffer_atr: float = 0.25
    min_stop_atr: float = 1.0
    max_stop_atr: float = 4.0
    cooldown_bars: int = 10
    warmup_sessions: int = 5
    session_open: str = "09:15"

    def validate(self) -> None:
        if self.ema_period < 2 or self.atr_period < 2:
            raise ValueError("indicator periods must be >= 2")
        if not 1 <= self.confirm_first_offset <= self.confirm_last_offset:
            raise ValueError("confirmation window must satisfy 1 <= first <= last")
        if not 0 < self.min_stop_atr <= self.max_stop_atr:
            raise ValueError("stop clamp must satisfy 0 < min <= max")
        if self.cooldown_bars < 0 or self.warmup_sessions < 0 or self.min_session_bars < 0:
            raise ValueError("bar and session counts must be non-negative")


FROZEN_SETTINGS = M1Settings()


# --------------------------------------------------------------------- data types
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

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "start": self.start.isoformat(), "open": self.open, "high": self.high,
            "low": self.low, "close": self.close,
        }

    @classmethod
    def from_dict(cls, data: typing.Mapping[str, typing.Any]) -> "CandleView":
        return cls(
            start=dt.datetime.fromisoformat(data["start"]), open=float(data["open"]),
            high=float(data["high"]), low=float(data["low"]), close=float(data["close"]),
        )


def view_of(candle: typing.Any) -> CandleView:
    return CandleView(
        start=candle.start, open=float(candle.open), high=float(candle.high),
        low=float(candle.low), close=float(candle.close),
    )


@dataclasses.dataclass(frozen=True)
class M1Setup:
    """An armed setup: everything needed to confirm, cancel or expire it later."""

    setup_id: str
    direction: str
    candle: CandleView
    ema20: float
    atr: float
    session_bar: int

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "setup_id": self.setup_id, "direction": self.direction,
            "candle": self.candle.as_dict(), "ema20": self.ema20, "atr": self.atr,
            "session_bar": self.session_bar,
        }

    @classmethod
    def from_dict(cls, data: typing.Mapping[str, typing.Any]) -> "M1Setup":
        return cls(
            setup_id=str(data["setup_id"]), direction=str(data["direction"]),
            candle=CandleView.from_dict(data["candle"]), ema20=float(data["ema20"]),
            atr=float(data["atr"]), session_bar=int(data["session_bar"]),
        )


@dataclasses.dataclass(frozen=True)
class M1Signal:
    """A confirmed M1-CONF signal."""

    signal_id: str
    direction: str
    setup: M1Setup
    confirmation: CandleView
    atr: float  # Wilder ATR at the confirmation candle
    entry_reference: float  # confirmation close, the reference for the stop clamp
    raw_stop: float
    stop_level: float  # after the 1-4 ATR clamp
    signal_time: dt.datetime

    @property
    def sign(self) -> int:
        return 1 if self.direction == BULLISH else -1

    @property
    def option_type(self) -> str:
        return "CE" if self.direction == BULLISH else "PE"

    @property
    def stop_distance_atr(self) -> float:
        return abs(self.entry_reference - self.stop_level) / self.atr

    def evidence(self) -> tuple[str, ...]:
        s, c = self.setup.candle, self.confirmation
        bull = self.direction == BULLISH
        level = s.high if bull else s.low
        side = "above setup high" if bull else "below setup low"
        stretch = (self.setup.ema20 - s.close) if bull else (s.close - self.setup.ema20)
        return (
            f"setup candle {s.start:%H:%M}: close {s.close:.1f}, EMA20 {self.setup.ema20:.1f} "
            f"({stretch / self.setup.atr:.2f} ATR stretch), range {s.range:.1f} "
            f"({s.range / self.setup.atr:.2f} ATR), session bar {self.setup.session_bar}",
            f"confirmation candle {c.start:%H:%M}: two consecutive closes {side} {level:.1f} "
            f"(close {c.close:.1f})",
            f"stop {self.stop_level:.1f} (raw {self.raw_stop:.1f}, "
            f"{self.stop_distance_atr:.2f} ATR from {self.entry_reference:.1f}, ATR {self.atr:.2f})",
        )


@dataclasses.dataclass(frozen=True)
class M1Event:
    """One lifecycle transition produced by a candle."""

    kind: str  # ARMED, CANCELLED, EXPIRED or CONFIRMED
    setup: M1Setup
    candle_start: dt.datetime
    reason: str
    signal: M1Signal | None = None


@dataclasses.dataclass(frozen=True)
class M1State:
    """Everything the engine needs to continue after a restart (JSON-serialisable)."""

    armed: typing.Mapping[str, M1Setup] = dataclasses.field(default_factory=dict)
    last_signal_start: typing.Mapping[str, dt.datetime] = dataclasses.field(default_factory=dict)
    last_evaluated: dt.datetime | None = None

    def with_alert(self, direction: str, confirmation_start: dt.datetime) -> "M1State":
        """Start the `direction` cooldown at an ALERTED signal's confirmation candle (P3)."""
        if direction not in DIRECTIONS:
            raise ValueError(f"unknown direction {direction!r}")
        current = self.last_signal_start.get(direction)
        if current is not None and current >= confirmation_start:
            return self
        cooldowns = dict(self.last_signal_start)
        cooldowns[direction] = confirmation_start
        return dataclasses.replace(self, last_signal_start=cooldowns)

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "armed": {d: s.as_dict() for d, s in self.armed.items()},
            "last_signal_start": {d: t.isoformat() for d, t in self.last_signal_start.items()},
            "last_evaluated": self.last_evaluated.isoformat() if self.last_evaluated else None,
        }

    @classmethod
    def from_dict(cls, data: typing.Mapping[str, typing.Any]) -> "M1State":
        last = data.get("last_evaluated")
        return cls(
            armed={d: M1Setup.from_dict(s) for d, s in (data.get("armed") or {}).items()},
            last_signal_start={
                d: dt.datetime.fromisoformat(t)
                for d, t in (data.get("last_signal_start") or {}).items()
            },
            last_evaluated=dt.datetime.fromisoformat(last) if last else None,
        )


# --------------------------------------------------------------------- indicators
def ema_series(closes: typing.Sequence[float], period: int = 20) -> list[float]:
    """EMA seeded with the first close, alpha = 2 / (period + 1), never reset."""
    alpha = 2.0 / (period + 1)
    out: list[float] = []
    ema = 0.0
    for index, close in enumerate(closes):
        close = float(close)
        ema = close if index == 0 else ema + alpha * (close - ema)
        out.append(ema)
    return out


def wilder_atr(candles: typing.Sequence[typing.Any], period: int = 14) -> list[float]:
    """Wilder ATR at every candle; the first candle seeds with its own range."""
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


# --------------------------------------------------------------------- rules
def is_setup_bar(
    candle: typing.Any,
    ema20: float,
    atr: float,
    session_bar: int,
    direction: str,
    settings: M1Settings = FROZEN_SETTINGS,
) -> bool:
    """Setup conditions R1-R5 for one candle (the first-of-run check is separate)."""
    if atr is None or atr <= 0:
        return False
    o, h, l, c = float(candle.open), float(candle.high), float(candle.low), float(candle.close)
    rng = h - l
    if rng <= 0:
        return False
    if session_bar < settings.min_session_bars:
        return False
    if rng < settings.min_range_atr * atr:
        return False
    if direction == BULLISH:
        stretch = (ema20 - c) / atr
        wick = (min(o, c) - l) / rng
        far_from_close_side = (h - c) / rng
    else:
        stretch = (c - ema20) / atr
        wick = (h - max(o, c)) / rng
        far_from_close_side = (c - l) / rng
    return (
        stretch >= settings.min_stretch_atr
        and wick >= settings.min_wick_fraction
        and far_from_close_side <= settings.close_zone_fraction
    )


def raw_stop(
    direction: str, highs: typing.Sequence[float], lows: typing.Sequence[float],
    atr: float, settings: M1Settings = FROZEN_SETTINGS,
) -> float:
    """Extreme of the setup..confirmation candles plus a 0.25 ATR buffer."""
    buffer = settings.stop_buffer_atr * atr
    if direction == BULLISH:
        return min(float(x) for x in lows) - buffer
    return max(float(x) for x in highs) + buffer


def clamp_stop(
    entry: float, stop: float, atr: float, direction: str,
    settings: M1Settings = FROZEN_SETTINGS,
) -> float:
    """Clamp the stop distance from `entry` into [min_stop_atr, max_stop_atr] x ATR.

    M1-CONF rule (D8): a stop beyond 4 ATR is pulled in to 4 ATR, never skipped.
    A stop on the wrong side of the entry has distance 0 and is widened to 1 ATR.
    """
    if atr is None or atr <= 0:
        raise ValueError("ATR must be positive to clamp a stop")
    sign = 1.0 if direction == BULLISH else -1.0
    distance = sign * (entry - stop)
    low, high = settings.min_stop_atr * atr, settings.max_stop_atr * atr
    if distance < low:
        return entry - sign * low
    if distance > high:
        return entry - sign * high
    return stop


# --------------------------------------------------------------------- engine
def _minutes_of(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _setup_id(direction: str, start: dt.datetime) -> str:
    return f"M1-{start:%Y%m%d-%H%M}-{'UP' if direction == BULLISH else 'DN'}"


class _Series:
    """Indicators and session bookkeeping for one candle series (computed once)."""

    def __init__(self, candles: typing.Sequence[typing.Any], settings: M1Settings):
        self.candles = candles
        self.starts = [c.start for c in candles]
        self.ema = ema_series([c.close for c in candles], settings.ema_period)
        self.atr = wilder_atr(candles, settings.atr_period)
        open_minutes = _minutes_of(settings.session_open)
        self.session_bar: list[int] = []
        self.prior_sessions: list[int] = []
        sessions_seen = 0
        current_date: dt.date | None = None
        count = 0
        for candle in candles:
            day = candle.start.date()
            if day != current_date:
                if current_date is not None:
                    sessions_seen += 1
                current_date = day
                count = 0
            minutes = candle.start.hour * 60 + candle.start.minute
            self.session_bar.append(count)  # completed regular-session candles before this one
            if minutes >= open_minutes:
                count += 1
            self.prior_sessions.append(sessions_seen)

    def bars_after(self, start: dt.datetime, index: int) -> int:
        """Number of candles in (start, starts[index]]: offset of `index` from `start`."""
        return index - bisect.bisect_right(self.starts, start) + 1


class M1Engine:
    """Deterministic M1-CONF state machine.

    `advance(candles, state)` evaluates every completed candle after
    `state.last_evaluated`, in order, and returns the events plus the new state.
    Replay and live use this same call, so their results can only differ if their
    candle inputs differ. The caller decides what to do with events whose candle is
    older than the newest one (catch-up after a restart).

    With `stop_after_signal=True` it returns right after the candle that produced a
    confirmation, so the caller can decide the alert (and apply `with_alert`) before
    any later candle is evaluated against the cooldown.
    """

    def __init__(self, settings: M1Settings = FROZEN_SETTINGS):
        settings.validate()
        self.settings = settings

    def advance(
        self, candles: typing.Sequence[typing.Any], state: M1State | None = None,
        stop_after_signal: bool = False,
    ) -> tuple[list[M1Event], M1State]:
        state = state or M1State()
        completed = [c for c in candles if getattr(c, "complete", True)]
        if not completed:
            return [], state
        series = _Series(completed, self.settings)
        first = 0
        if state.last_evaluated is not None:
            first = bisect.bisect_right(series.starts, state.last_evaluated)
        armed = dict(state.armed)
        last_signal = dict(state.last_signal_start)
        events: list[M1Event] = []
        last = state.last_evaluated
        for index in range(first, len(completed)):
            produced: list[M1Event] = []
            for direction in DIRECTIONS:
                produced.extend(self._step(series, index, direction, armed, last_signal))
            events.extend(produced)
            last = completed[index].start
            if stop_after_signal and any(e.kind == CONFIRMED for e in produced):
                break
        return events, M1State(armed=armed, last_signal_start=last_signal, last_evaluated=last)

    # ----------------------------------------------------------------- internals
    def _step(self, series, index, direction, armed, last_signal) -> list[M1Event]:
        out: list[M1Event] = []
        candle = series.candles[index]
        setup = armed.get(direction)
        if setup is not None:
            event = self._resolve(series, index, setup, last_signal)
            if event is not None:
                out.append(event)
                del armed[direction]
        if direction not in armed and self._is_new_setup(series, index, direction):
            new = M1Setup(
                setup_id=_setup_id(direction, candle.start),
                direction=direction,
                candle=view_of(candle),
                ema20=series.ema[index],
                atr=series.atr[index],
                session_bar=series.session_bar[index],
            )
            armed[direction] = new
            out.append(M1Event(ARMED, new, candle.start, "setup conditions met"))
        return out

    def _is_new_setup(self, series, index, direction) -> bool:
        s = self.settings
        if series.prior_sessions[index] < s.warmup_sessions:
            return False
        if not self._raw_setup(series, index, direction):
            return False
        if index > 0 and self._raw_setup(series, index - 1, direction):
            return False  # not the first bar of a setup run (previous bar only, D4)
        return True

    def _raw_setup(self, series, index, direction) -> bool:
        candle = series.candles[index]
        minutes = candle.start.hour * 60 + candle.start.minute
        if minutes < _minutes_of(self.settings.session_open):
            return False
        return is_setup_bar(
            candle, series.ema[index], series.atr[index], series.session_bar[index],
            direction, self.settings,
        )

    def _resolve(self, series, index, setup, last_signal) -> M1Event | None:
        s = self.settings
        candle = series.candles[index]
        bull = setup.direction == BULLISH
        if candle.start.date() != setup.candle.start.date():
            return M1Event(EXPIRED, setup, candle.start, "session ended before confirmation")
        offset = series.bars_after(setup.candle.start, index)
        if offset < 1:
            return None
        close = float(candle.close)
        if (bull and close < setup.candle.low) or (not bull and close > setup.candle.high):
            level = setup.candle.low if bull else setup.candle.high
            return M1Event(
                CANCELLED, setup, candle.start,
                f"close {close:.2f} {'below setup low' if bull else 'above setup high'} "
                f"{level:.2f} at setup+{offset}",
            )
        if s.confirm_first_offset <= offset <= s.confirm_last_offset and index > 0:
            prev_close = float(series.candles[index - 1].close)
            if bull:
                confirmed = close > setup.candle.high and prev_close > setup.candle.high
            else:
                confirmed = close < setup.candle.low and prev_close < setup.candle.low
            if confirmed:
                previous = last_signal.get(setup.direction)
                if previous is not None and series.bars_after(previous, index) <= s.cooldown_bars:
                    return M1Event(
                        CANCELLED, setup, candle.start,
                        f"{COOLDOWN_BLOCKED}: confirmation at setup+{offset} is "
                        f"{series.bars_after(previous, index)} bar(s) after the "
                        f"{previous:%H:%M} alerted {setup.direction.lower()} signal "
                        f"(cooldown {s.cooldown_bars})",
                    )
                signal = self._signal(series, index, setup)
                return M1Event(
                    CONFIRMED, setup, candle.start,
                    f"two closes {'above setup high' if bull else 'below setup low'} "
                    f"at setup+{offset}", signal,
                )
        if offset >= s.confirm_last_offset:
            return M1Event(
                EXPIRED, setup, candle.start,
                f"no confirmation by setup+{s.confirm_last_offset}",
            )
        return None

    def _signal(self, series, index, setup) -> M1Signal:
        lo = bisect.bisect_left(series.starts, setup.candle.start)
        window = series.candles[lo: index + 1]
        highs = [setup.candle.high] + [float(c.high) for c in window]
        lows = [setup.candle.low] + [float(c.low) for c in window]
        atr = series.atr[index]
        candle = series.candles[index]
        entry = float(candle.close)
        raw = raw_stop(setup.direction, highs, lows, atr, self.settings)
        return M1Signal(
            signal_id=setup.setup_id,
            direction=setup.direction,
            setup=setup,
            confirmation=view_of(candle),
            atr=atr,
            entry_reference=entry,
            raw_stop=raw,
            stop_level=clamp_stop(entry, raw, atr, setup.direction, self.settings),
            signal_time=candle.start + MINUTE,
        )


def detect_events(
    candles: typing.Sequence[typing.Any],
    settings: M1Settings = FROZEN_SETTINGS,
    alerted: typing.Callable[[M1Signal], bool] = lambda signal: True,
) -> list[M1Event]:
    """Every lifecycle event in a series, from an empty state (replay and tests).

    `alerted(signal)` stands in for contract validation, risk and alerting: the
    cooldown starts only for signals it accepts. The strategy-only default treats
    every confirmation as alerted.
    """
    engine = M1Engine(settings)
    completed = [c for c in candles if getattr(c, "complete", True)]
    events: list[M1Event] = []
    state = M1State()
    while True:
        produced, state = engine.advance(completed, state, stop_after_signal=True)
        events.extend(produced)
        for event in produced:
            if event.signal is not None and alerted(event.signal):
                state = state.with_alert(event.setup.direction, event.candle_start)
        if not completed or state.last_evaluated is None or state.last_evaluated >= completed[-1].start:
            return events


def detect_signals(
    candles: typing.Sequence[typing.Any],
    settings: M1Settings = FROZEN_SETTINGS,
    alerted: typing.Callable[[M1Signal], bool] = lambda signal: True,
) -> list[M1Signal]:
    return [e.signal for e in detect_events(candles, settings, alerted) if e.signal is not None]
