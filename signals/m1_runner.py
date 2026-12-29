"""Live glue between the pure M1-CONF engine and the infrastructure.

Owns three things the strategy module deliberately does not:

1. The candle series. Indicators need >= 5 prior sessions (owner decision D9), but
   the live candle builder only holds what the feed produced since this process
   started. At startup the NIFTY 1-minute history (previous sessions plus today's
   completed candles) is fetched through `data.history.fetch_seed_candles`. The
   evaluated series is history merged with live candles, and an exchange-fetched
   candle always wins over a feed-built one for the same minute: the first live
   candle after a start or a reconnect is built from partial ticks.

2. Safe evaluation. Today's candles must be gap-free from the session open, and the
   candle of the startup minute must come from the exchange, before anything is
   evaluated (M1-CONF counts candles, so a missing or partial minute would shift
   the session-bar count and the confirmation window). When that is not yet true
   the intraday history is re-fetched (throttled) and evaluation waits; candles are
   evaluated later in order, never skipped.

3. Persistence. Every engine step is written to SQLite atomically with the
   last-evaluated mark. On restart the armed setups, the cooldowns, the mark and any
   confirmed-but-undecided signals are restored, so no setup is lost, no window is
   reset or extended and no alert is repeated. The cooldown is started only by the
   store when an alert is recorded (owner decision P3); `note_alert` mirrors it in
   memory.

No broker orders, no Telegram, no strategy rules here.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import typing

from data.history import fetch_seed_candles, parse_candle_rows
from strategy.m1_conf import (
    FROZEN_SETTINGS,
    MINUTE,
    CandleView,
    M1Engine,
    M1Event,
    M1Setup,
    M1Signal,
    M1State,
)

logger = logging.getLogger("nifty-signal-engine.m1")

HISTORY_LOOKBACK_DAYS = 14  # calendar days; at least 5 prior sessions even around holidays
HISTORY_RETRY_SECONDS = 300.0
INTRADAY_RETRY_SECONDS = 30.0

READY = "READY"
WAITING_HISTORY = "WAITING_HISTORY"
WAITING_SEAM = "WAITING_STARTUP_MINUTE"
WAITING_GAP = "WAITING_GAP"
HOLD_PENDING = "HOLD_PENDING_DECISION"
NO_SESSION = "NO_SESSION_CANDLES"


@dataclasses.dataclass(frozen=True)
class M1Candidate:
    """What the shared contract selector needs: id, direction and validity."""

    candidate_id: str
    direction: str
    expiry: dt.datetime  # last moment the alert may still be raised

    def is_expired_as_of(self, exchange_now: dt.datetime) -> bool:
        return exchange_now is not None and exchange_now > self.expiry


def candidate_for(signal: M1Signal, validity_seconds: float) -> M1Candidate:
    return M1Candidate(
        candidate_id=signal.signal_id,
        direction=signal.direction,
        expiry=signal.signal_time + dt.timedelta(seconds=validity_seconds),
    )


@dataclasses.dataclass
class M1Counters:
    evaluated_candles: int = 0
    armed: int = 0
    cancelled: int = 0
    expired: int = 0
    confirmed: int = 0


def _minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _parse(value: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if value else None


def setup_from_row(row: typing.Mapping[str, typing.Any]) -> M1Setup:
    return M1Setup(
        setup_id=row["setup_id"],
        direction=row["direction"],
        candle=CandleView(
            _parse(row["setup_start"]), float(row["setup_open"]), float(row["setup_high"]),
            float(row["setup_low"]), float(row["setup_close"]),
        ),
        ema20=float(row["ema20"]),
        atr=float(row["setup_atr"]),
        session_bar=int(row["session_bar"]),
    )


def signal_from_row(row: typing.Mapping[str, typing.Any]) -> M1Signal:
    return M1Signal(
        signal_id=row["setup_id"],
        direction=row["direction"],
        setup=setup_from_row(row),
        confirmation=CandleView(
            _parse(row["confirmation_start"]), float(row["confirmation_open"]),
            float(row["confirmation_high"]), float(row["confirmation_low"]),
            float(row["confirmation_close"]),
        ),
        atr=float(row["confirmation_atr"]),
        entry_reference=float(row["entry_reference"]),
        raw_stop=float(row["raw_stop"]),
        stop_level=float(row["stop_level"]),
        signal_time=_parse(row["signal_time"]),
    )


class M1Runner:
    def __init__(
        self,
        store: typing.Any,
        client: typing.Any,
        instrument_key: str,
        timezone_name: str,
        session_open: str,
        session_close: str,
        now: dt.datetime,
        engine: M1Engine | None = None,
    ):
        self.store = store
        self.client = client
        self.instrument_key = instrument_key
        self.timezone_name = timezone_name
        self.session_open = session_open
        self.session_close = session_close
        self.engine = engine or M1Engine(FROZEN_SETTINGS)
        self.counters = M1Counters()
        self.status = WAITING_HISTORY
        self.status_detail = "history not fetched yet"
        self._history: dict[dt.datetime, typing.Any] = {}
        self._last_history_attempt: dt.datetime | None = None
        self._last_intraday_attempt: dt.datetime | None = None
        self._startup_minute = now.replace(second=0, microsecond=0)
        restored = store.m1_restart_state()
        self.state = M1State(
            armed={row["direction"]: setup_from_row(row) for row in restored["armed"]},
            last_signal_start={d: _parse(t) for d, t in restored["cooldowns"].items()},
            last_evaluated=_parse(restored["last_evaluated"]),
        )
        self._restored_pending = [signal_from_row(row) for row in restored["pending"]]
        logger.info(
            "M1 state restored: armed=%s cooldowns=%s last_evaluated=%s pending_decisions=%d",
            sorted(self.state.armed), {d: t.isoformat() for d, t in self.state.last_signal_start.items()},
            self.state.last_evaluated.isoformat() if self.state.last_evaluated else None,
            len(self._restored_pending),
        )

    # -------------------------------------------------------------- public API
    def restored_pending(self) -> list[M1Signal]:
        """Confirmed signals that were awaiting their alert decision at shutdown."""
        out, self._restored_pending = self._restored_pending, []
        return out

    def load_history(self, now: dt.datetime) -> bool:
        """Fetch previous sessions plus today's completed candles; True if usable."""
        self._last_history_attempt = now
        try:
            seed = fetch_seed_candles(
                self.client, self.instrument_key, 1, now, self.timezone_name,
                self.session_open, self.session_close, lookback_days=HISTORY_LOOKBACK_DAYS,
            )
        except Exception as exc:  # noqa: BLE001 - never let history break the loop
            logger.error("M1 history fetch failed: %s: %s", type(exc).__name__, exc)
            self.status_detail = f"history fetch failed ({type(exc).__name__})"
            return False
        if not seed.ok:
            logger.error("M1 history unavailable: %s", seed.detail)
            self.status_detail = seed.detail
            return False
        for candle in seed.candles:
            self._history[candle.start] = candle
        prior = len({c.start.date() for c in seed.candles if c.start.date() < now.date()})
        level = logging.INFO if prior >= self.engine.settings.warmup_sessions else logging.WARNING
        logger.log(
            level, "M1 history loaded: %s; prior sessions %d (warm-up needs %d)",
            seed.detail, prior, self.engine.settings.warmup_sessions,
        )
        return True

    def refresh_intraday(self, now: dt.datetime) -> int:
        """Re-fetch today's completed candles only; returns how many were merged."""
        self._last_intraday_attempt = now
        try:
            rows = self.client.get_intraday_candles(self.instrument_key, 1)
        except Exception as exc:  # noqa: BLE001
            logger.warning("M1 intraday refresh failed: %s: %s", type(exc).__name__, exc)
            return 0
        candles, _ = parse_candle_rows(
            rows, self.instrument_key, 1, self.timezone_name, self.session_open,
            self.session_close, now,
        )
        for candle in candles:
            self._history[candle.start] = candle
        return len(candles)

    def note_alert(self, signal: M1Signal) -> None:
        """The alert was recorded (the store already started the cooldown in the
        same transaction); mirror it in memory."""
        self.state = self.state.with_alert(signal.direction, signal.confirmation.start)

    def series(self, live: typing.Sequence[typing.Any]) -> list[typing.Any]:
        merged = {c.start: c for c in live if getattr(c, "complete", True)}
        merged.update(self._history)  # exchange candles win over feed-built ones
        return [merged[start] for start in sorted(merged)]

    def poll(
        self, live: typing.Sequence[typing.Any], now: dt.datetime, hold: bool = False,
    ) -> list[M1Signal]:
        """Evaluate newly completed candles; returns new confirmed signals.

        `hold=True` while an earlier signal still awaits its alert decision: nothing
        later is evaluated until that decision (and with it the cooldown) is known.
        """
        if hold:
            return self._set(HOLD_PENDING, "earlier signal awaiting its alert decision")
        if not self._history:
            if self._due(self._last_history_attempt, now, HISTORY_RETRY_SECONDS):
                self.load_history(now)
            if not self._history:
                return self._set(WAITING_HISTORY, self.status_detail)
        series = self.series(live)
        today = [c for c in series if c.start.date() == now.date()]
        problem = self._session_problem(today, now)
        if problem is not None:
            kind, detail = problem
            if self._due(self._last_intraday_attempt, now, INTRADAY_RETRY_SECONDS):
                self.refresh_intraday(now)
                series = self.series(live)
                today = [c for c in series if c.start.date() == now.date()]
                problem = self._session_problem(today, now)
            if problem is not None:
                kind, detail = problem
                return self._set(kind, detail)
        if not today:
            return self._set(NO_SESSION, "no completed candle in today's session yet")
        if self.state.last_evaluated is None or self.state.last_evaluated.date() < now.date():
            # First run on this database, or the first poll of a new day: evaluate every
            # completed candle of today's session, in order, from the open.
            before = [c.start for c in series if c.start < today[0].start]
            floor = before[-1] if before else today[0].start - MINUTE
            if self.state.last_evaluated is None or self.state.last_evaluated < floor:
                self.state = dataclasses.replace(self.state, last_evaluated=floor)
        self._set(READY, f"{len(today)} session candles, latest {today[-1].start:%H:%M}")
        previous = self.state.last_evaluated
        if previous is not None and series[-1].start <= previous:
            return []
        events, new_state = self.engine.advance(series, self.state, stop_after_signal=True)
        if new_state.last_evaluated == previous and not events:
            return []
        self.store.apply_m1_events(events, new_state.last_evaluated, now)
        self.counters.evaluated_candles += sum(
            1 for c in series if previous is None or previous < c.start <= new_state.last_evaluated
        )
        self.state = new_state
        return self._account(events)

    # -------------------------------------------------------------- internals
    def _account(self, events: typing.Sequence[M1Event]) -> list[M1Signal]:
        signals: list[M1Signal] = []
        for event in events:
            name = event.kind.lower()
            setattr(self.counters, name, getattr(self.counters, name) + 1)
            logger.info(
                "M1_%s %s %s at %s: %s", event.kind, event.setup.setup_id,
                event.setup.direction, event.candle_start.strftime("%H:%M"), event.reason,
            )
            if event.signal is not None:
                signals.append(event.signal)
        return signals

    def _session_problem(
        self, today: typing.Sequence[typing.Any], now: dt.datetime,
    ) -> tuple[str, str] | None:
        open_minute = _minutes(self.session_open)
        session_start = now.replace(
            hour=open_minute // 60, minute=open_minute % 60, second=0, microsecond=0,
        )
        if now < session_start + MINUTE:
            return None
        if not today:
            return None
        if today[0].start != session_start:
            return WAITING_GAP, f"today's first candle is {today[0].start:%H:%M}, not the {self.session_open} open"
        for left, right in zip(today, today[1:]):
            if right.start - left.start != MINUTE:
                return WAITING_GAP, f"missing candle(s) between {left.start:%H:%M} and {right.start:%H:%M}"
        seam = self._startup_minute
        if (
            seam.date() == now.date()
            and session_start <= seam
            and today[-1].start >= seam
            and seam not in self._history
        ):
            return WAITING_SEAM, f"startup-minute candle {seam:%H:%M} not yet available from the exchange"
        return None

    @staticmethod
    def _due(last: dt.datetime | None, now: dt.datetime, seconds: float) -> bool:
        return last is None or (now - last).total_seconds() >= seconds

    def _set(self, status: str, detail: str) -> list[M1Signal]:
        if status != self.status or (status != READY and detail != self.status_detail):
            level = logging.INFO if status in (READY, HOLD_PENDING, NO_SESSION) else logging.WARNING
            logger.log(level, "M1 evaluation %s: %s", status, detail)
        self.status, self.status_detail = status, detail
        return []
