"""Log-only shadow labels for VX CONTINUE signals.

Pure functions, no I/O. The labels record three research hypotheses next to every
detected VX CONTINUE setup so they can be evaluated against real outcomes later.
They NEVER feed a decision, a risk gate, a disposition or an alert text.

Definitions are copied from the loss-reduction research (analysis.py):
  A  ema50_conflict      d * (R.close - EMA50) / ATR <= 0, EMA50 = EMA of 1m closes
                         (alpha 2/51, seeded with the first close of the series).
  E  farside_weak_bull   bullish only: (R.low - X.midpoint) / ATR < 0.3
                         (the raw value is stored for both directions).
  G  expiry_day          trading date equals the active option expiry.
                         `expiry_day_inferred` is the research inference (Tuesday)
                         kept next to it for cross-checking.
R is the confirmation candle, X the expansion candle, d is +1 bullish, -1 bearish.
"""
from __future__ import annotations
import datetime as dt
import math
import typing

LABEL_VERSION = "vx-shadow-1"
EMA_PERIOD = 50
EMA_MIN_CANDLES = EMA_PERIOD  # below this no EMA50 value is stored
EMA_CONVERGED_CANDLES = 3 * EMA_PERIOD  # below this the seed still influences the value
FARSIDE_WEAK_ATR = 0.3
CONTINUE = "CONTINUE"
BULLISH = "BULLISH"


def ema(closes: typing.Sequence[float], period: int = EMA_PERIOD) -> float:
    alpha = 2.0 / (period + 1)
    value = float(closes[0])
    for close in closes[1:]:
        value = alpha * float(close) + (1.0 - alpha) * value
    return value


def compute_shadow_labels(
    candles: typing.Sequence[typing.Any],
    vx_signal: typing.Any,
    expiry_date: dt.date | None,
) -> dict[str, typing.Any] | None:
    """Return the label row for a CONTINUE signal, or None for any other module.

    `candles` is the completed 1m series the engine evaluated (newest last, the
    confirmation candle R at the end). Unavailable values are None, never guessed.
    """
    if vx_signal.module != CONTINUE:
        return None
    atr = float(vx_signal.atr)
    direction = 1 if vx_signal.direction == BULLISH else -1
    x, r = vx_signal.expansion, vx_signal.confirmation
    notes: list[str] = []

    gap = conflict = None
    used = 0
    end = None  # the series may extend past R; locate R by start time
    for index in range(len(candles) - 1, -1, -1):
        if candles[index].start == r.start:
            end = index + 1
            break
    if end is None:
        notes.append("CONFIRMATION_CANDLE_NOT_IN_SERIES")
    else:
        used = end
        if used < EMA_MIN_CANDLES:
            notes.append("INSUFFICIENT_HISTORY")
        elif atr <= 0:
            notes.append("BAD_ATR")
        else:
            e50 = ema([float(c.close) for c in candles[:end]])
            gap = direction * (float(r.close) - e50) / atr
            conflict = int(gap <= 0.0)
            if used < EMA_CONVERGED_CANDLES:
                notes.append("EMA50_NOT_CONVERGED")

    farside = farside_weak = None
    if atr > 0:
        mid = (float(x.high) + float(x.low)) / 2.0
        farside = ((float(r.low) - mid) if direction == 1 else (mid - float(r.high))) / atr
        if direction == 1:
            farside_weak = int(farside < FARSIDE_WEAK_ATR)

    trading_date = vx_signal.signal_time.date()
    expiry_day = None if expiry_date is None else int(trading_date == expiry_date)
    if expiry_date is None:
        notes.append("EXPIRY_UNKNOWN")
    inferred = int(trading_date.weekday() == 1)
    for value in (gap, farside):
        if value is not None and not math.isfinite(value):
            raise ValueError("non-finite shadow value")
    return {
        "vx_signal_id": vx_signal.signal_id,
        "label_version": LABEL_VERSION,
        "ema50_gap_atr": None if gap is None else round(gap, 4),
        "ema50_conflict": conflict,
        "farside_atr": None if farside is None else round(farside, 4),
        "farside_weak_bull": farside_weak,
        "expiry_day": expiry_day,
        "expiry_day_inferred": inferred,
        "history_len": used,
        "note": ",".join(notes) or None,
    }
