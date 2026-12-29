"""Helpers for M1-CONF integration tests: signal objects and live-loop injection."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from data.candle_builder import Candle
from strategy.m1_conf import (
    ARMED,
    BULLISH,
    CONFIRMED,
    MINUTE,
    CandleView,
    M1Event,
    M1Setup,
    M1Signal,
)

ZONE = ZoneInfo("Asia/Kolkata")
KEY = "NSE_INDEX|Nifty 50"


def candle(start: dt.datetime, o: float, h: float, l: float, c: float, complete: bool = True) -> Candle:
    return Candle(KEY, "1m", start, o, h, l, c, None, complete, 1, 1)


def fake_m1_signal(
    signal_time: dt.datetime, direction: str = BULLISH, stop_level: float = 25000.0,
    close: float = 25050.0, atr: float = 10.0, signal_id: str | None = None,
) -> M1Signal:
    """A confirmed signal: setup at s, confirmation at s+2, signal at the close of s+2."""
    confirm_start = (signal_time - MINUTE).replace(second=0, microsecond=0)
    setup_start = confirm_start - 2 * MINUTE
    up = direction == BULLISH
    setup = CandleView(setup_start, close - 20, close - 15, close - 30, close - 17) if up \
        else CandleView(setup_start, close + 20, close + 30, close + 15, close + 17)
    confirmation = CandleView(confirm_start, close - 4, close + 1, close - 6, close) if up \
        else CandleView(confirm_start, close + 4, close + 6, close - 1, close)
    sid = signal_id or f"M1-{setup_start:%Y%m%d-%H%M}-{'UP' if up else 'DN'}"
    m1_setup = M1Setup(sid, direction, setup, close + 40 if up else close - 40, atr, 30)
    return M1Signal(
        signal_id=sid, direction=direction, setup=m1_setup, confirmation=confirmation, atr=atr,
        entry_reference=close, raw_stop=stop_level, stop_level=stop_level, signal_time=signal_time,
    )


def events_for(signal: M1Signal) -> list[M1Event]:
    return [
        M1Event(ARMED, signal.setup, signal.setup.candle.start, "setup conditions met"),
        M1Event(CONFIRMED, signal.setup, signal.confirmation.start, "two closes (test)", signal),
    ]


def inject(monkeypatch, app_main, schedule):
    """Replace M1Runner.poll: on poll number n (1-based) return schedule[n], after
    persisting its ARMED and CONFIRMED events exactly as the real runner does."""
    polls = {"n": 0}
    seen_holds: list[bool] = []

    def poll(self, live, now, hold=False):
        polls["n"] += 1
        seen_holds.append(hold)
        signals = schedule.get(polls["n"], []) if isinstance(schedule, dict) else (
            schedule if polls["n"] == 1 else [])
        for signal in signals:
            self.store.apply_m1_events(events_for(signal), signal.confirmation.start, now)
        return list(signals)

    monkeypatch.setattr(app_main.M1Runner, "poll", poll)
    return seen_holds
