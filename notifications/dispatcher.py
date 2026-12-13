"""Notification dispatcher (Phase 11): persisted, retry-safe Telegram delivery.

Works only from the stored `notification_events` rows, so a restart resumes
exactly where it stopped:
- Rows are created together with their signal/outcome (one DB transaction);
  the dispatcher only sends and records.
- A DELIVERED row is never sent again, and the status is re-read from the
  database immediately before every send.
- Entry alerts older than the configured age are ABANDONED instead of being
  sent late (a stale entry alert is worse than none). Outcome messages are
  never age-limited because the outcome remains true.
- Failures back off exponentially (honouring Telegram's retry_after), are
  capped by a maximum attempt count and remain visible in the store.
- Stored text is re-validated (placeholders, order claims) before sending.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import threading
import typing

from data.operational_store import OperationalStore
from notifications.message_formatter import PlaceholderError, assert_message_safe

logger = logging.getLogger("nifty-signal-engine.notifications")

ALERT_PREFIX = "alert:"
SYSTEM_PREFIX = "system:"


@dataclasses.dataclass(frozen=True)
class DispatchSettings:
    send_enabled: bool = True
    max_alert_age_seconds: float = 600.0
    max_attempts: int = 8
    retry_base_seconds: float = 5.0
    retry_max_seconds: float = 120.0

    def validate(self) -> None:
        if self.max_alert_age_seconds <= 0 or self.max_attempts < 1:
            raise ValueError("alert age and attempt limits must be positive")
        if self.retry_base_seconds <= 0 or self.retry_max_seconds < self.retry_base_seconds:
            raise ValueError("retry delays must satisfy 0 < base <= max")


@dataclasses.dataclass(frozen=True)
class DispatchResult:
    key: str
    action: str  # DELIVERED, FAILED, ABANDONED, NOT_DUE, DISABLED, SKIPPED
    detail: str = ""


class NotificationDispatcher:
    def __init__(
        self,
        store: OperationalStore,
        client: typing.Any,
        settings: DispatchSettings,
        clock: typing.Callable[[], dt.datetime],
    ):
        settings.validate()
        self._store = store
        self._client = client
        self._settings = settings
        self._clock = clock
        self._retry_after: dict[str, dt.datetime] = {}

    # ---------------------------------------------------------------- core
    def run_once(self) -> list[DispatchResult]:
        results: list[DispatchResult] = []
        for row in self._store.pending_notifications():
            try:
                results.append(self._process(row))
            except Exception:  # one bad row must not stop the others
                logger.exception("Notification %s processing failed", row["idempotency_key"])
                results.append(DispatchResult(row["idempotency_key"], "FAILED", "internal error"))
        return results

    def _process(self, row: dict[str, typing.Any]) -> DispatchResult:
        key = row["idempotency_key"]
        settings = self._settings
        now = self._clock()
        if not settings.send_enabled:
            return DispatchResult(key, "DISABLED", "TELEGRAM_SEND_ENABLED is false")

        current = self._store.get_notification(key)
        if current is None or current["status"] not in ("PENDING", "FAILED"):
            return DispatchResult(key, "SKIPPED", "already delivered or abandoned")

        attempts = int(current["attempt_count"])
        if attempts >= settings.max_attempts:
            self._store.abandon_notification(
                key, f"abandoned: {attempts} attempts exhausted", now
            )
            logger.error("Notification %s abandoned after %d attempts", key, attempts)
            return DispatchResult(key, "ABANDONED", "attempts exhausted")

        text = current.get("message_text")
        if not text:
            self._store.abandon_notification(key, "abandoned: no stored message text", now)
            return DispatchResult(key, "ABANDONED", "no message text")

        if key.startswith(ALERT_PREFIX) or key.startswith(SYSTEM_PREFIX):
            created = self._created_at(current, key)
            if created is not None and (now - created).total_seconds() > settings.max_alert_age_seconds:
                self._store.abandon_notification(
                    key,
                    f"abandoned: message older than {settings.max_alert_age_seconds:g}s "
                    "was not sent late",
                    now,
                )
                logger.error("Time-sensitive message %s expired undelivered", key)
                return DispatchResult(key, "ABANDONED", "message too old to send")

        try:
            assert_message_safe(text)
        except PlaceholderError as exc:
            self._store.abandon_notification(key, f"abandoned: unsafe message ({exc})", now)
            logger.error("Notification %s blocked by message validation: %s", key, exc)
            return DispatchResult(key, "ABANDONED", "failed message validation")

        if attempts >= 1 and now < self._due_at(current):
            return DispatchResult(key, "NOT_DUE", "backing off")

        result = self._client.send_message(text)
        if result.ok:
            self._store.record_notification_attempt(key, True, now)
            self._retry_after.pop(key, None)
            logger.info("Notification %s delivered (message_id=%s)", key, result.message_id)
            return DispatchResult(key, "DELIVERED")

        self._store.record_notification_attempt(key, False, now, result.error)
        if result.permanent:
            self._store.abandon_notification(
                key, f"abandoned: {result.error}", now
            )
            logger.error("Notification %s permanently failed: %s", key, result.error)
            return DispatchResult(key, "ABANDONED", result.error or "permanent error")
        if result.retry_after_seconds:
            self._retry_after[key] = now + dt.timedelta(seconds=result.retry_after_seconds)
        logger.warning("Notification %s failed (will retry): %s", key, result.error)
        return DispatchResult(key, "FAILED", result.error or "send failed")

    def _created_at(self, row: dict[str, typing.Any], key: str) -> dt.datetime | None:
        """When the message became relevant: its signal time for alerts, else its own."""
        if key.startswith(ALERT_PREFIX) and row.get("signal_id"):
            signal = self._store.get_signal(row["signal_id"])
            if signal:
                return dt.datetime.fromisoformat(signal["created_at"])
        stamp = row.get("created_at")
        return dt.datetime.fromisoformat(stamp) if stamp else None

    def flush(self) -> list[DispatchResult]:
        """One immediate delivery pass (used at shutdown, after threads stop)."""
        try:
            return self.run_once()
        except Exception:
            logger.exception("Final notification flush failed")
            return []

    def _due_at(self, row: dict[str, typing.Any]) -> dt.datetime:
        settings = self._settings
        attempts = max(int(row["attempt_count"]), 1)
        delay = min(settings.retry_base_seconds * (2 ** (attempts - 1)), settings.retry_max_seconds)
        last = dt.datetime.fromisoformat(row["last_attempt_at"])
        due = last + dt.timedelta(seconds=delay)
        hinted = self._retry_after.get(row["idempotency_key"])
        return max(due, hinted) if hinted else due

    # ---------------------------------------------------------------- loop
    def run(self, stop: threading.Event, interval_seconds: float = 2.0) -> None:
        while not stop.is_set():
            try:
                self.run_once()
            except Exception:
                logger.exception("Dispatcher cycle failed")
            stop.wait(interval_seconds)
