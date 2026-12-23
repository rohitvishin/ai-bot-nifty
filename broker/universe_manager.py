"""Keeps the option universe on a tradable expiry for the life of the process.

The universe used to be built once at startup. A process that lived across an
expiry (or was started after one, in the evening) kept contracts that had
already stopped trading, and every contract it considered was rejected as
expired. This manager re-reads the Upstox instrument master and rebuilds the
universe whenever the active expiry is no longer the nearest tradable one:

- the active expiry stopped trading (its date passed, or it is today and the
  session closed), or
- the expiries the universe knows about are exhausted, or
- a nearer tradable expiry than the active one exists.

Nothing is hardcoded: no dates, no weekdays. A failed rebuild keeps the old
universe but reports it as untradable, so selection stays suspended instead of
using expired contracts, and the rebuild is retried after a back-off.
"""
from __future__ import annotations

import datetime as dt
import logging
import typing
from dataclasses import dataclass

from broker.instruments import OptionUniverse

logger = logging.getLogger("nifty-signal-engine.universe")

RETRY_SECONDS = 60.0


@dataclass(frozen=True)
class UniverseRefresh:
    old: OptionUniverse
    new: OptionUniverse
    reason: str

    @property
    def expiry_changed(self) -> bool:
        return self.old.expiry != self.new.expiry

    @property
    def added_keys(self) -> list[str]:
        known = set(self.old.monitoring_instrument_keys)
        return [k for k in self.new.monitoring_instrument_keys if k not in known]

    @property
    def removed_keys(self) -> list[str]:
        kept = set(self.new.monitoring_instrument_keys)
        return [k for k in self.old.monitoring_instrument_keys if k not in kept]


class UniverseManager:
    def __init__(
        self,
        universe: OptionUniverse,
        discover: typing.Callable[[dt.datetime], OptionUniverse],
        retry_seconds: float = RETRY_SECONDS,
    ):
        self._universe = universe
        self._discover = discover
        self._retry = dt.timedelta(seconds=retry_seconds)
        self._next_attempt: dt.datetime | None = None
        self.failures = 0
        self.last_error: str | None = None

    @property
    def universe(self) -> OptionUniverse:
        return self._universe

    def is_tradable(self, now: dt.datetime) -> bool:
        return self._universe.is_tradable(now)

    def due(self, now: dt.datetime) -> str | None:
        """Why the universe must be rebuilt now, or None."""
        universe = self._universe
        if not universe.is_tradable(now):
            return (
                f"active expiry {universe.expiry.isoformat()} is no longer tradable "
                f"at {now.isoformat(timespec='seconds')}"
            )
        expected = universe.expected_expiry(now)
        if expected is None:
            return "the universe's known expiries are exhausted; re-reading the master"
        if expected != universe.expiry:
            return (
                f"nearest tradable expiry is {expected.isoformat()}, not the active "
                f"{universe.expiry.isoformat()}"
            )
        return None

    def maintain(self, now: dt.datetime) -> UniverseRefresh | None:
        """Rebuild when due. Returns the refresh on success, None otherwise."""
        reason = self.due(now)
        if reason is None:
            return None
        if self._next_attempt is not None and now < self._next_attempt:
            return None
        old = self._universe
        try:
            new = self._discover(now)
        except Exception as exc:  # a failed rebuild must never stop the engine
            self.failures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._next_attempt = now + self._retry
            logger.error(
                "Universe rebuild FAILED (%s): %s. Keeping expiry %s but option "
                "selection stays suspended while it is untradable; retrying after %s.",
                reason, self.last_error, old.expiry.isoformat(),
                self._next_attempt.isoformat(timespec="seconds"),
            )
            return None
        self.failures = 0
        self.last_error = None
        self._next_attempt = None
        self._universe = new
        refresh = UniverseRefresh(old, new, reason)
        logger.warning(
            "Option universe rebuilt (%s): expiry %s -> %s, available expiries %s, "
            "ATM %s -> %s, %d keys added / %d removed",
            reason, old.expiry.isoformat(), new.expiry.isoformat(),
            [e.isoformat() for e in new.available_expiries],
            old.atm_strike, new.atm_strike,
            len(refresh.added_keys), len(refresh.removed_keys),
        )
        return refresh
