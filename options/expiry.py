"""Option expiry tradability, shared by discovery, selection and risk.

An option contract stops trading at the session close on its expiry date. A
calendar-date comparison alone therefore keeps an expired contract "alive" for
the rest of its expiry evening, and a process started then would build its
universe on it. Everything that asks "is this expiry usable?" uses this rule.

Nothing here knows weekdays or specific dates: expiries come from the
instrument master, so holiday-shifted expiries are just other dates.
"""
from __future__ import annotations

import datetime as dt
import typing

DEFAULT_SESSION_CLOSE = dt.time(15, 30)


def parse_clock(value: typing.Any) -> dt.time:
    """HH:MM (or a time) to dt.time."""
    if isinstance(value, dt.time):
        return value
    hours, minutes = str(value).split(":")[:2]
    return dt.time(int(hours), int(minutes))


def expiry_is_tradable(
    expiry: dt.date, now: dt.datetime, session_close: dt.time = DEFAULT_SESSION_CLOSE
) -> bool:
    """True for a future expiry, or today's expiry while the session is open.

    A missing expiry is never tradable.
    """
    if expiry is None:
        return False
    today = now.date()
    if expiry > today:
        return True
    if expiry == today:
        return now.time() < session_close
    return False
