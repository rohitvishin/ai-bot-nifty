"""Multi-timeframe (5m and 15m) context and its alignment with a setup.

Each timeframe is evaluated from a merged series: seeded historical candles
plus live candles (live wins when both exist for the same start). A timeframe
is READY only with enough candles for EMA50 and a fresh newest candle;
otherwise its trend is INSUFFICIENT_DATA. It is never silently treated as
neutral.

Trend (per timeframe) is a vote of three views of the same series:
- EMA: +1 when EMA20 > EMA50 and the close is above EMA50 (-1 mirrored).
- Structure: +1 when the last two swing highs and lows are both rising (-1 both falling).
- Momentum: +1 when RSI >= 55 (-1 when RSI <= 45).
A total of +2 or more is BULLISH, -2 or less BEARISH, anything else NEUTRAL.

Alignment of a CE (or PE) with the two timeframes:
- STRONG: 5m and 15m both agree.
- PARTIAL: one agrees and neither opposes, or the 5m opposes while the 15m agrees
  (a pullback inside the larger trend).
- NEUTRAL: both neutral.
- COUNTER_REGIME: the 15m opposes, or the 5m opposes without the 15m agreeing.
- INSUFFICIENT_DATA: a timeframe is not ready.

A counter-regime setup is explicitly a REVERSAL. Reversal is allowed for the
failed-breakout/rejection setup type; a counter-regime breakout continuation
is blocked unless `mtf_allow_counter_continuation` is enabled.
"""
from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass

from features.technical import ema, rsi
from intelligence.market_structure import fractal_swings
from intelligence.strategy_settings import StrategySettings

TREND_BULLISH = "BULLISH"
TREND_BEARISH = "BEARISH"
TREND_NEUTRAL = "NEUTRAL"
TREND_INSUFFICIENT = "INSUFFICIENT_DATA"

ALIGN_STRONG = "STRONG"
ALIGN_PARTIAL = "PARTIAL"
ALIGN_NEUTRAL = "NEUTRAL"
ALIGN_COUNTER = "COUNTER_REGIME"
ALIGN_INSUFFICIENT = "INSUFFICIENT_DATA"

CLASS_CONTINUATION = "CONTINUATION"
CLASS_REVERSAL = "REVERSAL"
CLASS_NEUTRAL = "NEUTRAL_CONTEXT"
CLASS_UNCLASSIFIED = "UNCLASSIFIED"

SETUP_FAILED_BREAKOUT = "FAILED_BREAKOUT_REJECTION"


@dataclass(frozen=True)
class TimeframeContext:
    timeframe: str
    ready: bool
    trend: str
    reason: str
    candles: int = 0
    ema20: float | None = None
    ema50: float | None = None
    rsi: float | None = None
    last_close: float | None = None
    structure_vote: int = 0
    ema_vote: int = 0
    momentum_vote: int = 0


@dataclass(frozen=True)
class MtfAssessment:
    alignment: str
    setup_class: str
    permitted: bool
    reason: str
    tf5: TimeframeContext
    tf15: TimeframeContext


def merge_series(
    seed: typing.Sequence[typing.Any], live: typing.Sequence[typing.Any]
) -> list[typing.Any]:
    """Seed plus live candles, one per start time (live wins), oldest first."""
    by_start = {c.start: c for c in seed}
    by_start.update({c.start: c for c in live})
    return [by_start[start] for start in sorted(by_start)]


def _lag_minutes(
    last_start: dt.datetime, interval: int, now: dt.datetime, session_open: str
) -> float:
    """Session minutes since the newest candle closed (overnight not counted)."""
    last_end = last_start + dt.timedelta(minutes=interval)
    if last_end.date() == now.date():
        return (now - last_end).total_seconds() / 60.0
    hour, minute = (int(x) for x in session_open.split(":"))
    opened = dt.datetime.combine(now.date(), dt.time(hour, minute), tzinfo=now.tzinfo)
    return max(0.0, (now - opened).total_seconds() / 60.0)


def evaluate_timeframe(
    timeframe: str,
    candles: typing.Sequence[typing.Any],
    interval_minutes: int,
    now: dt.datetime,
    settings: StrategySettings,
    session_open: str = "09:15",
) -> TimeframeContext:
    if len(candles) < settings.mtf_min_candles:
        return TimeframeContext(
            timeframe, False, TREND_INSUFFICIENT,
            f"{len(candles)} candles, need {settings.mtf_min_candles}",
            candles=len(candles),
        )
    lag = _lag_minutes(candles[-1].start, interval_minutes, now, session_open)
    if lag > settings.mtf_max_age_candles * interval_minutes:
        return TimeframeContext(
            timeframe, False, TREND_INSUFFICIENT,
            f"newest {timeframe} candle is {lag:.0f} session minutes old",
            candles=len(candles),
        )
    closes = [float(c.close) for c in candles]
    e20, e50, r = ema(closes, 20), ema(closes, 50), rsi(closes)
    if not (e20.available and e50.available and r.available):
        return TimeframeContext(
            timeframe, False, TREND_INSUFFICIENT, "indicator warm-up unmet",
            candles=len(candles),
        )
    close = closes[-1]
    ema_vote = 0
    if e20.value > e50.value and close > e50.value:
        ema_vote = 1
    elif e20.value < e50.value and close < e50.value:
        ema_vote = -1
    highs, lows = fractal_swings(candles[-120:], 2)
    structure_vote = 0
    if len(highs) >= 2 and len(lows) >= 2:
        rising = highs[-1][0] > highs[-2][0] and lows[-1][0] > lows[-2][0]
        falling = highs[-1][0] < highs[-2][0] and lows[-1][0] < lows[-2][0]
        structure_vote = 1 if rising else (-1 if falling else 0)
    momentum_vote = 1 if r.value >= 55.0 else (-1 if r.value <= 45.0 else 0)
    total = ema_vote + structure_vote + momentum_vote
    trend = TREND_BULLISH if total >= 2 else (TREND_BEARISH if total <= -2 else TREND_NEUTRAL)
    return TimeframeContext(
        timeframe, True, trend,
        f"votes ema {ema_vote:+d}, structure {structure_vote:+d}, "
        f"momentum {momentum_vote:+d} -> {trend}",
        candles=len(candles), ema20=e20.value, ema50=e50.value, rsi=r.value,
        last_close=close, structure_vote=structure_vote, ema_vote=ema_vote,
        momentum_vote=momentum_vote,
    )


def assess_alignment(
    direction: str,
    tf5: TimeframeContext,
    tf15: TimeframeContext,
    setup_type: str | None,
    settings: StrategySettings,
) -> MtfAssessment:
    """Policy for how a CE/PE setup relates to the 5m and 15m trend."""
    if direction not in ("CE", "PE"):
        raise ValueError("direction must be 'CE' or 'PE'")
    if not (tf5.ready and tf15.ready):
        missing = [t.timeframe for t in (tf5, tf15) if not t.ready]
        return MtfAssessment(
            ALIGN_INSUFFICIENT, CLASS_UNCLASSIFIED, False,
            f"higher timeframe not ready: {', '.join(missing)} "
            f"({tf5.reason if not tf5.ready else tf15.reason})",
            tf5, tf15,
        )
    want = TREND_BULLISH if direction == "CE" else TREND_BEARISH
    against = TREND_BEARISH if direction == "CE" else TREND_BULLISH
    agree5, agree15 = tf5.trend == want, tf15.trend == want
    oppose5, oppose15 = tf5.trend == against, tf15.trend == against
    if agree5 and agree15:
        alignment = ALIGN_STRONG
    elif oppose15 or (oppose5 and not agree15):
        alignment = ALIGN_COUNTER
    elif agree5 or agree15:
        alignment = ALIGN_PARTIAL
    else:
        alignment = ALIGN_NEUTRAL
    summary = f"5m {tf5.trend}, 15m {tf15.trend}"
    if alignment in (ALIGN_STRONG, ALIGN_PARTIAL):
        return MtfAssessment(alignment, CLASS_CONTINUATION, True, summary, tf5, tf15)
    if alignment == ALIGN_NEUTRAL:
        return MtfAssessment(alignment, CLASS_NEUTRAL, True, summary, tf5, tf15)
    if setup_type == SETUP_FAILED_BREAKOUT or settings.mtf_allow_counter_continuation:
        return MtfAssessment(
            alignment, CLASS_REVERSAL, True,
            f"{summary}; counter-regime accepted as a reversal setup", tf5, tf15,
        )
    return MtfAssessment(
        alignment, CLASS_REVERSAL, False,
        f"{summary}; counter-regime breakout continuation is not allowed", tf5, tf15,
    )


class HigherTimeframeSeeds:
    """Holds seeded 5m/15m history; live candles are merged at evaluation time."""

    def __init__(self) -> None:
        self._seed: dict[str, list[typing.Any]] = {"5m": [], "15m": []}
        self.status: dict[str, str] = {"5m": "not seeded", "15m": "not seeded"}
        self.session_closes: dict[dt.date, float] = {}

    def seed(
        self,
        timeframe: str,
        candles: typing.Sequence[typing.Any],
        detail: str,
        session_closes: typing.Mapping[dt.date, float] | None = None,
    ) -> None:
        self._seed[timeframe] = list(candles)
        self.status[timeframe] = detail
        if session_closes:
            self.session_closes.update(session_closes)

    def merged(self, timeframe: str, live: typing.Sequence[typing.Any]) -> list[typing.Any]:
        return merge_series(self._seed.get(timeframe, ()), live)
