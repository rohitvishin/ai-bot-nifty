"""Daily time window helpers for pausing the market-data feed.

Times are 24-hour "HH:MM" strings in the exchange timezone. A window whose
start is later than its end spans midnight (for example 20:00 -> 08:00).
The start is inclusive and the end is exclusive.
"""
from __future__ import annotations


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def in_window(hhmm: str, start: str, end: str) -> bool:
    """True if the time of day falls inside the daily [start, end) window."""
    now, begin, finish = _minutes(hhmm), _minutes(start), _minutes(end)
    if begin == finish:
        return False
    if begin < finish:
        return begin <= now < finish
    return now >= begin or now < finish


def overlaps_session(start: str, end: str, open_: str, close: str) -> bool:
    """True if the window covers any minute of [open_, close)."""
    return any(
        in_window(f"{minute // 60:02d}:{minute % 60:02d}", start, end)
        for minute in range(_minutes(open_), _minutes(close))
    )
