"""Engine and market lifecycle notices (plain text, validated, queued).

Four notices, all delivered through the persisted notification queue (so they
get the same retry, dedup and restart-recovery behaviour as signals):
- ENGINE STARTED   once the first market status is known (or after 30 s)
- ENGINE STOPPED   on shutdown, feed failure or startup failure
- MARKET OPEN      F&O status moved into NORMAL_OPEN while the engine ran
- MARKET CLOSED    F&O status moved out of NORMAL_OPEN while the engine ran

Rules:
- Market notices fire only on an OBSERVED transition between two known
  statuses. The first status seen after a start is a baseline and never an
  event, so restarts do not repeat "market closed".
- Idempotency keys embed the event time (minute precision; hour precision for
  failure-type stops, so a crash loop cannot flood the chat).
- Messages never claim an order, fill or trade and carry no placeholders.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import typing

from notifications.message_formatter import assert_message_safe, format_timestamp

SEGMENT_OPEN = "NORMAL_OPEN"

STOP_SHUTDOWN = "shutdown"
STOP_FEED = "feed_stopped"
STOP_STARTUP_FAILED = "startup_failed"
STOP_UNEXPECTED = "unexpected_error"
HOURLY_STOP_KINDS = (STOP_FEED, STOP_STARTUP_FAILED, STOP_UNEXPECTED)

_STATUS_LABELS = {
    "NORMAL_OPEN": "OPEN",
    "NORMAL_CLOSE": "CLOSED",
    "PRE_OPEN_START": "PRE-OPEN",
    "PRE_OPEN_END": "PRE-OPEN",
    "CLOSING_START": "CLOSING",
    "CLOSING_END": "CLOSED",
}


def market_label(status: str | None) -> str:
    if status is None:
        return "unknown (no status received yet)"
    return _STATUS_LABELS.get(status, status)


# ------------------------------------------------------------ transitions
@dataclasses.dataclass(frozen=True)
class MarketTransition:
    event: str  # "OPEN" or "CLOSED"
    previous_status: str
    status: str
    at: dt.datetime


class MarketStateWatcher:
    """Turns successive market statuses into OPEN / CLOSED events."""

    def __init__(self) -> None:
        self._last: str | None = None

    @property
    def last_status(self) -> str | None:
        return self._last

    def observe(self, status: str | None, at: dt.datetime) -> MarketTransition | None:
        if status is None:
            return None  # nothing known yet; keep the previous baseline
        previous, self._last = self._last, status
        if previous is None or previous == status:
            return None  # first observation is a baseline, not an event
        if status == SEGMENT_OPEN:
            return MarketTransition("OPEN", previous, status, at)
        if previous == SEGMENT_OPEN:
            return MarketTransition("CLOSED", previous, status, at)
        return None  # e.g. pre-open -> pre-open end: not a market open/close


# --------------------------------------------------------------- messages
@dataclasses.dataclass(frozen=True)
class StartedView:
    at: dt.datetime
    segment: str
    market_status: str | None
    feed_state: str
    trades_today: int
    max_daily_trades: int
    resumed_opportunities: int
    warmup_minutes: int
    previous_run_unclean: bool
    underlying: str = "NIFTY"


def format_engine_started(view: StartedView) -> str:
    lines = [
        f"{view.underlying} SIGNAL ENGINE",
        "",
        "STATUS: ENGINE STARTED",
        f"Time: {format_timestamp(view.at)}",
        "Mode: alert-only. Manual execution only; no orders are ever placed.",
        f"Market ({view.segment}): {market_label(view.market_status)}",
        f"Market data feed: {view.feed_state}",
        f"Signals today: {view.trades_today}/{view.max_daily_trades}",
        f"Active opportunities resumed: {view.resumed_opportunities}",
        f"Signals need about {view.warmup_minutes} minutes of live data after a start.",
    ]
    if view.previous_run_unclean:
        lines += [
            "",
            "NOTE: the previous run did not stop cleanly (crash, kill or power "
            "loss). Check the logs.",
        ]
    return assert_message_safe("\n".join(lines))


@dataclasses.dataclass(frozen=True)
class StoppedView:
    at: dt.datetime
    kind: str
    detail: str
    trades_today: int
    max_daily_trades: int
    active_opportunities: int
    underlying: str = "NIFTY"


_STOP_TEXT = {
    STOP_SHUTDOWN: "Shutdown requested (stop signal, for example docker stop or restart).",
    STOP_FEED: "Market-data feed stopped after repeated reconnect failures.",
    STOP_STARTUP_FAILED: "Startup failed.",
    STOP_UNEXPECTED: "Stopped by an unexpected error.",
}


def format_engine_stopped(view: StoppedView) -> str:
    reason = _STOP_TEXT.get(view.kind, "Stopped.")
    lines = [
        f"{view.underlying} SIGNAL ENGINE",
        "",
        "STATUS: ENGINE STOPPED",
        f"Time: {format_timestamp(view.at)}",
        f"Reason: {reason}",
    ]
    if view.detail:
        lines.append(f"Detail: {view.detail}")
    lines += [
        f"Signals today: {view.trades_today}/{view.max_daily_trades}",
        f"Active opportunities: {view.active_opportunities} "
        "(monitoring is paused; it resumes when the engine starts again)",
        "",
        "No new signals or target/stop-loss alerts until the engine runs again.",
    ]
    return assert_message_safe("\n".join(lines))


@dataclasses.dataclass(frozen=True)
class MarketView:
    transition: MarketTransition
    segment: str
    trades_today: int
    max_daily_trades: int
    active_opportunities: int
    opportunity_close_time: str
    underlying: str = "NIFTY"


def format_market_event(view: MarketView) -> str:
    transition = view.transition
    if transition.event == "OPEN":
        title = "MARKET OPEN"
        footer = (
            "The engine only signals once its data checks pass; it needs live "
            "candles first."
        )
    else:
        title = "MARKET CLOSED"
        footer = (
            "No new signals. Active opportunities are closed by time at "
            f"{view.opportunity_close_time} if neither level is hit."
        )
    lines = [
        f"{view.underlying} SIGNAL ENGINE",
        "",
        title,
        f"Segment: {view.segment}",
        f"Status: {transition.previous_status} -> {transition.status}",
        f"Time: {format_timestamp(transition.at)}",
        f"Signals today: {view.trades_today}/{view.max_daily_trades}",
        f"Active opportunities: {view.active_opportunities}",
        "",
        footer,
    ]
    return assert_message_safe("\n".join(lines))


# ------------------------------------------------------- keys and queueing
def started_key(at: dt.datetime) -> str:
    # Unique per start: a quick restart must still announce itself.
    return f"system:started:{at:%Y%m%d%H%M%S%f}"


def stopped_key(kind: str, at: dt.datetime) -> str:
    # Failure-type stops are deduplicated per hour so a crash loop cannot
    # flood the chat; a requested shutdown is always unique.
    stamp = f"{at:%Y%m%d%H}" if kind in HOURLY_STOP_KINDS else f"{at:%Y%m%d%H%M%S%f}"
    return f"system:stopped:{kind}:{stamp}"


def market_key(event: str, at: dt.datetime) -> str:
    return f"system:market_{event.lower()}:{at:%Y%m%d%H%M}"


def queue_notice(store: typing.Any, key: str, text: str, at: dt.datetime) -> bool:
    """Queue a validated notice; returns False if the key already exists."""
    return bool(store.enqueue_system_notice(key, assert_message_safe(text), at))
