"""Active-opportunity monitoring (Phase 11).

PRICE SOURCE (single, consistent): the selected contract's LTP (last traded
price) from the shared Upstox market-data feed. Bid/ask are NOT used for
triggers: they can be missing or wide, and LTP is the one field the feed
supplies consistently for every contract. Outcome messages label the value
"Observed Premium ... (LTP)". An LTP trigger does not guarantee that the
position could be exited at that price; the alert says execution is manual.

Trigger rules (option premium only, never NIFTY spot):
- LTP >= target_price -> TARGET_HIT; LTP <= stop_loss_price -> STOP_LOSS_HIT.
- The recorded observed premium is the first observed LTP that met the
  condition, never the threshold itself (gaps are recorded as observed).
- An observation counts only if it is (a) timestamped by the exchange AFTER
  the alert was generated, (b) not older than the maximum price age, and
  (c) received recently from a connected feed while the F&O segment is open.
  Stale data never triggers anything.
- A disconnected feed or closed segment PAUSES monitoring; no status changes.
- If supplied interval extremes show both levels crossed and the order
  cannot be established, the outcome becomes MANUAL_REVIEW instead of a
  guess. (The LTP stream carries no interval extremes, so at runtime this
  path is exercised only if a future price source provides them.)
- At the configured end-of-day cutoff (or on the next start for earlier
  dates) remaining ACTIVE opportunities become CLOSED_BY_TIME.

Exactly-once: finalization is a conditional database update performed with
the outcome notification row in one transaction, so repeated ticks, the
periodic sweep and restarts cannot update an opportunity or notify twice.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import math
import threading
import typing
from zoneinfo import ZoneInfo

from data.operational_store import (
    OPPORTUNITY_CLOSED_BY_TIME,
    OPPORTUNITY_MANUAL_REVIEW,
    OPPORTUNITY_STOP_LOSS_HIT,
    OPPORTUNITY_TARGET_HIT,
    OUTCOME_METRIC_COLUMNS,
    OperationalStore,
    validate_metrics,
)
from notifications.message_formatter import OutcomeView, PlaceholderError, format_outcome
from signals.entry_metrics import build_outcome_metrics

logger = logging.getLogger("nifty-signal-engine.monitor")

PRICE_SOURCE = "LTP"
SEGMENT_OPEN = "NORMAL_OPEN"


@dataclasses.dataclass(frozen=True)
class MonitorSettings:
    close_time: str = "15:30"
    max_price_age_seconds: float = 30.0
    max_quote_age_seconds: float = 15.0
    timezone: str = "Asia/Kolkata"
    underlying: str = "NIFTY"  # label for outcome messages

    def validate(self) -> None:
        if self.max_price_age_seconds <= 0 or self.max_quote_age_seconds <= 0:
            raise ValueError("price and quote age limits must be positive")
        hours, minutes = self.close_time.split(":")
        if not (0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59):
            raise ValueError("close_time must be HH:MM")


def monitor_settings_from_config(config: typing.Any) -> MonitorSettings:
    settings = MonitorSettings(
        close_time=str(config.opportunity.close_time),
        max_price_age_seconds=float(config.opportunity.max_price_age_seconds),
        max_quote_age_seconds=float(config.feed.stale_after_seconds),
        timezone=str(config.trading.timezone),
        underlying=str(config.monitoring.display_name),
    )
    settings.validate()
    return settings


@dataclasses.dataclass(frozen=True)
class PriceObservation:
    instrument_key: str
    ltp: float | None
    exchange_ts_ms: int | None
    receive_age_seconds: float | None
    interval_high: float | None = None
    interval_low: float | None = None


def classify_price(
    target: float, stop_loss: float, observation: PriceObservation
) -> str | None:
    """Return the outcome status for an observation, or None if neither hit."""
    high, low = observation.interval_high, observation.interval_low
    if high is not None and low is not None and high >= target and low <= stop_loss:
        return OPPORTUNITY_MANUAL_REVIEW
    ltp = observation.ltp
    if ltp is None:
        return None
    if ltp >= target:
        return OPPORTUNITY_TARGET_HIT
    if ltp <= stop_loss:
        return OPPORTUNITY_STOP_LOSS_HIT
    return None


def observation_is_usable(
    opportunity: typing.Mapping[str, typing.Any],
    observation: PriceObservation,
    now: dt.datetime,
    settings: MonitorSettings,
) -> tuple[bool, str]:
    if observation.ltp is None or not math.isfinite(observation.ltp) or observation.ltp <= 0:
        return False, "no usable LTP"
    if observation.exchange_ts_ms is None:
        return False, "no exchange timestamp"
    zone = ZoneInfo(settings.timezone)
    exchange_time = dt.datetime.fromtimestamp(observation.exchange_ts_ms / 1000.0, tz=zone)
    signal_time = dt.datetime.fromisoformat(opportunity["signal_timestamp"])
    if exchange_time <= signal_time:
        return False, "observation is not after the alert"
    age = (now - exchange_time).total_seconds()
    if age > settings.max_price_age_seconds:
        return False, f"stale price ({age:.0f}s old)"
    if age < -5.0:
        return False, "exchange timestamp is in the future"
    if observation.receive_age_seconds is None or (
        observation.receive_age_seconds > settings.max_quote_age_seconds
    ):
        return False, "quote not recently received"
    return True, "usable"


class OpportunityMonitor:
    def __init__(
        self,
        store: OperationalStore,
        settings: MonitorSettings,
        clock: typing.Callable[[], dt.datetime],
        segment_provider: typing.Callable[[], str | None] | None = None,
        outcome_context: typing.Callable[
            [typing.Mapping[str, typing.Any], dt.datetime], typing.Mapping[str, typing.Any]
        ] | None = None,
    ):
        settings.validate()
        self._store = store
        self._settings = settings
        self._clock = clock
        self._segment_provider = segment_provider
        # Analysis-only: returns {"underlying_price": ..., "five_minute_regime": ...}
        # for the moment an outcome is recorded. Never affects the outcome.
        self._outcome_context = outcome_context
        self._lock = threading.RLock()
        self._active: dict[str, list[dict[str, typing.Any]]] = {}
        self._finalized: set[str] = set()
        self._paused_logged = False
        self.stats = {
            "observations_evaluated": 0,
            "observations_ignored": 0,
            "finalized": 0,
            "errors": 0,
            "metrics_errors": 0,
        }

    # -------------------------------------------------------------- state
    def refresh(self) -> int:
        """Reload ACTIVE opportunities from the store (restart recovery too)."""
        rows = self._store.active_opportunities()
        grouped: dict[str, list[dict[str, typing.Any]]] = {}
        with self._lock:
            for row in rows:
                if row["opportunity_id"] in self._finalized:
                    continue
                grouped.setdefault(row["instrument_key"], []).append(row)
            self._active = grouped
            return sum(len(v) for v in grouped.values())

    def active_instrument_keys(self) -> set[str]:
        with self._lock:
            return set(self._active)

    def active_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._active.values())

    def _segment_open(self) -> bool:
        if self._segment_provider is None:
            return True
        return self._segment_provider() == SEGMENT_OPEN

    # ----------------------------------------------------------- tick path
    def on_quote(self, instrument_key: str, fields: typing.Mapping[str, typing.Any]) -> None:
        """Collector observer: evaluate accepted ticks for monitored contracts."""
        try:
            with self._lock:
                opportunities = list(self._active.get(instrument_key, ()))
            if not opportunities or "ltp" not in fields:
                return
            if not self._segment_open():
                return  # paused: segment not open
            observation = PriceObservation(
                instrument_key=instrument_key,
                ltp=fields.get("ltp"),
                exchange_ts_ms=fields.get("exchange_ts_ms"),
                receive_age_seconds=0.0,
            )
            now = self._clock()
            for opportunity in opportunities:
                self._evaluate(opportunity, observation, now)
        except Exception:
            self.stats["errors"] += 1
            logger.exception("Opportunity monitor failed on a quote update")

    # ----------------------------------------------------------- sweep path
    def sweep(
        self,
        now: dt.datetime,
        feed_connected: bool,
        quote_lookup: typing.Callable[[str], typing.Any],
        age_lookup: typing.Callable[[str], float | None],
    ) -> dict[str, typing.Any]:
        """Periodic pass: time-based closure, then evaluate the latest quotes."""
        self.refresh()
        summary = {"active": self.active_count(), "paused": False, "closed_by_time": 0}
        paused = (not feed_connected) or (not self._segment_open())
        summary["paused"] = paused
        if paused and self.active_count() and not self._paused_logged:
            logger.warning(
                "Opportunity monitoring paused (feed connected=%s, segment open=%s); "
                "statuses unchanged", feed_connected, self._segment_open(),
            )
            self._paused_logged = True
        if not paused:
            self._paused_logged = False

        zone = ZoneInfo(self._settings.timezone)
        close_clock = dt.time.fromisoformat(self._settings.close_time)
        with self._lock:
            snapshot = [row for rows in self._active.values() for row in rows]
        for opportunity in snapshot:
            try:
                trading_date = dt.date.fromisoformat(opportunity["trading_date"])
                close_at = dt.datetime.combine(trading_date, close_clock, tzinfo=zone)
                quote = None if paused else quote_lookup(opportunity["instrument_key"])
                observation = None
                if quote is not None:
                    observation = PriceObservation(
                        instrument_key=opportunity["instrument_key"],
                        ltp=getattr(quote, "ltp", None),
                        exchange_ts_ms=getattr(quote, "exchange_ts_ms", None),
                        receive_age_seconds=age_lookup(opportunity["instrument_key"]),
                    )
                if now >= close_at:
                    observed = None
                    if observation is not None:
                        usable, _ = observation_is_usable(
                            opportunity, observation, now, self._settings
                        )
                        observed = observation.ltp if usable else None
                    if self._finalize(
                        opportunity, OPPORTUNITY_CLOSED_BY_TIME, close_at, observed,
                        f"closed at the {self._settings.close_time} end-of-day cutoff "
                        "without reaching target or stop-loss", None,
                    ):
                        summary["closed_by_time"] += 1
                elif observation is not None:
                    self._evaluate(opportunity, observation, now)
            except Exception:
                self.stats["errors"] += 1
                logger.exception("Opportunity sweep failed for %s", opportunity.get("opportunity_id"))
        return summary

    # ------------------------------------------------------------- internals
    def _evaluate(
        self,
        opportunity: typing.Mapping[str, typing.Any],
        observation: PriceObservation,
        now: dt.datetime,
    ) -> None:
        with self._lock:
            if opportunity["opportunity_id"] in self._finalized:
                return
        usable, reason = observation_is_usable(opportunity, observation, now, self._settings)
        if not usable:
            self.stats["observations_ignored"] += 1
            return
        self.stats["observations_evaluated"] += 1
        status = classify_price(
            opportunity["target_price"], opportunity["stop_loss_price"], observation
        )
        if status is None:
            return
        zone = ZoneInfo(self._settings.timezone)
        exchange_time = dt.datetime.fromtimestamp(
            observation.exchange_ts_ms / 1000.0, tz=zone  # type: ignore[operator]
        )
        message: str | None = None
        if status == OPPORTUNITY_MANUAL_REVIEW:
            detail = (
                "both target and stop-loss were crossed between observations and "
                f"the sequence cannot be established; first observed {PRICE_SOURCE} "
                f"{observation.ltp}"
            )
        else:
            detail = (
                f"{status} at first observed {PRICE_SOURCE} {observation.ltp} "
                f"(exchange time {exchange_time.isoformat()}; detected "
                f"{now.isoformat()})"
            )
            level = (
                opportunity["target_price"]
                if status == OPPORTUNITY_TARGET_HIT
                else opportunity["stop_loss_price"]
            )
            try:
                message = format_outcome(
                    OutcomeView(
                        opportunity_id=opportunity["opportunity_id"],
                        status=status,
                        trading_symbol=opportunity["trading_symbol"],
                        entry_reference=opportunity["entry_reference"],
                        level=level,
                        observed_premium=float(observation.ltp),  # type: ignore[arg-type]
                        outcome_at=exchange_time,
                        underlying=self._settings.underlying,
                    )
                )
            except PlaceholderError:
                logger.exception(
                    "Outcome message for %s failed validation; outcome is recorded "
                    "without a notification", opportunity["opportunity_id"],
                )
        self._finalize(opportunity, status, exchange_time, observation.ltp, detail, message)

    def _outcome_metrics(
        self, opportunity: typing.Mapping[str, typing.Any], outcome_at: dt.datetime
    ) -> dict[str, typing.Any] | None:
        """Outcome instrumentation; any failure yields None (stored as NULL)."""
        try:
            context = (
                dict(self._outcome_context(opportunity, outcome_at) or {})
                if self._outcome_context is not None else {}
            )
            entry = self._store.get_opportunity_metrics(opportunity["opportunity_id"]) or {}
            metrics = build_outcome_metrics(
                signal_at=dt.datetime.fromisoformat(opportunity["signal_timestamp"]),
                outcome_at=outcome_at,
                buy_direction=opportunity["direction"],
                breakout_reference=entry.get("breakout_reference"),
                underlying_price=context.get("underlying_price"),
                five_minute_regime=context.get("five_minute_regime"),
            )
            # Validate here so a bad metric can never make the finalize fail.
            return validate_metrics(metrics, OUTCOME_METRIC_COLUMNS)
        except Exception:
            self.stats["metrics_errors"] += 1
            logger.exception(
                "Outcome metrics for %s could not be computed; stored as NULL",
                opportunity.get("opportunity_id"),
            )
            return None

    def _finalize(
        self,
        opportunity: typing.Mapping[str, typing.Any],
        status: str,
        outcome_at: dt.datetime,
        observed_premium: float | None,
        detail: str,
        message: str | None,
    ) -> bool:
        opportunity_id = opportunity["opportunity_id"]
        with self._lock:
            if opportunity_id in self._finalized:
                return False
            self._finalized.add(opportunity_id)  # claim before touching the store
        metrics = self._outcome_metrics(opportunity, outcome_at)
        try:
            changed = self._store.finalize_opportunity(
                opportunity_id, status, outcome_at, observed_premium, detail, message,
                outcome_metrics=metrics,
            )
        except Exception:
            with self._lock:
                self._finalized.discard(opportunity_id)  # allow a later retry
            raise
        with self._lock:
            rows = self._active.get(opportunity["instrument_key"], [])
            self._active[opportunity["instrument_key"]] = [
                r for r in rows if r["opportunity_id"] != opportunity_id
            ]
            if not self._active[opportunity["instrument_key"]]:
                del self._active[opportunity["instrument_key"]]
        if changed:
            self.stats["finalized"] += 1
            level = logger.error if status == OPPORTUNITY_MANUAL_REVIEW else logger.warning
            level(
                "Opportunity %s %s: %s", opportunity_id, status, detail,
            )
        return changed
