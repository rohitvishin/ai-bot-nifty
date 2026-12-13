"""In-memory candle builder for live feed observations.

Phase 3 rules implemented:
- One-minute candles are assigned to buckets by exchange timestamp (LTPC.ltt)
  in the configured exchange timezone; local receive time never influences
  bucketing.
- The currently accumulating bucket is a FORMING candle and is never exposed
  as completed. A candle completes only when a later observation lands in a
  newer bucket or when the exchange clock passes the bucket end.
- Session boundaries come from configuration; observations outside the
  session are counted and ignored, never folded into candles.
- Missing minutes are recorded as gaps. No candle is fabricated for a gap,
  and derived 5m/15m aggregates are emitted only when every constituent
  minute is present (partial windows are counted, not invented).
- Duplicate timestamps are counted and ignored; out-of-order (older-bucket)
  observations are counted and ignored, so the newest exchange data always
  wins.
- Candle volume derives from cumulative volume_today deltas where supplied;
  instruments without volume (the index) keep volume None/unavailable.
- Everything stays in memory; there is no candle archive of any kind.
"""

from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

MINUTE = dt.timedelta(minutes=1)


@dataclass(frozen=True)
class Candle:
    instrument_key: str
    timeframe: str  # "1m", "5m", "15m"
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None
    complete: bool
    minutes_covered: int
    expected_minutes: int


@dataclass
class _FormingBucket:
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume_start: int | None
    volume_latest: int | None


@dataclass
class BuilderStats:
    observations: int = 0
    accepted: int = 0
    duplicates: int = 0
    out_of_order: int = 0
    out_of_session: int = 0
    invalid: int = 0
    completed_1m: int = 0
    gap_minutes: int = 0
    incomplete_derived_windows: int = 0


_DERIVED_TIMEFRAMES = {"5m": 5, "15m": 15}


def _floor_minute(moment: dt.datetime) -> dt.datetime:
    return moment.replace(second=0, microsecond=0)


class CandleBuilder:
    """Builds 1m candles for one instrument from ordered live observations."""

    def __init__(
        self,
        instrument_key: str,
        timezone_name: str = "Asia/Kolkata",
        session_open: str = "09:15",
        session_close: str = "15:30",
    ):
        self.instrument_key = instrument_key
        self._zone = ZoneInfo(timezone_name)
        self._open_minute = _parse_hhmm(session_open)
        self._close_minute = _parse_hhmm(session_close)
        self._forming: _FormingBucket | None = None
        self._completed: dict[dt.datetime, Candle] = {}
        self._gap_starts: list[dt.datetime] = []
        self._last_ts_ms: int | None = None
        self._last_volume: int | None = None
        self.stats = BuilderStats()

    # ---------------------------------------------------------------- public API
    def add_observation(
        self,
        exchange_ts_ms: int,
        ltp: float | None,
        volume_today: int | None = None,
    ) -> str:
        """Ingest one observation; returns the disposition for tests/logs."""
        self.stats.observations += 1
        if exchange_ts_ms is None or ltp is None or ltp <= 0:
            self.stats.invalid += 1
            return "invalid"
        if self._last_ts_ms is not None and exchange_ts_ms <= self._last_ts_ms:
            # Duplicate or regressed timestamp: newest data already stored.
            self.stats.duplicates += 1
            return "duplicate"

        moment = dt.datetime.fromtimestamp(exchange_ts_ms / 1000.0, tz=dt.timezone.utc)
        local = moment.astimezone(self._zone)
        if not self._in_session(local):
            self.stats.out_of_session += 1
            return "out_of_session"

        bucket_start = _floor_minute(local)
        volume_baseline = self._baseline_volume(volume_today)
        if volume_today is not None:
            self._last_volume = volume_today
        forming = self._forming
        if forming is None:
            self._forming = _FormingBucket(
                start=bucket_start,
                open=ltp,
                high=ltp,
                low=ltp,
                close=ltp,
                volume_start=volume_baseline,
                volume_latest=volume_today,
            )
            self.stats.accepted += 1
            self._last_ts_ms = exchange_ts_ms
            return "accepted"

        if bucket_start < forming.start:
            # Older-bucket update arriving after newer data: ignore.
            self.stats.out_of_order += 1
            return "out_of_order"
        if bucket_start == forming.start:
            forming.high = max(forming.high, ltp)
            forming.low = min(forming.low, ltp)
            forming.close = ltp
            if volume_today is not None:
                if (
                    forming.volume_latest is not None
                    and volume_today >= forming.volume_latest
                ):
                    forming.volume_latest = volume_today
                else:
                    # Cumulative counter reset or missing history: volume
                    # becomes unavailable for this candle rather than wrong.
                    forming.volume_start = None
                    forming.volume_latest = None
            self.stats.accepted += 1
            self._last_ts_ms = exchange_ts_ms
            return "accepted"

        # Newer bucket: complete the forming candle, record any gap, reopen.
        self._close_forming()
        self._record_gap(prev_start=forming.start, next_start=bucket_start)
        self._forming = _FormingBucket(
            start=bucket_start,
            open=ltp,
            high=ltp,
            low=ltp,
            close=ltp,
            volume_start=volume_baseline,
            volume_latest=volume_today,
        )
        self.stats.accepted += 1
        self._last_ts_ms = exchange_ts_ms
        return "accepted"

    def _baseline_volume(self, volume_today: int | None) -> int | None:
        """Cumulative-volume reference for a bucket's traded volume.

        The baseline is the cumulative counter last seen before the bucket
        opened, so the bucket volume captures trades across the boundary.
        Without a prior reference (first observation of the session) the
        volume stays unavailable instead of being understated.
        """
        if volume_today is None:
            return None
        if self._last_volume is not None and self._last_volume <= volume_today:
            return self._last_volume
        return None

    def complete_as_of(self, exchange_now: dt.datetime) -> bool:
        """Close the forming candle if the exchange clock passed its end."""
        forming = self._forming
        if forming is None:
            return False
        local = exchange_now.astimezone(self._zone)
        if local >= forming.start + MINUTE:
            self._close_forming()
            return True
        return False

    def candles(
        self, timeframe: str = "1m", completed_only: bool = True
    ) -> list[Candle]:
        if timeframe == "1m":
            series = sorted(self._completed.values(), key=lambda c: c.start)
            if not completed_only and self._forming is not None:
                return series + [self.forming_candle()]
            return series
        if timeframe in _DERIVED_TIMEFRAMES:
            return self._derived(timeframe)
        raise ValueError(f"unsupported timeframe {timeframe!r}")

    def forming_candle(self) -> Candle | None:
        forming = self._forming
        if forming is None:
            return None
        volume = self._bucket_volume(forming)
        return Candle(
            instrument_key=self.instrument_key,
            timeframe="1m",
            start=forming.start,
            open=forming.open,
            high=forming.high,
            low=forming.low,
            close=forming.close,
            volume=volume,
            complete=False,
            minutes_covered=1,
            expected_minutes=1,
        )

    def completed_1m_count(self) -> int:
        return len(self._completed)

    def recent_gap_count(
        self, window_minutes: int, exchange_now: dt.datetime
    ) -> int:
        cutoff = _floor_minute(exchange_now.astimezone(self._zone)) - dt.timedelta(
            minutes=window_minutes
        )
        return sum(1 for start in self._gap_starts if start >= cutoff)

    def last_completed_start(self) -> dt.datetime | None:
        return max(self._completed) if self._completed else None

    def summary(self) -> dict[str, typing.Any]:
        return {
            "instrument_key": self.instrument_key,
            "completed_1m": self.stats.completed_1m,
            "forming": self._forming is not None,
            "gap_minutes": self.stats.gap_minutes,
            "incomplete_derived_windows": self.stats.incomplete_derived_windows,
            "duplicates": self.stats.duplicates,
            "out_of_order": self.stats.out_of_order,
            "out_of_session": self.stats.out_of_session,
            "invalid": self.stats.invalid,
        }

    # ---------------------------------------------------------------- internals
    def _bucket_volume(self, forming: _FormingBucket) -> int | None:
        if forming.volume_start is None or forming.volume_latest is None:
            return None
        delta = forming.volume_latest - forming.volume_start
        return delta if delta >= 0 else None

    def _close_forming(self) -> None:
        forming = self._forming
        if forming is None:
            return
        volume = self._bucket_volume(forming)
        self._completed[forming.start] = Candle(
            instrument_key=self.instrument_key,
            timeframe="1m",
            start=forming.start,
            open=forming.open,
            high=forming.high,
            low=forming.low,
            close=forming.close,
            volume=volume,
            complete=True,
            minutes_covered=1,
            expected_minutes=1,
        )
        self.stats.completed_1m += 1
        self._forming = None

    def _record_gap(self, prev_start: dt.datetime, next_start: dt.datetime) -> None:
        """Count missing in-session minutes between consecutive buckets.

        Minutes outside the configured session (overnight, pre-open, close)
        are not treated as data gaps.
        """
        expected_next = prev_start + MINUTE
        while expected_next < next_start:
            if self._in_session(expected_next):
                self._gap_starts.append(expected_next)
                self.stats.gap_minutes += 1
            expected_next += MINUTE

    def _in_session(self, local: dt.datetime) -> bool:
        minute_of_day = local.hour * 60 + local.minute
        return self._open_minute <= minute_of_day < self._close_minute

    def _derived(self, timeframe: str) -> list[Candle]:
        minutes = _DERIVED_TIMEFRAMES[timeframe]
        result: list[Candle] = []
        ordered = sorted(self._completed.values(), key=lambda c: c.start)
        index = 0
        while index < len(ordered):
            window_start = _floor_to_window(ordered[index].start, minutes)
            window_end = window_start + dt.timedelta(minutes=minutes)
            members = [
                candle
                for candle in ordered[index:]
                if window_start <= candle.start < window_end
            ]
            expected = {
                window_start + dt.timedelta(minutes=step)
                for step in range(minutes)
            }
            covered = {candle.start for candle in members}
            if expected <= covered:
                result.append(
                    Candle(
                        instrument_key=self.instrument_key,
                        timeframe=timeframe,
                        start=window_start,
                        open=members[0].open,
                        high=max(c.high for c in members),
                        low=min(c.low for c in members),
                        close=members[-1].close,
                        volume=_sum_volume(members),
                        complete=True,
                        minutes_covered=minutes,
                        expected_minutes=minutes,
                    )
                )
                index += len(members)
            else:
                self.stats.incomplete_derived_windows += 1
                index += len(members) if members else 1
        return result


def _sum_volume(members: list[Candle]) -> int | None:
    if any(c.volume is None for c in members):
        return None
    return sum(int(c.volume) for c in members)  # type: ignore[arg-type]


def _floor_to_window(start: dt.datetime, minutes: int) -> dt.datetime:
    floored = _floor_minute(start)
    offset = (floored.minute % minutes) * MINUTE
    return floored - offset


def _parse_hhmm(value: str) -> int:
    parts = value.split(":")
    return int(parts[0]) * 60 + int(parts[1])
