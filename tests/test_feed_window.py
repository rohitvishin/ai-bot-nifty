"""Daily feed pause window helpers."""
from __future__ import annotations

import pytest

from data.feed_window import in_window, overlaps_session


@pytest.mark.parametrize(
    "hhmm, expected",
    [
        ("19:59", False), ("20:00", True), ("23:59", True), ("00:00", True),
        ("07:59", True), ("08:00", False), ("12:00", False),
    ],
)
def test_window_spanning_midnight(hhmm, expected):
    assert in_window(hhmm, "20:00", "08:00") is expected


def test_window_within_one_day_and_degenerate_window():
    assert in_window("01:00", "00:30", "02:00") is True
    assert in_window("02:00", "00:30", "02:00") is False
    assert in_window("05:00", "05:00", "05:00") is False


def test_overlap_with_trading_session():
    assert overlaps_session("20:00", "08:00", "09:15", "15:30") is False
    assert overlaps_session("15:30", "09:15", "09:15", "15:30") is False
    assert overlaps_session("20:00", "10:00", "09:15", "15:30") is True
    assert overlaps_session("12:00", "13:00", "09:15", "15:30") is True
