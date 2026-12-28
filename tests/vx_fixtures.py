"""Helpers for VX tests: candle series and VX signal objects built from explicit numbers."""
from __future__ import annotations
import datetime as dt
from zoneinfo import ZoneInfo
from data.candle_builder import Candle
from strategy.vx import CandleView, VXSignal

ZONE = ZoneInfo("Asia/Kolkata")
KEY = "NSE_INDEX|Nifty 50"


def candle(start: dt.datetime, o: float, h: float, l: float, c: float, complete: bool = True) -> Candle:
    return Candle(KEY, "1m", start, o, h, l, c, None, complete, 1, 1)


def session_start(day: dt.date = dt.date(2026, 12, 14), hh: int = 9, mm: int = 15) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=ZONE)


def flat_series(start: dt.datetime, count: int, base: float = 25000.0, rng: float = 4.0) -> list[Candle]:
    """`count` quiet candles: range `rng`, alternating tiny bodies, no trend."""
    out = []
    for i in range(count):
        t = start + dt.timedelta(minutes=i)
        drift = 0.5 if i % 2 == 0 else -0.5
        out.append(candle(t, base + drift, base + rng / 2, base - rng / 2, base - drift))
    return out


def fake_signal(
    signal_time: dt.datetime, module: str = "CONTINUE", direction: str = "BULLISH",
    stop_level: float = 25000.0, atr: float = 10.0, close: float = 25050.0,
    signal_id: str | None = None,
) -> VXSignal:
    r_start = signal_time - dt.timedelta(minutes=1)
    x_start = r_start - dt.timedelta(minutes=1)
    up = direction == "BULLISH"
    x = CandleView(x_start, close - 30, close - 5, close - 40, close - 6) if up else CandleView(x_start, close + 30, close + 40, close + 5, close + 6)
    r = CandleView(r_start, close - 6, close + 1, close - 8, close) if up else CandleView(r_start, close + 6, close + 8, close - 1, close)
    return VXSignal(
        signal_id=signal_id or f"VX-{x_start:%Y%m%d-%H%M}-{module}-{'UP' if up else 'DN'}",
        module=module, direction=direction, expansion_direction=direction,
        expansion=x, confirmation=r, atr=atr, stop_level=stop_level,
        mean_prior_range=8.0, signal_time=signal_time,
    )
