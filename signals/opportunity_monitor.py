"""Active-opportunity monitoring (Phase 11, exit rules and excursions in v2).

EXIT RULES - one definition shared with the alert
-------------------------------------------------
An alert tells the user to exit when the underlying setup fails, and also
carries a target and stop-loss premium. The tracker follows ALL of them and
the FIRST one to fire ends the opportunity, recording which one (`exit_reason`):

  TARGET_PREMIUM           option exit price >= the target premium
  STOP_PREMIUM             option exit price <= the stop-loss premium
  UNDERLYING_INVALIDATION  the underlying traded through the invalidation level
                           (intrabar, on any fresh tick)
  UNDERLYING_CANDLE_CLOSE  a COMPLETED 1m candle (started after the alert minute)
                           closed back through the broken reference level
  CLOSED_BY_TIME           end-of-day cutoff

Underlying exits are recorded with the STOP_LOSS_HIT status (an adverse exit)
and the exit_reason column distinguishes them from a premium stop. Opportunities
recorded before these rules existed have no stored rules and use the premium
rules only, exactly as before.

PRICING BASIS
-------------
A long option is exited on the bid. The exit price is the BID when the feed
supplies a usable one, and the basis recorded with the outcome is "BID". When
no bid is available the tracker falls back to the LTP and records the basis as
"LTP_FALLBACK" instead of silently treating the last trade as executable. A
price counts only if it is (a) timestamped by the exchange AFTER the alert,
(b) not older than the maximum price age and (c) received recently while the
F&O segment is open. Stale data never triggers anything.

The recorded observed premium is the first observed exit price that met the
condition, never the threshold itself (gaps are recorded as observed).

EXCURSIONS (MAE / MFE)
----------------------
For every opportunity the tracker keeps, from the first usable observation after
the alert until the terminal outcome, the maximum favourable and adverse
excursion of (1) the underlying, in points in the trade direction measured from
the entry spot, and (2) the option exit price measured from the entry reference
(the ask), with the timestamp of each extreme. Values are positive magnitudes.
Both are measured on feed ticks, not candle extremes, and persisted (throttled)
so a restart resumes them.

Other guarantees
----------------
- A disconnected feed or closed segment PAUSES monitoring; no status changes.
- If supplied interval extremes show both levels crossed and the order
  cannot be established, the outcome becomes MANUAL_REVIEW instead of a guess.
- At the configured end-of-day cutoff (or on the next start for earlier
  dates) remaining ACTIVE opportunities become CLOSED_BY_TIME.
- Exactly-once: finalization is a conditional database update performed with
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
MINUTE = dt.timedelta(minutes=1)

BASIS_BID = "BID"
BASIS_LTP = "LTP"  # legacy basis label (no bid ever supplied)
BASIS_LTP_FALLBACK = "LTP_FALLBACK"
BASIS_UNAVAILABLE = "UNAVAILABLE"

EXIT_TARGET = "TARGET_PREMIUM"
EXIT_STOP = "STOP_PREMIUM"
EXIT_INVALIDATION = "UNDERLYING_INVALIDATION"
EXIT_CANDLE_CLOSE = "UNDERLYING_CANDLE_CLOSE"
EXIT_TIME = "CLOSED_BY_TIME"
EXIT_REVIEW = "MANUAL_REVIEW"

EXCURSION_PERSIST_SECONDS = 5.0


@dataclasses.dataclass(frozen=True)
class MonitorSettings:
    close_time: str = "15:30"
    max_price_age_seconds: float = 30.0
    max_quote_age_seconds: float = 15.0
    timezone: str = "Asia/Kolkata"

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
    bid: float | None = None

    @property
    def exit_price(self) -> float | None:
        """Executable exit price: the bid when usable, otherwise the LTP."""
        if _positive(self.bid):
            return float(self.bid)  # type: ignore[arg-type]
        return self.ltp

    @property
    def price_basis(self) -> str:
        if _positive(self.bid):
            return BASIS_BID
        return BASIS_LTP


def _positive(value: typing.Any) -> bool:
    try:
        return value is not None and math.isfinite(float(value)) and float(value) > 0
    except (TypeError, ValueError):
        return False


def classify_price(
    target: float, stop_loss: float, observation: PriceObservation
) -> str | None:
    """Return the outcome status for an observation, or None if neither hit."""
    high, low = observation.interval_high, observation.interval_low
    if high is not None and low is not None and high >= target and low <= stop_loss:
        return OPPORTUNITY_MANUAL_REVIEW
    price = observation.exit_price
    if price is None:
        return None
    if price >= target:
        return OPPORTUNITY_TARGET_HIT
    if price <= stop_loss:
        return OPPORTUNITY_STOP_LOSS_HIT
    return None


def observation_is_usable(
    opportunity: typing.Mapping[str, typing.Any],
    observation: PriceObservation,
    now: dt.datetime,
    settings: MonitorSettings,
) -> tuple[bool, str]:
    price = observation.exit_price
    if price is None or not math.isfinite(price) or price <= 0:
        return False, "no usable price"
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


@dataclasses.dataclass
class _Excursions:
    """Running MAE/MFE for one opportunity (positive magnitudes)."""

    entry_underlying: float | None
    entry_premium: float | None
    sign: float
    premium_basis: str | None = None
    underlying_mfe: float = 0.0
    underlying_mfe_at: str | None = None
    underlying_mae: float = 0.0
    underlying_mae_at: str | None = None
    premium_mfe: float = 0.0
    premium_mfe_at: str | None = None
    premium_mae: float = 0.0
    premium_mae_at: str | None = None
    observations: int = 0
    dirty: bool = False
    last_persist: float = 0.0

    def update_underlying(self, price: float, at: str) -> None:
        if self.entry_underlying is None:
            return
        move = self.sign * (price - self.entry_underlying)
        if move > self.underlying_mfe:
            self.underlying_mfe, self.underlying_mfe_at, self.dirty = move, at, True
        if -move > self.underlying_mae:
            self.underlying_mae, self.underlying_mae_at, self.dirty = -move, at, True
        self.observations += 1

    def update_premium(self, price: float, basis: str, at: str) -> None:
        if self.entry_premium is None:
            return
        if self.premium_basis not in (None, basis):
            basis = "MIXED"
        if basis != self.premium_basis:
            self.premium_basis, self.dirty = basis, True
        move = price - self.entry_premium
        if move > self.premium_mfe:
            self.premium_mfe, self.premium_mfe_at, self.dirty = move, at, True
        if -move > self.premium_mae:
            self.premium_mae, self.premium_mae_at, self.dirty = -move, at, True

    def as_columns(self) -> dict[str, typing.Any]:
        return {
            "premium_basis": self.premium_basis,
            "underlying_mfe": round(self.underlying_mfe, 4),
            "underlying_mfe_at": self.underlying_mfe_at,
            "underlying_mae": round(self.underlying_mae, 4),
            "underlying_mae_at": self.underlying_mae_at,
            "premium_mfe": round(self.premium_mfe, 4),
            "premium_mfe_at": self.premium_mfe_at,
            "premium_mae": round(self.premium_mae, 4),
            "premium_mae_at": self.premium_mae_at,
            "observations": self.observations,
        }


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
        underlying_key: str | None = None,
        quote_lookup: typing.Callable[[str], typing.Any] | None = None,
        age_lookup: typing.Callable[[str], float | None] | None = None,
        candles_provider: typing.Callable[[], typing.Sequence[typing.Any]] | None = None,
    ):
        settings.validate()
        self._store = store
        self._settings = settings
        self._clock = clock
        self._segment_provider = segment_provider
        # Analysis-only: returns {"underlying_price": ..., "five_minute_regime": ...}
        # for the moment an outcome is recorded. Never affects the outcome.
        self._outcome_context = outcome_context
        # Underlying exit rules need the index tick stream and completed 1m candles.
        self._underlying_key = underlying_key
        self._quote_lookup = quote_lookup
        self._age_lookup = age_lookup
        self._candles_provider = candles_provider
        self._lock = threading.RLock()
        self._active: dict[str, list[dict[str, typing.Any]]] = {}
        self._rules: dict[str, dict[str, typing.Any]] = {}
        self._excursions: dict[str, _Excursions] = {}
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
            live_ids = set()
            for row in rows:
                if row["opportunity_id"] in self._finalized:
                    continue
                grouped.setdefault(row["instrument_key"], []).append(row)
                live_ids.add(row["opportunity_id"])
                if row["opportunity_id"] not in self._rules:
                    self._load_rules(row)
            self._active = grouped
            for stale in set(self._rules) - live_ids:
                self._rules.pop(stale, None)
                self._excursions.pop(stale, None)
            return sum(len(v) for v in grouped.values())

    def _load_rules(self, row: typing.Mapping[str, typing.Any]) -> None:
        """Exit rules and excursion state from the store (None = legacy rules)."""
        opportunity_id = row["opportunity_id"]
        try:
            context = self._store.get_opportunity_context(opportunity_id) or {}
            saved = self._store.get_excursions(opportunity_id) or {}
        except Exception:
            self.stats["errors"] += 1
            logger.exception("Could not load exit rules for %s", opportunity_id)
            context, saved = {}, {}
        bullish = row["direction"] == "BUY_CE"
        self._rules[opportunity_id] = {
            "invalidation": context.get("exit_invalidation_level"),
            "reference": context.get("exit_reference_level"),
            "bullish": bullish,
        }
        entry_underlying = saved.get("entry_underlying") or context.get("entry_spot")
        state = _Excursions(
            entry_underlying=entry_underlying,
            entry_premium=saved.get("entry_premium") or row["entry_reference"],
            sign=1.0 if bullish else -1.0,
            premium_basis=saved.get("premium_basis"),
            underlying_mfe=saved.get("underlying_mfe") or 0.0,
            underlying_mfe_at=saved.get("underlying_mfe_at"),
            underlying_mae=saved.get("underlying_mae") or 0.0,
            underlying_mae_at=saved.get("underlying_mae_at"),
            premium_mfe=saved.get("premium_mfe") or 0.0,
            premium_mfe_at=saved.get("premium_mfe_at"),
            premium_mae=saved.get("premium_mae") or 0.0,
            premium_mae_at=saved.get("premium_mae_at"),
            observations=int(saved.get("observations") or 0),
        )
        self._excursions[opportunity_id] = state

    def active_instrument_keys(self) -> set[str]:
        with self._lock:
            return set(self._active)

    def active_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._active.values())

    def excursions_for(self, opportunity_id: str) -> dict[str, typing.Any] | None:
        with self._lock:
            state = self._excursions.get(opportunity_id)
            return None if state is None else state.as_columns()

    def _segment_open(self) -> bool:
        if self._segment_provider is None:
            return True
        return self._segment_provider() == SEGMENT_OPEN

    # ----------------------------------------------------------- tick path
    def on_quote(self, instrument_key: str, fields: typing.Mapping[str, typing.Any]) -> None:
        """Collector observer: evaluate accepted ticks for monitored contracts."""
        try:
            if "ltp" not in fields and "bid_price" not in fields:
                return
            if not self._segment_open():
                return  # paused: segment not open
            now = self._clock()
            if instrument_key == self._underlying_key and "ltp" in fields:
                self._on_underlying_tick(fields, now)
                return
            with self._lock:
                opportunities = list(self._active.get(instrument_key, ()))
            if not opportunities or "ltp" not in fields:
                return
            observation = self._observation_from_tick(instrument_key, fields)
            for opportunity in opportunities:
                self._evaluate(opportunity, observation, now)
        except Exception:
            self.stats["errors"] += 1
            logger.exception("Opportunity monitor failed on a quote update")

    def _observation_from_tick(
        self, instrument_key: str, fields: typing.Mapping[str, typing.Any]
    ) -> PriceObservation:
        bid = fields.get("bid_price")
        if bid is None and self._quote_lookup is not None:
            bid = getattr(self._quote_lookup(instrument_key), "bid_price", None)
        return PriceObservation(
            instrument_key=instrument_key,
            ltp=fields.get("ltp"),
            exchange_ts_ms=fields.get("exchange_ts_ms"),
            receive_age_seconds=0.0,
            bid=bid,
        )

    def _on_underlying_tick(
        self, fields: typing.Mapping[str, typing.Any], now: dt.datetime
    ) -> None:
        price = fields.get("ltp")
        ts_ms = fields.get("exchange_ts_ms")
        if not _positive(price) or ts_ms is None:
            return
        zone = ZoneInfo(self._settings.timezone)
        exchange_time = dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=zone)
        age = (now - exchange_time).total_seconds()
        if age > self._settings.max_price_age_seconds or age < -5.0:
            return
        with self._lock:
            snapshot = [row for rows in self._active.values() for row in rows]
        for opportunity in snapshot:
            if exchange_time <= dt.datetime.fromisoformat(opportunity["signal_timestamp"]):
                continue
            opportunity_id = opportunity["opportunity_id"]
            with self._lock:
                if opportunity_id in self._finalized:
                    continue
                state = self._excursions.get(opportunity_id)
                rules = self._rules.get(opportunity_id, {})
            if state is not None:
                state.update_underlying(float(price), exchange_time.isoformat())
                self._maybe_persist(opportunity_id, state, now)
            invalidation = rules.get("invalidation")
            if invalidation is None:
                continue
            breached = (
                float(price) <= float(invalidation) if rules.get("bullish")
                else float(price) >= float(invalidation)
            )
            if breached:
                self._exit_on_underlying(
                    opportunity, EXIT_INVALIDATION, exchange_time, now,
                    f"underlying traded through the invalidation level "
                    f"{float(invalidation):g} (spot {float(price):g})",
                    float(price),
                )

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
        candles = None
        if not paused and self._candles_provider is not None:
            try:
                candles = list(self._candles_provider())
            except Exception:
                self.stats["errors"] += 1
                logger.exception("Could not read completed candles for exit rules")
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
                        bid=getattr(quote, "bid_price", None),
                    )
                if now >= close_at:
                    observed, basis = None, None
                    if observation is not None:
                        usable, _ = observation_is_usable(
                            opportunity, observation, now, self._settings
                        )
                        if usable:
                            observed, basis = observation.exit_price, self._basis(observation)
                    if self._finalize(
                        opportunity, OPPORTUNITY_CLOSED_BY_TIME, close_at, observed,
                        f"closed at the {self._settings.close_time} end-of-day cutoff "
                        "without reaching target or stop-loss", None,
                        exit_reason=EXIT_TIME, price_basis=basis,
                    ):
                        summary["closed_by_time"] += 1
                else:
                    if candles is not None and self._check_candle_close(
                        opportunity, candles, observation, now
                    ):
                        continue
                    if observation is not None:
                        self._evaluate(opportunity, observation, now)
                    self._persist_all(opportunity["opportunity_id"], now)
            except Exception:
                self.stats["errors"] += 1
                logger.exception("Opportunity sweep failed for %s", opportunity.get("opportunity_id"))
        return summary

    # ------------------------------------------------------------- internals
    def _basis(self, observation: PriceObservation) -> str:
        """Pricing basis recorded with an exit: BID, or an explicit LTP fallback.

        Without any bid source wired (legacy LTP-only operation) the original
        "LTP" label is kept; with one, a missing bid is reported as
        LTP_FALLBACK so the limitation is visible in the outcome.
        """
        if observation.price_basis == BASIS_BID:
            return BASIS_BID
        if self._quote_lookup is None:
            return BASIS_LTP
        return BASIS_LTP_FALLBACK

    def _check_candle_close(
        self,
        opportunity: typing.Mapping[str, typing.Any],
        candles: typing.Sequence[typing.Any],
        observation: PriceObservation | None,
        now: dt.datetime,
    ) -> bool:
        """Exit rule: a completed 1m candle closed back through the broken level."""
        opportunity_id = opportunity["opportunity_id"]
        with self._lock:
            rules = self._rules.get(opportunity_id, {})
        reference = rules.get("reference")
        if reference is None:
            return False
        signal_time = dt.datetime.fromisoformat(opportunity["signal_timestamp"])
        first_eligible = signal_time.replace(second=0, microsecond=0) + MINUTE
        bullish = bool(rules.get("bullish"))
        for candle in candles:
            if candle.start < first_eligible or candle.start + MINUTE > now:
                continue
            close = float(candle.close)
            if (close < float(reference)) if bullish else (close > float(reference)):
                closed_at = candle.start + MINUTE
                self._exit_on_underlying(
                    opportunity, EXIT_CANDLE_CLOSE, closed_at, now,
                    f"a completed 1m candle ({candle.start:%H:%M}) closed at {close:g}, "
                    f"back {'below' if bullish else 'above'} the broken level "
                    f"{float(reference):g}",
                    close, observation=observation,
                )
                return True
        return False

    def _exit_on_underlying(
        self,
        opportunity: typing.Mapping[str, typing.Any],
        reason: str,
        exit_time: dt.datetime,
        now: dt.datetime,
        detail: str,
        underlying_price: float,
        observation: PriceObservation | None = None,
    ) -> None:
        """Finalize on an underlying rule, pricing the exit on the option bid."""
        if observation is None and self._quote_lookup is not None:
            quote = self._quote_lookup(opportunity["instrument_key"])
            age = (
                self._age_lookup(opportunity["instrument_key"])
                if self._age_lookup is not None else None
            )
            if quote is not None:
                observation = PriceObservation(
                    instrument_key=opportunity["instrument_key"],
                    ltp=getattr(quote, "ltp", None),
                    exchange_ts_ms=getattr(quote, "exchange_ts_ms", None),
                    receive_age_seconds=age,
                    bid=getattr(quote, "bid_price", None),
                )
        premium, basis = None, BASIS_UNAVAILABLE
        if observation is not None:
            usable, _ = observation_is_usable(opportunity, observation, now, self._settings)
            if usable:
                premium, basis = observation.exit_price, self._basis(observation)
        message = self._outcome_message(
            opportunity, OPPORTUNITY_STOP_LOSS_HIT, exit_time, premium, basis,
            reason, underlying_price, detail,
        )
        self._finalize(
            opportunity, OPPORTUNITY_STOP_LOSS_HIT, exit_time, premium,
            f"{reason}: {detail}; exit priced on {basis}"
            + ("" if premium is None else f" {premium:g}"),
            message, exit_reason=reason, price_basis=basis,
        )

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
        zone = ZoneInfo(self._settings.timezone)
        exchange_time = dt.datetime.fromtimestamp(
            observation.exchange_ts_ms / 1000.0, tz=zone  # type: ignore[operator]
        )
        price = observation.exit_price
        basis = self._basis(observation)
        with self._lock:
            state = self._excursions.get(opportunity["opportunity_id"])
        if state is not None and price is not None:
            state.update_premium(float(price), basis, exchange_time.isoformat())
            self._maybe_persist(opportunity["opportunity_id"], state, now)
        status = classify_price(
            opportunity["target_price"], opportunity["stop_loss_price"], observation
        )
        if status is None:
            return
        message: str | None = None
        if status == OPPORTUNITY_MANUAL_REVIEW:
            detail = (
                "both target and stop-loss were crossed between observations and "
                f"the sequence cannot be established; first observed {basis} "
                f"{price}"
            )
            exit_reason = EXIT_REVIEW
        else:
            detail = (
                f"{status} at first observed {basis if basis != BASIS_LTP else PRICE_SOURCE} "
                f"{price} (exchange time {exchange_time.isoformat()}; detected "
                f"{now.isoformat()})"
            )
            exit_reason = EXIT_TARGET if status == OPPORTUNITY_TARGET_HIT else EXIT_STOP
            message = self._outcome_message(
                opportunity, status, exchange_time, float(price), basis, exit_reason, None, None,
            )
        self._finalize(
            opportunity, status, exchange_time, price, detail, message,
            exit_reason=exit_reason, price_basis=basis,
        )

    def _outcome_message(
        self,
        opportunity: typing.Mapping[str, typing.Any],
        status: str,
        outcome_time: dt.datetime,
        premium: float | None,
        basis: str,
        exit_reason: str,
        underlying_price: float | None,
        rule_detail: str | None,
    ) -> str | None:
        level = (
            opportunity["target_price"]
            if status == OPPORTUNITY_TARGET_HIT
            else opportunity["stop_loss_price"]
        )
        try:
            return format_outcome(
                OutcomeView(
                    opportunity_id=opportunity["opportunity_id"],
                    status=status,
                    trading_symbol=opportunity["trading_symbol"],
                    entry_reference=opportunity["entry_reference"],
                    level=level,
                    observed_premium=premium,  # type: ignore[arg-type]
                    outcome_at=outcome_time,
                    price_basis=basis,
                    exit_reason=exit_reason,
                    rule_detail=rule_detail,
                )
            )
        except PlaceholderError:
            logger.exception(
                "Outcome message for %s failed validation; outcome is recorded "
                "without a notification", opportunity["opportunity_id"],
            )
            return None

    def _maybe_persist(
        self, opportunity_id: str, state: _Excursions, now: dt.datetime
    ) -> None:
        if not state.dirty:
            return
        stamp = now.timestamp()
        if stamp - state.last_persist < EXCURSION_PERSIST_SECONDS:
            return
        self._persist_state(opportunity_id, state, now, stamp)

    def _persist_all(self, opportunity_id: str, now: dt.datetime) -> None:
        with self._lock:
            state = self._excursions.get(opportunity_id)
        if state is not None and state.dirty:
            self._persist_state(opportunity_id, state, now, now.timestamp())

    def _persist_state(
        self, opportunity_id: str, state: _Excursions, now: dt.datetime, stamp: float
    ) -> None:
        try:
            self._store.update_excursions(opportunity_id, now, state.as_columns())
            state.dirty = False
            state.last_persist = stamp
        except Exception:
            self.stats["errors"] += 1
            logger.exception("Could not persist excursions for %s", opportunity_id)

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
        exit_reason: str | None = None,
        price_basis: str | None = None,
    ) -> bool:
        opportunity_id = opportunity["opportunity_id"]
        with self._lock:
            if opportunity_id in self._finalized:
                return False
            self._finalized.add(opportunity_id)  # claim before touching the store
            state = self._excursions.get(opportunity_id)
        metrics = self._outcome_metrics(opportunity, outcome_at)
        try:
            changed = self._store.finalize_opportunity(
                opportunity_id, status, outcome_at, observed_premium, detail, message,
                outcome_metrics=metrics, exit_reason=exit_reason,
                exit_price_basis=price_basis,
                excursions=state.as_columns() if state is not None else None,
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
            self._rules.pop(opportunity_id, None)
            self._excursions.pop(opportunity_id, None)
        if changed:
            self.stats["finalized"] += 1
            level = logger.error if status == OPPORTUNITY_MANUAL_REVIEW else logger.warning
            level(
                "Opportunity %s %s (%s): %s", opportunity_id, status, exit_reason, detail,
            )
        return changed
