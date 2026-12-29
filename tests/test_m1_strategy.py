"""M1-CONF strategy rules: indicators, setup boundaries, confirmation window,
cancellation, expiry, stop clamp, cooldown, warm-up, mirror symmetry, restart."""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
import pathlib
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from strategy.m1_conf import (
    ARMED,
    BEARISH,
    BULLISH,
    CANCELLED,
    CONFIRMED,
    COOLDOWN_BLOCKED,
    DIRECTIONS,
    EXPIRED,
    FROZEN_SETTINGS,
    CandleView,
    M1Engine,
    M1Setup,
    M1State,
    clamp_stop,
    detect_events,
    detect_signals,
    ema_series,
    is_setup_bar,
    raw_stop,
    wilder_atr,
)

ZONE = ZoneInfo("Asia/Kolkata")
DAY = dt.date(2026, 12, 14)
MIRROR = 200.0  # bearish fixtures are 200 - price (exact for these values)


def bar(start, o, h, l, c, complete=True):
    return SimpleNamespace(start=start, open=o, high=h, low=l, close=c, complete=complete)


def at(index, day=DAY):
    """Start of the session's `index`-th one-minute candle (09:15 + index)."""
    return dt.datetime(day.year, day.month, day.day, 9, 15, tzinfo=ZONE) + dt.timedelta(minutes=index)


def warmup(sessions=5, day=DAY):
    """One flat candle on each of `sessions` earlier dates (satisfies the D9 warm-up)."""
    return [
        bar(dt.datetime.combine(day - dt.timedelta(days=d), dt.time(15, 29), ZONE),
            100.0, 100.5, 99.5, 100.0)
        for d in range(sessions, 0, -1)
    ]


def prefix(flat=30, sessions=5):
    """Warm-up, `flat` quiet candles, then four 2-point down candles (stretch builds)."""
    out = warmup(sessions) + [bar(at(i), 100.0, 100.5, 99.5, 100.0) for i in range(flat)]
    p = 100.0
    for i in range(flat, flat + 4):
        out.append(bar(at(i), p, p + 0.2, p - 2.2, p - 2.0))
        p -= 2.0
    return out


SETUP = (92.0, 92.2, 89.0, 91.8)  # range 3.2, wick 2.8 (0.875), (h-c)/r = 0.125


def with_setup(after=(), flat=30, sessions=5):
    """Prefix + bullish setup candle + `after` candles given as (o, h, l, c)."""
    out = prefix(flat, sessions)
    index = flat + 4
    out.append(bar(at(index), *SETUP))
    for k, ohlc in enumerate(after, start=1):
        out.append(bar(at(index + k), *ohlc))
    return out


INSIDE = (91.5, 92.0, 90.0, 91.0)  # closes between setup low 89 and high 92.2
ABOVE = (92.5, 93.5, 92.3, 93.0)   # closes above setup high 92.2
BELOW = (90.0, 90.2, 88.5, 88.8)   # closes below setup low 89


def mirror(candles):
    return [
        bar(c.start, MIRROR - c.open, MIRROR - c.low, MIRROR - c.high, MIRROR - c.close,
            getattr(c, "complete", True))
        for c in candles
    ]


def kinds(events):
    return [(e.kind, e.setup.direction, e.candle_start) for e in events]


# --------------------------------------------------------------------- indicators
def test_ema_seeds_with_first_close_and_uses_alpha_2_over_21():
    closes = [10.0, 21.0, 0.0]
    a = 2.0 / 21.0
    e1 = 10.0 + a * (21.0 - 10.0)
    assert ema_series(closes) == [10.0, e1, e1 + a * (0.0 - e1)]


def test_ema_and_atr_carry_across_sessions():
    day1 = [bar(dt.datetime(2026, 12, 11, 15, 29, tzinfo=ZONE), 100, 101, 99, 100)]
    day2 = [bar(at(0), 110, 111, 109, 110)]
    ema = ema_series([c.close for c in day1 + day2])
    atr = wilder_atr(day1 + day2)
    assert ema[1] == pytest.approx(100 + (2 / 21) * 10)  # not reset to 110
    assert atr[1] == pytest.approx((13 * 2 + 11) / 14)  # TR uses previous day's close


def test_engine_indicators_run_over_the_whole_series_not_per_session():
    candles = with_setup([])
    # Warm-up sessions at a higher level (101): a per-session EMA would differ.
    candles[:5] = [bar(c.start, 101.0, 101.5, 100.5, 101.0) for c in candles[:5]]
    setup = [e for e in detect_events(candles) if e.kind == ARMED][0].setup
    i = len(candles) - 1
    assert setup.ema20 == ema_series([c.close for c in candles])[i]
    assert setup.atr == wilder_atr(candles)[i]
    session_only = candles[5:]
    assert setup.ema20 != ema_series([c.close for c in session_only])[-1]


def test_wilder_atr_seed_and_recursion():
    candles = [bar(at(0), 10, 12, 9, 11), bar(at(1), 11, 11.5, 10.5, 11), bar(at(2), 11, 16, 11, 15)]
    assert wilder_atr(candles) == pytest.approx([3.0, (13 * 3 + 1) / 14, ((13 * 3 + 1) / 14 * 13 + 5) / 14])


# --------------------------------------------------------------- setup boundaries
# Bullish boundary candle (95, 100, 90, 96): range 10, lower wick exactly 5 (0.5),
# close exactly 4 below the high (top 40%), EMA 116 = close + 2 x ATR 10. Bearish
# fixtures are the 200-mirror of the same numbers, so every value is exact.
BULL_EMA, ATR = 116.0, 10.0


def bull_bar(o=95.0, h=100.0, l=90.0, c=96.0):
    return bar(at(30), o, h, l, c)


def bear_bar(o=95.0, h=100.0, l=90.0, c=96.0):
    return bar(at(30), MIRROR - o, MIRROR - l, MIRROR - h, MIRROR - c)


@pytest.mark.parametrize("direction,make,ema", [
    (BULLISH, bull_bar, BULL_EMA), (BEARISH, bear_bar, MIRROR - BULL_EMA)])
def test_setup_accepts_every_inclusive_boundary(direction, make, ema):
    assert is_setup_bar(make(), ema, ATR, 25, direction)


@pytest.mark.parametrize("direction", [BULLISH, BEARISH])
def test_wick_boundary(direction):
    make = bull_bar if direction == BULLISH else bear_bar
    ema = BULL_EMA if direction == BULLISH else MIRROR - BULL_EMA
    # open 95 -> wick 5.0 (0.5); open 94.5 -> wick 4.5 (0.45). Close 96 stays in zone.
    assert is_setup_bar(make(o=95.0), ema, ATR, 25, direction)
    assert not is_setup_bar(make(o=94.5), ema, ATR, 25, direction)


@pytest.mark.parametrize("direction", [BULLISH, BEARISH])
def test_close_zone_boundary(direction):
    make = bull_bar if direction == BULLISH else bear_bar
    bull = direction == BULLISH
    # open 96: close 96 is exactly 40% from the far end (accepted); close 95.5 is 45%.
    # The EMA is kept exactly 2 ATR from each close so only the close zone changes.
    assert is_setup_bar(make(o=96.0, c=96.0), 116.0 if bull else 84.0, ATR, 25, direction)
    assert not is_setup_bar(make(o=96.0, c=95.5), 115.5 if bull else 84.5, ATR, 25, direction)


@pytest.mark.parametrize("direction", [BULLISH, BEARISH])
def test_stretch_boundary(direction):
    make = bull_bar if direction == BULLISH else bear_bar
    exact = 116.0 if direction == BULLISH else 84.0
    short = 115.9 if direction == BULLISH else 84.1
    assert is_setup_bar(make(), exact, ATR, 25, direction)
    assert not is_setup_bar(make(), short, ATR, 25, direction)


@pytest.mark.parametrize("direction", [BULLISH, BEARISH])
def test_range_boundary(direction):
    make = bull_bar if direction == BULLISH else bear_bar
    # range 10: ATR 12.5 -> exactly 0.8 ATR (accepted); ATR 12.6 -> 0.794 (rejected).
    ema_for = lambda atr: (96.0 + 2 * atr) if direction == BULLISH else (104.0 - 2 * atr)
    assert is_setup_bar(make(), ema_for(12.5), 12.5, 25, direction)
    assert not is_setup_bar(make(), ema_for(12.6), 12.6, 25, direction)


@pytest.mark.parametrize("direction", [BULLISH, BEARISH])
def test_session_bar_boundary(direction):
    make = bull_bar if direction == BULLISH else bear_bar
    ema = 116.0 if direction == BULLISH else 84.0
    assert is_setup_bar(make(), ema, ATR, 25, direction)
    assert not is_setup_bar(make(), ema, ATR, 24, direction)


def test_setup_rejects_degenerate_inputs():
    assert not is_setup_bar(bull_bar(), 116.0, 0.0, 25, BULLISH)
    assert not is_setup_bar(bar(at(30), 90, 90, 90, 90), 116.0, ATR, 25, BULLISH)


def test_opposite_direction_rules_do_not_match_a_bullish_bar():
    assert not is_setup_bar(bull_bar(), 116.0, ATR, 25, BEARISH)


# --------------------------------------------------------------- stop and clamp
def test_raw_stop_formula():
    assert raw_stop(BULLISH, [10, 12], [8, 7], 4.0) == 7 - 1.0
    assert raw_stop(BEARISH, [10, 12], [8, 7], 4.0) == 12 + 1.0


@pytest.mark.parametrize("stop,expected", [
    (90.0, 90.0),    # exactly 1 ATR: unchanged
    (60.0, 60.0),    # exactly 4 ATR: unchanged
    (75.0, 75.0),    # inside the band
    (95.0, 90.0),    # 0.5 ATR: widened to 1 ATR
    (50.0, 60.0),    # 5 ATR: pulled in to 4 ATR (not skipped, D8)
    (105.0, 90.0),   # wrong side: widened to 1 ATR
])
def test_clamp_stop_bullish(stop, expected):
    assert clamp_stop(100.0, stop, 10.0, BULLISH) == expected


@pytest.mark.parametrize("stop,expected", [
    (110.0, 110.0), (140.0, 140.0), (125.0, 125.0), (105.0, 110.0), (150.0, 140.0), (95.0, 110.0),
])
def test_clamp_stop_bearish(stop, expected):
    assert clamp_stop(100.0, stop, 10.0, BEARISH) == expected


def test_clamp_stop_requires_positive_atr():
    with pytest.raises(ValueError):
        clamp_stop(100.0, 90.0, 0.0, BULLISH)


# --------------------------------------------------------------- engine lifecycle
SETUP_INDEX = 34


def test_bullish_setup_arms_and_confirms_at_setup_plus_2():
    candles = with_setup([ABOVE, ABOVE])
    events = detect_events(candles)
    assert kinds(events) == [
        (ARMED, BULLISH, at(SETUP_INDEX)), (CONFIRMED, BULLISH, at(SETUP_INDEX + 2))]
    signal = events[1].signal
    assert signal.signal_id == "M1-20261214-0949-UP"
    assert signal.signal_time == at(SETUP_INDEX + 2) + dt.timedelta(minutes=1)
    atr = wilder_atr(candles)[-1]
    assert signal.atr == atr
    assert signal.entry_reference == ABOVE[3]
    assert signal.raw_stop == pytest.approx(SETUP[2] - 0.25 * atr)  # min low is the setup low
    assert signal.stop_level == clamp_stop(ABOVE[3], signal.raw_stop, atr, BULLISH)
    assert 1.0 <= signal.stop_distance_atr <= 4.0
    assert signal.option_type == "CE" and len(signal.evidence()) == 3


def test_never_confirms_on_setup_plus_1():
    # s+1 closes above the high, but the previous close (the setup) does not.
    events = detect_events(with_setup([ABOVE, INSIDE, INSIDE, INSIDE, INSIDE]))
    assert [e.kind for e in events] == [ARMED, EXPIRED]


def test_confirms_on_setup_plus_5_inclusive():
    events = detect_events(with_setup([INSIDE, INSIDE, INSIDE, ABOVE, ABOVE]))
    assert kinds(events)[-1] == (CONFIRMED, BULLISH, at(SETUP_INDEX + 5))


@pytest.mark.parametrize("bearish", [False, True])
def test_valid_confirmation_on_setup_plus_5_is_accepted_before_expiry(bearish):
    """Setup+5 is both the last confirmation candle and the expiry candle: a valid
    confirmation there must win, and the setup must not also be marked EXPIRED."""
    candles = with_setup([INSIDE, INSIDE, INSIDE, ABOVE, ABOVE, INSIDE])
    if bearish:
        candles = mirror(candles)
    events = detect_events(candles)
    plus5 = at(SETUP_INDEX + 5)
    assert [(e.kind, e.candle_start) for e in events] == [
        (ARMED, at(SETUP_INDEX)), (CONFIRMED, plus5)]
    assert not any(e.kind == EXPIRED for e in events)
    assert events[-1].signal.confirmation.start == plus5


def test_same_candles_without_the_setup_plus_5_confirmation_expire_on_setup_plus_5():
    candles = with_setup([INSIDE, INSIDE, INSIDE, ABOVE, INSIDE])
    assert [(e.kind, e.candle_start) for e in detect_events(candles)] == [
        (ARMED, at(SETUP_INDEX)), (EXPIRED, at(SETUP_INDEX + 5))]


def test_expires_at_setup_plus_5_and_never_reactivates():
    events = detect_events(with_setup([INSIDE] * 5 + [ABOVE, ABOVE]))
    assert kinds(events) == [(ARMED, BULLISH, at(SETUP_INDEX)), (EXPIRED, BULLISH, at(SETUP_INDEX + 5))]
    assert "no confirmation by setup+5" in events[1].reason


def test_single_close_above_on_setup_plus_5_expires():
    events = detect_events(with_setup([INSIDE] * 4 + [ABOVE]))
    assert [e.kind for e in events] == [ARMED, EXPIRED]


def test_first_qualifying_confirmation_is_used():
    events = detect_events(with_setup([INSIDE, ABOVE, ABOVE, ABOVE, ABOVE]))
    confirmed = [e for e in events if e.kind == CONFIRMED]
    assert len(confirmed) == 1 and confirmed[0].candle_start == at(SETUP_INDEX + 3)


@pytest.mark.parametrize("offset", [1, 3, 5])
def test_cancellation_on_close_below_setup_low(offset):
    after = [INSIDE] * (offset - 1) + [BELOW] + [ABOVE, ABOVE]
    events = detect_events(with_setup(after))
    assert kinds(events)[:2] == [(ARMED, BULLISH, at(SETUP_INDEX)),
                                 (CANCELLED, BULLISH, at(SETUP_INDEX + offset))]
    assert not any(e.kind == CONFIRMED for e in events)


def test_close_equal_to_setup_low_does_not_cancel_and_equal_to_high_does_not_confirm():
    at_low = (90.0, 90.5, 88.9, SETUP[2])
    at_high = (92.0, 92.5, 91.0, SETUP[1])
    events = detect_events(with_setup([at_low, at_high, at_high, INSIDE, INSIDE]))
    assert [e.kind for e in events] == [ARMED, EXPIRED]


def test_confirmation_stop_uses_lowest_low_from_setup_to_confirmation():
    # s+1 trades below the setup low (88.5 < 89) but closes above the high: no cancel.
    low_wick = (91.0, 93.0, 88.5, 92.5)
    events = detect_events(with_setup([low_wick, ABOVE]))
    assert [e.kind for e in events] == [ARMED, CONFIRMED]
    signal = events[-1].signal
    assert signal.raw_stop == pytest.approx(88.5 - 0.25 * signal.atr)


def test_previous_bar_setup_blocks_a_new_run():
    """D4: a raw setup bar right after another raw setup bar is not a new setup, even
    after the first one has been cancelled on that same bar."""
    second = (88.6, 88.75, 86.0, 88.7)  # closes below 89 (cancels) and is itself a setup bar
    candles = with_setup([second])
    engine_setups = [e for e in detect_events(candles) if e.kind == ARMED]
    from strategy.m1_conf import _Series
    series = _Series(candles, FROZEN_SETTINGS)
    i = len(candles) - 1
    assert is_setup_bar(candles[i], series.ema[i], series.atr[i], series.session_bar[i], BULLISH)
    assert [e.setup.candle.start for e in engine_setups] == [at(SETUP_INDEX)]


def test_second_same_direction_setup_is_ignored_while_armed():
    neutral = (91.8, 92.0, 90.8, 91.0)
    second = (90.5, 91.2, 89.2, 91.0)  # a raw setup bar at s+2, previous bar is not
    candles = with_setup([neutral, second, INSIDE, INSIDE, INSIDE])
    from strategy.m1_conf import _Series
    series = _Series(candles, FROZEN_SETTINGS)
    j = SETUP_INDEX + 2 + 5  # list index: 5 warm-up candles precede the session
    assert is_setup_bar(candles[j], series.ema[j], series.atr[j], series.session_bar[j], BULLISH)
    events = detect_events(candles)
    assert [e.kind for e in events] == [ARMED, EXPIRED]
    assert events[0].setup.candle.start == at(SETUP_INDEX)


# --------------------------------------------------------------- session and warm-up
def test_setup_needs_five_prior_sessions():
    assert detect_signals(with_setup([ABOVE, ABOVE], sessions=4)) == []
    assert len(detect_signals(with_setup([ABOVE, ABOVE], sessions=5))) == 1


def test_setup_needs_25_completed_session_bars():
    # flat=20 puts the setup at session bar 24, flat=21 at 25.
    assert not any(e.kind == ARMED for e in detect_events(with_setup([], flat=20)))
    assert any(e.kind == ARMED for e in detect_events(with_setup([], flat=21)))


def test_pre_open_candles_do_not_count_as_session_bars():
    candles = with_setup([], flat=20)
    pre = [bar(at(0) - dt.timedelta(minutes=m), 100.0, 100.5, 99.5, 100.0) for m in (2, 1)]
    candles = candles[:5] + pre + candles[5:]
    assert not any(e.kind == ARMED for e in detect_events(candles))


def test_armed_setup_expires_when_a_new_session_starts():
    candles = with_setup([INSIDE])
    next_day = DAY + dt.timedelta(days=1)
    candles += [bar(at(0, next_day), *ABOVE), bar(at(1, next_day), *ABOVE)]
    events = detect_events(candles)
    assert kinds(events)[-1] == (EXPIRED, BULLISH, at(0, next_day))
    assert events[-1].reason == "session ended before confirmation"


def test_incomplete_candles_are_never_evaluated():
    candles = with_setup([ABOVE])
    candles.append(bar(at(SETUP_INDEX + 2), *ABOVE, complete=False))
    assert not any(e.kind == CONFIRMED for e in detect_events(candles))


# --------------------------------------------------------------- cooldown (D6)
def quiet_session(n):
    return warmup() + [bar(at(i), 100.0, 100.5, 99.5, 100.0) for i in range(n)]


def armed_state(direction, setup_index, last_signal_index):
    if direction == BULLISH:
        candle = CandleView(at(setup_index), 100.0, 100.4, 99.6, 100.2)
    else:
        candle = CandleView(at(setup_index), 100.0, 100.4, 99.6, 99.8)
    setup = M1Setup(f"T-{direction}", direction, candle, 0.0, 1.0, setup_index)
    return M1State(armed={direction: setup},
                   last_signal_start={BULLISH: at(last_signal_index)},
                   last_evaluated=at(setup_index))


def confirm_at(direction, setup_index, confirm_index):
    candles = quiet_session(confirm_index + 1)
    up = (100.5, 101.0, 100.45, 100.8)
    dn = (99.5, 99.55, 99.0, 99.2)
    ohlc = up if direction == BULLISH else dn
    for i in (confirm_index - 1, confirm_index):
        candles[5 + i] = bar(at(i), *ohlc)
    return candles


@pytest.mark.parametrize("bars_after_signal,expected", [(10, CANCELLED), (11, CONFIRMED)])
def test_cooldown_blocks_the_next_10_bars_excluding_the_signal_bar(bars_after_signal, expected):
    signal_index = 30
    confirm_index = signal_index + bars_after_signal
    setup_index = confirm_index - 2
    state = armed_state(BULLISH, setup_index, signal_index)
    events, new_state = M1Engine().advance(confirm_at(BULLISH, setup_index, confirm_index), state)
    resolved = [e for e in events if e.setup.setup_id == "T-BULLISH"]
    assert [e.kind for e in resolved] == [expected]
    if expected == CANCELLED:
        assert resolved[0].reason.startswith(COOLDOWN_BLOCKED + ":")  # P4: a reason, not a status
        assert resolved[0].signal is None
    # P3: the engine never starts or extends a cooldown by itself.
    assert new_state.last_signal_start == {BULLISH: at(signal_index)}


def test_cooldown_is_per_direction():
    state = armed_state(BEARISH, 33, 30)  # bullish signal at bar 30, bearish setup at 33
    events, _ = M1Engine().advance(confirm_at(BEARISH, 33, 35), state)
    assert [e.kind for e in events if e.setup.setup_id == "T-BEARISH"] == [CONFIRMED]


def second_setup_after_signal(alerted):
    """Setup A confirms on candle 32; setup B (same direction) then confirms on 36,
    4 candles later. B is blocked only if A was alerted (P3)."""
    candles = quiet_session(37)
    up = (100.5, 101.0, 100.45, 100.8)
    for i in (31, 32, 35, 36):
        candles[5 + i] = bar(at(i), *up)
    candle_a = CandleView(at(30), 100.0, 100.4, 99.6, 100.2)
    candle_b = CandleView(at(34), 100.0, 100.4, 99.6, 100.2)
    engine = M1Engine()
    state = M1State(armed={BULLISH: M1Setup("A", BULLISH, candle_a, 0.0, 1.0, 30)},
                    last_evaluated=at(30))
    first, state = engine.advance(candles, state, stop_after_signal=True)
    assert [e.kind for e in first] == [CONFIRMED] and state.last_evaluated == at(32)
    if alerted:
        state = state.with_alert(BULLISH, first[0].candle_start)
    state = dataclasses.replace(state, armed={BULLISH: M1Setup("B", BULLISH, candle_b, 0.0, 1.0, 34)},
                                last_evaluated=at(34))
    rest, state = engine.advance(candles, state)
    return [e for e in rest if e.setup.setup_id == "B"], state


def test_alerted_signal_starts_the_cooldown():
    events, state = second_setup_after_signal(alerted=True)
    assert [e.kind for e in events] == [CANCELLED]
    assert events[0].reason.startswith(COOLDOWN_BLOCKED)
    assert state.last_signal_start == {BULLISH: at(32)}


def test_rejected_or_blocked_signal_does_not_consume_the_cooldown():
    events, state = second_setup_after_signal(alerted=False)
    assert [e.kind for e in events] == [CONFIRMED]
    assert state.last_signal_start == {}


def test_detect_events_applies_the_cooldown_only_for_accepted_signals():
    candles = with_setup([ABOVE, ABOVE])
    assert len(detect_signals(candles, alerted=lambda s: False)) == 1
    _, state = M1Engine().advance(candles)
    assert state.last_signal_start == {}


def test_stop_after_signal_pauses_on_the_confirmation_candle():
    candles = with_setup([ABOVE, ABOVE, INSIDE, INSIDE])
    events, state = M1Engine().advance(candles, stop_after_signal=True)
    assert events[-1].kind == CONFIRMED and state.last_evaluated == at(SETUP_INDEX + 2)
    rest, state = M1Engine().advance(candles, state, stop_after_signal=True)
    assert rest == [] and state.last_evaluated == candles[-1].start


def test_with_alert_only_moves_forward_and_validates_direction():
    state = M1State().with_alert(BULLISH, at(40))
    assert state.with_alert(BULLISH, at(35)) is state
    assert state.with_alert(BULLISH, at(41)).last_signal_start == {BULLISH: at(41)}
    assert state.with_alert(BEARISH, at(10)).last_signal_start == {BULLISH: at(40), BEARISH: at(10)}
    with pytest.raises(ValueError):
        state.with_alert("SIDEWAYS", at(41))
    assert set(DIRECTIONS) == {BULLISH, BEARISH}


# --------------------------------------------------------------- symmetry
def test_bearish_is_an_exact_mirror_of_bullish():
    candles = with_setup([INSIDE, ABOVE, ABOVE])
    bull = detect_events(candles)
    bear = detect_events(mirror(candles))
    assert [(e.kind, e.candle_start) for e in bull] == [(e.kind, e.candle_start) for e in bear]
    assert {e.setup.direction for e in bull} == {BULLISH}
    assert {e.setup.direction for e in bear} == {BEARISH}
    b, s = bull[-1].signal, bear[-1].signal
    assert s.signal_id == b.signal_id.replace("-UP", "-DN")
    assert s.atr == pytest.approx(b.atr)
    assert s.entry_reference == pytest.approx(MIRROR - b.entry_reference)
    assert s.raw_stop == pytest.approx(MIRROR - b.raw_stop)
    assert s.stop_level == pytest.approx(MIRROR - b.stop_level)
    assert s.option_type == "PE"


@pytest.mark.parametrize("after", [[BELOW], [INSIDE] * 5, [INSIDE, INSIDE, ABOVE, ABOVE]])
def test_mirror_symmetry_for_cancel_expire_and_late_confirm(after):
    candles = with_setup(after)
    assert [(e.kind, e.candle_start) for e in detect_events(candles)] == \
        [(e.kind, e.candle_start) for e in detect_events(mirror(candles))]


# --------------------------------------------------------------- restart and causality
def serialise(events):
    return [(e.kind, e.setup.setup_id, e.candle_start, e.reason,
             e.signal and dataclasses.astuple(e.signal)) for e in events]


@pytest.mark.parametrize("scenario", [
    [ABOVE, ABOVE], [INSIDE] * 5, [INSIDE, BELOW], [INSIDE, INSIDE, INSIDE, ABOVE, ABOVE]])
def test_restart_at_every_candle_matches_an_uninterrupted_run(scenario):
    candles = with_setup(scenario)
    expected = serialise(detect_events(candles))
    engine = M1Engine()
    for cut in range(1, len(candles)):
        first, state = engine.advance(candles[:cut])
        restored = M1State.from_dict(json.loads(json.dumps(state.as_dict())))
        rest, _ = engine.advance(candles, restored)
        assert serialise(first + rest) == expected, f"restart after candle {cut}"


def test_reevaluating_the_same_candles_produces_no_duplicate_events():
    candles = with_setup([ABOVE, ABOVE])
    engine = M1Engine()
    events, state = engine.advance(candles)
    again, state2 = engine.advance(candles, state)
    assert len(events) == 2 and again == [] and state2 == state


def test_events_never_depend_on_later_candles():
    candles = with_setup([INSIDE, INSIDE, ABOVE, ABOVE, INSIDE])
    full = detect_events(candles)
    for cut in range(1, len(candles) + 1):
        visible = candles[cut - 1].start
        assert serialise(detect_events(candles[:cut])) == \
            serialise([e for e in full if e.candle_start <= visible])


def test_engine_is_deterministic():
    candles = with_setup([INSIDE, ABOVE, ABOVE])
    assert serialise(detect_events(candles)) == serialise(detect_events(list(candles)))


# --------------------------------------------------------------- isolation
def test_module_has_no_vx_or_infrastructure_imports():
    path = pathlib.Path(__file__).resolve().parents[1] / "strategy" / "m1_conf.py"
    tree = ast.parse(path.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"__future__", "bisect", "dataclasses", "datetime", "typing"}
    assert "ACTIVE_STRATEGY" not in path.read_text()
