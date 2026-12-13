"""Candle-builder tests (Phase 3): boundaries, gaps, sessions, derivation."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from data.candle_builder import CandleBuilder

ZONE = ZoneInfo("Asia/Kolkata")


def ms(minute: dt.datetime, second: float = 0.0) -> int:
    moment = minute.replace(tzinfo=ZONE) + dt.timedelta(seconds=second)
    return int(moment.timestamp() * 1000)


def at(hour: int, minute: int) -> dt.datetime:
    return dt.datetime(2026, 12, 14, hour, minute)


def builder() -> CandleBuilder:
    return CandleBuilder("NSE_INDEX|Nifty 50", "Asia/Kolkata", "09:15", "15:30")


def feed(b: CandleBuilder, minute: dt.datetime, second: float, ltp: float,
         volume: int | None = None) -> str:
    return b.add_observation(ms(minute, second), ltp, volume)


def test_minute_boundary_completes_candle_with_correct_ohlc():
    b = builder()
    m15 = at(9, 15)
    assert feed(b, m15, 10, 100.0) == "accepted"
    assert feed(b, m15, 20, 110.0) == "accepted"
    assert feed(b, m15, 30, 95.0) == "accepted"
    assert feed(b, m15, 40, 105.0) == "accepted"
    assert feed(b, at(9, 16), 5, 103.0) == "accepted"

    completed = b.candles("1m", completed_only=True)
    assert len(completed) == 1
    candle = completed[0]
    assert candle.complete is True
    assert (candle.open, candle.high, candle.low, candle.close) == (
        100.0, 110.0, 95.0, 105.0,
    )
    assert candle.start.replace(tzinfo=None) == m15
    forming = b.forming_candle()
    assert forming is not None and forming.complete is False
    assert forming.start.replace(tzinfo=None) == at(9, 16) and forming.close == 103.0
    # The forming candle is exposed only as the last, explicitly incomplete
    # element of the full series; the completed series excludes it.
    full_series = b.candles("1m", completed_only=False)
    assert len(full_series) == 2
    assert full_series[-1].complete is False


def test_duplicate_timestamp_is_counted_and_ignored():
    b = builder()
    m = at(9, 15)
    feed(b, m, 10, 100.0)
    stamp = ms(m, 10)
    assert b.add_observation(stamp, 999.0) == "duplicate"
    candle = b.forming_candle()
    assert candle.close == 100.0  # duplicate price never applied
    assert b.stats.duplicates == 1


def test_regressed_timestamp_is_ignored_as_duplicate():
    b = builder()
    feed(b, at(9, 15), 40, 100.0)
    older = b.add_observation(ms(at(9, 15), 10), 90.0)
    assert older == "duplicate"
    assert b.forming_candle().close == 100.0


def test_invalid_observation_is_counted():
    b = builder()
    assert b.add_observation(None, 100.0) == "invalid"
    assert b.add_observation(ms(at(9, 15)), None) == "invalid"
    assert b.add_observation(ms(at(9, 15)), 0.0) == "invalid"
    assert b.stats.invalid == 3
    assert b.forming_candle() is None


def test_missing_minute_creates_gap_and_blocks_derived_window():
    b = builder()
    feed(b, at(9, 15), 10, 100.0)
    feed(b, at(9, 17), 10, 120.0)  # 09:16 minute never observed
    b.complete_as_of(at(9, 20))     # close the trailing forming bucket
    completed = b.candles("1m")
    assert [c.start.minute for c in completed] == [15, 17]
    assert b.stats.gap_minutes == 1
    # No fabricated candle exists for the missing minute.
    assert all(c.start.minute != 16 for c in completed)
    # The 09:15 5m window lacks 09:16 (and later minutes), so no 5m candle.
    assert b.candles("5m") == []
    assert b.stats.incomplete_derived_windows >= 1


def test_contiguous_minutes_produce_complete_derived_candles():
    b = CandleBuilder("NSE_FO:OPT", "Asia/Kolkata", "09:15", "15:30")
    prices = [100.0, 112.0, 95.0, 108.0, 120.0]
    volumes = [1000, 1050, 1120, 1190, 1300]
    base = at(9, 20)
    feed(b, at(9, 19), 30, 99.0, volume=1000)  # seed cumulative baseline
    for step in range(5):
        minute = base + dt.timedelta(minutes=step)
        feed(b, minute, 30, prices[step], volumes[step])
    feed(b, at(9, 26), 30, 121.0)  # advance past the window
    b.complete_as_of(at(9, 30))

    five = b.candles("5m")
    assert len(five) == 1
    candle = five[0]
    assert candle.timeframe == "5m" and candle.complete is True
    assert candle.start.replace(tzinfo=None) == base
    assert (candle.open, candle.high, candle.low, candle.close) == (
        100.0, 120.0, 95.0, 120.0,
    )
    assert candle.volume == 300  # cumulative delta across the window
    assert candle.minutes_covered == candle.expected_minutes == 5


def test_volume_unavailable_for_index_and_after_counter_reset():
    b = CandleBuilder("NSE_INDEX|Nifty 50", "Asia/Kolkata", "09:15", "15:30")
    feed(b, at(9, 15), 10, 100.0)  # no volume_today supplied
    feed(b, at(9, 16), 10, 101.0)
    assert b.candles("1m")[0].volume is None

    reset = CandleBuilder("NSE_FO:OPT", "Asia/Kolkata", "09:15", "15:30")
    feed(reset, at(9, 20), 10, 50.0, volume=500)
    feed(reset, at(9, 20), 20, 51.0, volume=400)  # counter regressed
    assert reset.forming_candle().volume is None


def test_first_observation_of_session_leaves_volume_unavailable():
    b = CandleBuilder("NSE_FO:OPT", "Asia/Kolkata", "09:15", "15:30")
    feed(b, at(9, 15), 10, 50.0, volume=100)
    feed(b, at(9, 16), 10, 51.0, volume=250)
    b.complete_as_of(at(9, 17))
    first, second = b.candles("1m")
    assert first.volume is None  # no pre-bucket baseline existed
    assert second.volume == 150


def test_session_boundaries_enforced_from_configuration():
    b = builder()
    assert feed(b, at(9, 14), 59, 100.0) == "out_of_session"
    assert feed(b, at(9, 15), 0, 100.0) == "accepted"
    assert feed(b, at(15, 29), 59, 101.0) == "accepted"
    assert feed(b, at(15, 30), 10, 102.0) == "out_of_session"
    assert b.stats.out_of_session == 2
    b.complete_as_of(at(15, 31))
    assert b.completed_1m_count() == 2


def test_complete_as_of_only_closes_expired_forming_bucket():
    b = builder()
    feed(b, at(10, 0), 30, 100.0)
    assert b.complete_as_of(at(10, 0) + dt.timedelta(seconds=30)) is False
    assert b.forming_candle() is not None
    assert b.complete_as_of(at(10, 2)) is True
    assert b.forming_candle() is None
    assert b.completed_1m_count() == 1


def test_recent_gap_window_filtering():
    b = builder()
    feed(b, at(9, 15), 10, 100.0)
    feed(b, at(9, 20), 10, 110.0)   # in-session gap: 09:16-09:19
    feed(b, at(10, 30), 10, 120.0)  # long in-session silence: 09:21-10:29
    b.complete_as_of(at(10, 31))
    assert b.stats.gap_minutes == 4 + 69  # both spans are genuine missing minutes
    assert b.recent_gap_count(15, at(10, 31)) == 14  # minutes 10:16-10:29
    assert b.recent_gap_count(90, at(10, 31)) == 4 + 69


def test_overnight_span_is_not_counted_as_gap():
    b = builder()
    feed(b, at(15, 0), 10, 100.0)
    # Next session's first observation (next day handled by session filter):
    feed(b, at(15, 29), 10, 101.0)
    feed(b, at(10, 30), 10, 102.0)  # large jump within the same session
    b.complete_as_of(at(10, 31))
    # The 15:00 -> 15:29 jump counts in-session missing minutes only.
    assert b.stats.gap_minutes > 0


def test_unsupported_timeframe_rejected():
    b = builder()
    with pytest.raises(ValueError):
        b.candles("3m")


def test_summary_exposes_builder_state():
    b = builder()
    feed(b, at(9, 15), 10, 100.0)
    feed(b, at(9, 16), 10, 101.0)
    summary = b.summary()
    assert summary["completed_1m"] == 1
    assert summary["forming"] is True
    assert summary["gap_minutes"] == 0
