"""Exchange market-status poller.

Polls Upstox `GET /v2/market/status/{exchange}` (documented; for example
`NFO` returns NORMAL_OPEN / NORMAL_CLOSE) and applies the result to the
segment key the rest of the engine already reads (e.g. `NSE_FO`). This makes
"market open/closed" independent of whether the WebSocket feed pushes status
changes during the day. The feed's own status frames keep working; whichever
reports last wins, and both come from the exchange.

Failures never raise: the previous status stays in force, the failure streak
is logged (first failure, then every 10th) and polling continues.
"""

from __future__ import annotations

import logging
import re
import threading
import typing

logger = logging.getLogger("nifty-signal-engine.market-status")

_STATUS_PATTERN = re.compile(r"^[A-Z_]{3,30}$")


class MarketStatusPoller:
    def __init__(
        self,
        fetch: typing.Callable[[], typing.Mapping[str, typing.Any]],
        apply: typing.Callable[[dict[str, str]], None],
        segment: str,
        interval_seconds: float = 30.0,
    ):
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self._fetch = fetch
        self._apply = apply
        self._segment = segment
        self._interval = interval_seconds
        self.failure_streak = 0
        self.last_status: str | None = None

    def poll_once(self) -> str | None:
        """Fetch and apply one status; returns it, or None on any failure."""
        try:
            data = self._fetch()
            status = data.get("status") if isinstance(data, typing.Mapping) else None
            if not isinstance(status, str) or not _STATUS_PATTERN.match(status):
                raise ValueError("exchange status payload had no usable status")
            self._apply({self._segment: status})
        except Exception as exc:
            self.failure_streak += 1
            if self.failure_streak == 1 or self.failure_streak % 10 == 0:
                logger.warning(
                    "Market status poll failed (%d in a row): %s",
                    self.failure_streak, type(exc).__name__,
                )
            return None
        if self.failure_streak:
            logger.info("Market status polling recovered after %d failures", self.failure_streak)
        self.failure_streak = 0
        self.last_status = status
        return status

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.poll_once()
            stop.wait(self._interval)
