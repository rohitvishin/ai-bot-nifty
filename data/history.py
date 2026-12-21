"""Historical index candle seeding for the 5m and 15m context.

Live candles are built in memory from the feed, so right after a start the
5m/15m series is empty and EMA50 on 15m would need about two sessions of live
data. This module fetches completed candles from Upstox before the engine
evaluates signals:

- previous sessions through the v3 historical-candle endpoint, and
- the current session's already-completed candles through the intraday
  endpoint (so a mid-session restart does not blind the higher timeframes).

Rules:
- Only complete candles inside the exchange session are kept. A candle whose
  window has not ended at `as_of` is still forming and is dropped.
- Rows that are malformed or internally inconsistent (non-positive prices,
  high below low, ...) are counted and skipped; nothing is repaired or
  fabricated, and a missing candle stays missing.
- Candles are returned oldest-first and de-duplicated by start time.
- A fetch failure returns an explicit not-ok result with the reason; the
  caller keeps the higher timeframes in INSUFFICIENT_DATA instead of
  assuming a neutral context. Authentication failures are not swallowed.
"""
from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from broker.upstox_client import UpstoxApiError, UpstoxRateLimitError
from data.candle_builder import Candle

DEFAULT_LOOKBACK_DAYS = 10  # calendar days; about 6 sessions, enough for EMA50 on 15m


@dataclass(frozen=True)
class SeedResult:
    timeframe: str
    candles: tuple[Candle, ...]  # complete, in-session, oldest first
    sessions: int
    skipped_rows: int
    ok: bool
    detail: str
    # Official close per session. Upstox returns the index closing value as a
    # post-close print (15:30 / 15:35), which is NOT the last 15:25 candle's close.
    session_closes: typing.Mapping[dt.date, float] = field(default_factory=dict)


def _hhmm(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def parse_candle_rows(
    rows: typing.Iterable[typing.Sequence[typing.Any]],
    instrument_key: str,
    interval_minutes: int,
    timezone_name: str,
    session_open: str,
    session_close: str,
    as_of: dt.datetime,
) -> tuple[list[Candle], int]:
    """Convert Upstox candle rows to Candle objects. Returns (candles, skipped)."""
    zone = ZoneInfo(timezone_name)
    open_minute, close_minute = _hhmm(session_open), _hhmm(session_close)
    timeframe = f"{interval_minutes}m"
    by_start: dict[dt.datetime, Candle] = {}
    skipped = 0
    for row in rows:
        try:
            start = dt.datetime.fromisoformat(str(row[0])).astimezone(zone)
            open_, high, low, close = (float(row[i]) for i in range(1, 5))
            volume = int(row[5]) if len(row) > 5 and row[5] else None
        except (TypeError, ValueError):
            skipped += 1
            continue
        minute_of_day = start.hour * 60 + start.minute
        if minute_of_day >= close_minute and min(open_, high, low, close) > 0:
            continue  # post-close print: handled by `extract_session_closes`
        valid = (
            min(open_, high, low, close) > 0
            and high >= max(open_, close)
            and low <= min(open_, close)
            and open_minute <= minute_of_day < close_minute
            and (minute_of_day - open_minute) % interval_minutes == 0
        )
        if not valid:
            skipped += 1
            continue
        if start + dt.timedelta(minutes=interval_minutes) > as_of:
            continue  # still forming at as_of; never treated as complete
        by_start[start] = Candle(
            instrument_key=instrument_key,
            timeframe=timeframe,
            start=start,
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=volume,
            complete=True,
            minutes_covered=interval_minutes,
            expected_minutes=interval_minutes,
        )
    return [by_start[start] for start in sorted(by_start)], skipped


def extract_session_closes(
    rows: typing.Iterable[typing.Sequence[typing.Any]],
    timezone_name: str,
    session_close: str,
) -> dict[dt.date, float]:
    """Official close per date: the close of the latest post-close print."""
    zone = ZoneInfo(timezone_name)
    close_minute = _hhmm(session_close)
    latest: dict[dt.date, tuple[dt.datetime, float]] = {}
    for row in rows:
        try:
            start = dt.datetime.fromisoformat(str(row[0])).astimezone(zone)
            close = float(row[4])
        except (TypeError, ValueError):
            continue
        if start.hour * 60 + start.minute < close_minute or close <= 0:
            continue
        day = start.date()
        if day not in latest or start > latest[day][0]:
            latest[day] = (start, close)
    return {day: value for day, (_, value) in latest.items()}


def fetch_seed_candles(
    client: typing.Any,
    instrument_key: str,
    interval_minutes: int,
    as_of: dt.datetime,
    timezone_name: str,
    session_open: str,
    session_close: str,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> SeedResult:
    """Fetch previous-session and today's completed candles for one timeframe."""
    timeframe = f"{interval_minutes}m"
    today = as_of.date()
    previous_day = today - dt.timedelta(days=1)
    from_day = today - dt.timedelta(days=lookback_days)
    rows: list[typing.Any] = []
    notes: list[str] = []
    try:
        rows.extend(
            client.get_historical_candles(
                instrument_key, interval_minutes,
                previous_day.isoformat(), from_day.isoformat(),
            )
        )
    except (UpstoxApiError, UpstoxRateLimitError) as exc:
        return SeedResult(
            timeframe, (), 0, 0, False,
            f"{timeframe} history unavailable: {exc}",
        )
    try:
        rows.extend(client.get_intraday_candles(instrument_key, interval_minutes))
    except (UpstoxApiError, UpstoxRateLimitError) as exc:
        # Before the open (or on a holiday) there is nothing intraday to fetch.
        notes.append(f"intraday {timeframe} candles not available ({type(exc).__name__})")
    candles, skipped = parse_candle_rows(
        rows, instrument_key, interval_minutes, timezone_name,
        session_open, session_close, as_of,
    )
    sessions = len({c.start.date() for c in candles})
    closes = extract_session_closes(rows, timezone_name, session_close)
    if not candles:
        return SeedResult(
            timeframe, (), 0, skipped, False,
            f"no usable {timeframe} candles returned", 
        )
    detail = (
        f"{len(candles)} {timeframe} candles over {sessions} session(s), "
        f"{skipped} row(s) skipped"
    )
    if notes:
        detail += "; " + "; ".join(notes)
    return SeedResult(timeframe, tuple(candles), sessions, skipped, True, detail, closes)
