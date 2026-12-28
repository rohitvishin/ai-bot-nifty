"""VX rules: expansion, breakout, outer third, CONTINUE / REJECT / NO SIGNAL, stops, clamp, safety."""
from __future__ import annotations

import datetime as dt
import json
import pathlib

import pytest

from strategy.vx import (
    BEARISH,
    BULLISH,
    CONTINUE,
    FROZEN_SETTINGS,
    REJECT,
    VXEngine,
    VXSettings,
    candidate_for,
    clamp_stop,
    detect_signals,
    wilder_atr,
)
from vx_fixtures import ZONE, candle, fake_signal, flat_series, session_start

DAY = dt.date(2026, 12, 14)


def at(hh, mm):
    return dt.datetime(DAY.year, DAY.month, DAY.day, hh, mm, tzinfo=ZONE)


def build(x, r, x_time=(9, 30)):
    """Quiet session (every candle range 4.0, 24998..25002) up to X, then X and R as (o,h,l,c)."""
    x_start = at(*x_time)
    prior = flat_series(session_start(DAY), int((x_start - session_start(DAY)).total_seconds() // 60))
    return prior + [candle(x_start, *x), candle(x_start + dt.timedelta(minutes=1), *r)]


# X: range 13 (>= 2 x mean 4), high 25012 breaks 25002, closes 25011 (location 0.92). midpoint 25005.5.
UP_X = (25000.0, 25012.0, 24999.0, 25011.0)
DN_X = (25000.0, 25001.0, 24988.0, 24989.0)   # mirror: low 24988 breaks 24998, location 0.08, midpoint 24994.5
R_CONTINUE_UP = (25011.0, 25016.0, 25009.0, 25015.0)    # closes beyond X close, low above midpoint
R_REJECT_MID_UP = (25010.0, 25010.5, 25002.0, 25004.0)  # closes below the midpoint
R_REJECT_SWEEP_UP = (25011.0, 25013.0, 25003.0, 25006.0)  # sweeps X high, closes in its lower half, still above the midpoint
R_NONE_UP = (25008.0, 25010.0, 25006.0, 25008.0)        # inside X, above midpoint, below X close


def only(candles):
    signals = detect_signals(candles)
    return signals[0] if signals else None


# ------------------------------------------------------------ expansion detection
def test_expansion_requires_two_times_the_mean_prior_range():
    # prior mean range is exactly 4.0: a range of 8.0 qualifies, 7.9 does not
    at_limit = build((25000.0, 25003.0, 24995.0, 25002.5), R_CONTINUE_UP)
    assert at_limit[-2].high - at_limit[-2].low == 8.0
    below = build((25000.0, 25002.9, 24995.0, 25002.4), R_CONTINUE_UP)
    assert below[-2].high - below[-2].low == pytest.approx(7.9)
    r_up = (25003.0, 25008.0, 25002.6, 25007.0)
    assert only(build((25000.0, 25003.0, 24995.0, 25002.5), r_up)) is not None
    assert only(build((25000.0, 25002.9, 24995.0, 25002.4), r_up)) is None


def test_range_uses_the_ten_candles_before_the_expansion_candle_not_the_expansion_itself():
    candles = build(UP_X, R_CONTINUE_UP)
    signal = only(candles)
    assert signal.mean_prior_range == pytest.approx(4.0)       # X's own 13.0 is excluded
    # a more volatile prior window raises the bar: mean 8 means X (13) is no longer >= 16
    noisy = flat_series(session_start(DAY), 15, rng=8.0)
    start = at(9, 30)
    assert detect_signals(noisy + [candle(start, *UP_X), candle(start + dt.timedelta(minutes=1), *R_CONTINUE_UP)]) == []


def test_expansion_must_break_the_preceding_ten_candle_range():
    # big range, closes in the outer third, but the high stays inside the prior range (<= 25002)
    inside = (24990.0, 25002.0, 24980.0, 25001.0)
    assert only(build(inside, (25001.0, 25004.0, 25000.0, 25003.0))) is None


@pytest.mark.parametrize("close,expected", [(25011.0, True), (25004.0, False)])
def test_expansion_must_close_in_the_outer_third(close, expected):
    # range 12 (24999..25011); outer third starts at 25007: 25011 passes, 25004 does not
    candles = build((25000.0, 25011.0, 24999.0, close), (close, close + 6, close - 1, close + 5))
    assert (only(candles) is not None) is expected


def test_down_expansion_is_the_mirror_image():
    signal = only(build(DN_X, (24989.0, 24991.0, 24984.0, 24985.0)))
    assert signal is not None and signal.module == CONTINUE
    assert signal.expansion_direction == BEARISH and signal.direction == BEARISH and signal.option_type == "PE"


# ------------------------------------------------------------ next-candle state machine
def test_continue_keeps_the_expansion_direction_and_stops_below_the_midpoint():
    signal = only(build(UP_X, R_CONTINUE_UP))
    assert signal.module == CONTINUE and signal.direction == BULLISH and signal.option_type == "CE"
    assert signal.stop_level == pytest.approx(25005.5 - 0.25 * signal.atr)


def test_continue_is_not_issued_if_the_next_candle_retraces_through_the_midpoint():
    r = (25011.0, 25016.0, 25004.0, 25015.0)     # closes higher but its low dips below the midpoint
    assert only(build(UP_X, r)) is None


@pytest.mark.parametrize("r", [R_REJECT_MID_UP, R_REJECT_SWEEP_UP])
def test_reject_fades_the_expansion_and_stops_beyond_the_extreme_of_both_candles(r):
    signal = only(build(UP_X, r))
    assert signal.module == REJECT and signal.direction == BEARISH and signal.option_type == "PE"
    assert signal.expansion_direction == BULLISH
    assert signal.stop_level == pytest.approx(max(25012.0, r[1]) + 0.25 * signal.atr)


def test_sweep_rejection_needs_the_lower_half_close_up_expansion():
    # sweeps X high (25013 >= 25012), closes below X close (25010 < 25011) and above the midpoint (25005.5) -
    # the ONLY remaining test is the close location inside the confirmation candle
    upper_half = (25009.0, 25013.0, 25005.6, 25010.0)          # location 0.59: no signal
    lower_half = (25009.0, 25013.0, 25003.0, 25006.0)          # location 0.30: REJECT
    assert only(build(UP_X, upper_half)) is None
    assert only(build(UP_X, lower_half)).module == REJECT


def test_sweep_rejection_needs_the_upper_half_close_down_expansion():
    # mirror: sweeps X low (24987 <= 24988), closes above X close (24989) and below the midpoint (24994.5)
    lower_half = (24989.0, 24999.0, 24987.0, 24991.0)          # location 0.33: no signal
    upper_half = (24989.0, 24999.0, 24987.0, 24993.0)          # location 0.50: REJECT, trade turns bullish
    assert only(build(DN_X, lower_half)) is None
    fade = only(build(DN_X, upper_half))
    assert fade.module == REJECT and fade.direction == BULLISH and fade.expansion_direction == BEARISH
    assert fade.stop_level == pytest.approx(min(24988.0, 24987.0) - 0.25 * fade.atr)


def test_neither_condition_means_no_signal_and_the_setup_is_discarded():
    candles = build(UP_X, R_NONE_UP)
    assert detect_signals(candles) == []
    # the setup is not revived by later candles: the engine only ever pairs X with the next candle
    start = candles[-1].start
    follow = candle(start + dt.timedelta(minutes=1), 25008.0, 25020.0, 25007.0, 25019.0)
    assert detect_signals(candles + [follow]) == []


def test_one_expansion_never_produces_both_directions():
    for r in (R_CONTINUE_UP, R_REJECT_MID_UP, R_REJECT_SWEEP_UP, R_NONE_UP):
        signals = detect_signals(build(UP_X, r))
        assert len({s.expansion.start for s in signals}) == len(signals) <= 1
    # a candle that satisfies BOTH tests: CONTINUE needs close > X close, REJECT needs close < midpoint - impossible together
    assert only(build(UP_X, (25011.0, 25020.0, 25001.0, 25015.0))) is None


# ------------------------------------------------------------ stop clamp
@pytest.mark.parametrize(
    "entry,stop,direction,expected",
    [
        (25000.0, 24995.0, BULLISH, 24990.0),    # 5 < 1 ATR(10): widened to exactly 1 ATR
        (25000.0, 24970.0, BULLISH, 24970.0),    # 3 ATR: kept
        (25000.0, 24960.0, BULLISH, 24960.0),    # exactly 4 ATR: kept
        (25000.0, 24959.0, BULLISH, None),       # 4.1 ATR: signal skipped
        (25000.0, 25005.0, BEARISH, 25010.0),
        (25000.0, 25041.0, BEARISH, None),
        (25000.0, 25010.0, BULLISH, None),       # stop on the wrong side of the entry
    ],
)
def test_stop_distance_is_clamped_to_one_to_four_atr(entry, stop, direction, expected):
    assert clamp_stop(entry, stop, 10.0, direction) == expected


def test_clamp_refuses_missing_or_non_positive_atr():
    assert clamp_stop(25000.0, 24990.0, 0.0, BULLISH) is None
    assert clamp_stop(25000.0, 24990.0, None, BULLISH) is None


# ------------------------------------------------------------ incomplete / unsafe input
def test_an_incomplete_candle_is_never_used():
    candles = build(UP_X, R_CONTINUE_UP)
    forming = candles[:-1] + [candle(candles[-1].start, *R_CONTINUE_UP, complete=False)]
    assert detect_signals(forming) == []
    engine = VXEngine()
    assert engine.update(forming) == [] and engine.counters.evaluated == 0
    assert len(engine.update(candles)) == 1                       # the completed candle then evaluates


def test_a_missing_minute_inside_the_window_blocks_evaluation_instead_of_inventing_a_candle():
    candles = build(UP_X, R_CONTINUE_UP)
    gapped = candles[:-8] + candles[-7:]
    assert detect_signals(gapped) == []


def test_candles_from_two_sessions_are_never_mixed_in_one_window():
    day1 = flat_series(dt.datetime(2026, 12, 11, 15, 5, tzinfo=ZONE), 10)          # ends 15:14 on the 11th
    start = at(9, 30)
    mixed = day1 + [candle(start, *UP_X), candle(start + dt.timedelta(minutes=1), *R_CONTINUE_UP)]
    assert detect_signals(mixed) == []


def test_needs_ten_prior_session_candles():
    start = at(9, 30)
    too_few = flat_series(at(9, 21), 9)       # 09:21..09:29 -> only 9 candles precede X
    assert detect_signals(too_few + [candle(start, *UP_X), candle(start + dt.timedelta(minutes=1), *R_CONTINUE_UP)]) == []
    enough = flat_series(at(9, 20), 10)
    assert len(detect_signals(enough + [candle(start, *UP_X), candle(start + dt.timedelta(minutes=1), *R_CONTINUE_UP)])) == 1


# ------------------------------------------------------------ session window
def test_expansion_before_0930_is_ignored_and_0930_is_allowed():
    assert only(build(UP_X, R_CONTINUE_UP, x_time=(9, 29))) is None
    assert only(build(UP_X, R_CONTINUE_UP, x_time=(9, 30))) is not None


def test_confirmation_candle_after_1445_is_ignored_and_1445_is_allowed():
    assert only(build(UP_X, R_CONTINUE_UP, x_time=(14, 44))) is not None     # R starts 14:45
    assert only(build(UP_X, R_CONTINUE_UP, x_time=(14, 45))) is None         # R starts 14:46


# ------------------------------------------------------------ ATR, settings, identity
def test_wilder_atr_matches_the_hand_calculation():
    flat = flat_series(session_start(DAY), 40)
    atr = wilder_atr(flat)
    assert atr[0] == 4.0 and atr[-1] == pytest.approx(4.0, abs=1e-6)
    spike = flat + [candle(flat[-1].start + dt.timedelta(minutes=1), 25000.0, 25030.0, 25000.0, 25010.0)]
    assert wilder_atr(spike)[-1] == pytest.approx((atr[-1] * 13 + 30.0) / 14)


def test_frozen_parameters_are_the_researched_values_and_validated():
    s = FROZEN_SETTINGS
    assert (s.lookback, s.size_multiple, s.stop_buffer_atr, s.atr_period) == (10, 2.0, 0.25, 14)
    assert (s.min_stop_atr, s.max_stop_atr) == (1.0, 4.0)
    assert (s.first_expansion_time, s.last_confirmation_time) == ("09:30", "14:45")
    assert s.outer_fraction == pytest.approx(2.0 / 3.0)
    for bad in (VXSettings(lookback=1), VXSettings(size_multiple=1.0), VXSettings(outer_fraction=0.4),
                VXSettings(min_stop_atr=5.0), VXSettings(stop_buffer_atr=-1)):
        with pytest.raises(ValueError):
            bad.validate()


def test_signal_ids_are_unique_and_stable_per_expansion_candle():
    signal = only(build(UP_X, R_CONTINUE_UP))
    assert signal.signal_id == "VX-20261214-0930-CONTINUE-UP"
    assert only(build(UP_X, R_CONTINUE_UP)).signal_id == signal.signal_id
    assert signal.signal_time == at(9, 32)          # the close of the confirmation candle
    assert signal.evidence()[0].startswith("expansion candle 09:30")


def test_candidate_validity_window():
    signal = fake_signal(at(10, 0))
    candidate = candidate_for(signal, 120.0)
    assert not candidate.is_expired_as_of(at(10, 2))
    assert candidate.is_expired_as_of(at(10, 2) + dt.timedelta(seconds=1))
    assert candidate.direction == BULLISH and candidate.candidate_id == signal.signal_id


# ------------------------------------------------------------ live engine behaviour
def test_engine_evaluates_each_completed_candle_once_and_emits_a_signal_once():
    candles = build(UP_X, R_CONTINUE_UP)
    engine = VXEngine()
    assert engine.update(candles[:-1]) == []
    first = engine.update(candles)
    assert len(first) == 1 and engine.update(candles) == [] and engine.update(candles) == []
    assert engine.counters.signals == 1 and engine.counters.continue_signals == 1


def test_engine_ignores_a_series_too_short_to_evaluate():
    assert VXEngine().update(flat_series(session_start(DAY), 5)) == []


# ------------------------------------------------------------ no look-ahead (real data)
FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "nifty_2026-12-28_1m.json"


def real_candles():
    payload = json.loads(FIXTURE.read_text())
    return [candle(dt.datetime.fromisoformat(s), o, h, l, c) for s, o, h, l, c in payload["candles"]]


def test_signals_only_depend_on_candles_up_to_the_confirmation_candle():
    candles = real_candles()
    full = {s.signal_id: s for s in detect_signals(candles)}
    assert len(full) >= 8
    for cut in (420, 500, 560, 640, 700):
        prefix = {s.signal_id: s for s in detect_signals(candles[:cut])}
        # every prefix signal exists in the full run with identical values...
        for signal_id, signal in prefix.items():
            assert full[signal_id] == signal
        # ...and every full-run signal whose confirmation candle is inside the prefix is already there
        for signal_id, signal in full.items():
            if signal.confirmation.start <= candles[cut - 1].start:
                assert signal_id in prefix


def test_rewriting_the_future_never_changes_an_earlier_signal():
    candles = real_candles()
    cut = 560
    baseline = [s for s in detect_signals(candles) if s.confirmation.start <= candles[cut - 1].start]
    tampered = candles[:cut] + [candle(c.start, c.open + 90, c.high + 140, c.low - 60, c.close - 80) for c in candles[cut:]]
    after = [s for s in detect_signals(tampered) if s.confirmation.start <= candles[cut - 1].start]
    assert baseline == after
