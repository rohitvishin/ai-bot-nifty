"""M1-CONF replay regression on REAL Upstox candles (2026-12-18..2026-12-29, 7 sessions).

These numbers pin THIS implementation's behaviour so later changes cannot drift silently.
They are NOT the historical M1-CONF research results: the frozen research source was not
available and nothing here claims to reproduce it. Underlying-point simulation only; option
premium history does not exist for historical candles."""
from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from scripts import m1_replay
from strategy.m1_conf import ARMED, CANCELLED, CONFIRMED, EXPIRED

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "nifty_1m_2026-12-18_2026-12-29.json"
WARMUP = ["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]
# (signal time, direction, setup start, stop, exit reason, net points). The same two signals
# appear on 2026-12-29 in a 39-session replay (2026-11-03..2026-12-29): with >= 5 sessions of
# warm-up the EMA/ATR initialisation no longer changes any event (checked for all 33 days).
EXPECTED = [
    ("2026-12-29 11:28", "BULLISH", "11:25", 25275.14, "STOP", -14.8),
    ("2026-12-29 13:07", "BULLISH", "13:04", 25170.43, "TARGET", 45.5),
]


@pytest.fixture(scope="module")
def result():
    return m1_replay.run(FIXTURE, None, None, check_live=True)   # raises if live-style != batch


def test_first_five_sessions_are_warm_up_only(result):
    _, sessions, warm, events, _, _ = result
    assert len(sessions) == 7 and [d.isoformat() for d in warm] == WARMUP
    assert not any(e.candle_start.date().isoformat() in WARMUP for e in events)


def test_signals_and_simulated_trades_are_pinned(result):
    trades = result[4]
    got = [(f"{t.signal.signal_time:%Y-%m-%d %H:%M}", t.signal.direction,
            f"{t.signal.setup.candle.start:%H:%M}", round(t.signal.stop_level, 2),
            t.exit_reason, round(t.net_points, 1)) for t in trades]
    assert got == EXPECTED


def test_every_armed_setup_ends_exactly_once(result):
    events, summary = result[3], result[5]
    armed = [e.setup.setup_id for e in events if e.kind == ARMED]
    resolved = [e.setup.setup_id for e in events if e.kind in (CANCELLED, EXPIRED, CONFIRMED)]
    assert sorted(armed) == sorted(resolved) and len(set(armed)) == len(armed)
    assert summary["setups_armed"] == summary["cancelled"] + summary["expired"] + summary["confirmed"]


def test_signal_rules_hold_on_real_data(result):
    candles, events = result[0], result[3]
    index = {c.start: i for i, c in enumerate(candles)}
    for e in events:
        if e.kind != CONFIRMED:
            continue
        s = e.signal
        offset = index[s.confirmation.start] - index[s.setup.candle.start]
        assert 2 <= offset <= 5
        assert 1.0 - 1e-9 <= s.stop_distance_atr <= 4.0 + 1e-9
        assert s.signal_time == s.confirmation.start + dt.timedelta(minutes=1)
        assert s.confirmation.start.date() == s.setup.candle.start.date()
