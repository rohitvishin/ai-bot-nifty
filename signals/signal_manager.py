"""Signal lifecycle state (Phase 9: in-memory implementation).

`InMemorySignalState` satisfies the risk manager's read-only `SignalState`
protocol and records issued actionable signals so that, within one process:
- the daily trade counter advances once per unique signal,
- duplicate processing of the same setup/contract cannot create a second
  signal (idempotency key), and
- an active signal's entry reference is available to block averaging down.

Counting assumption (to be confirmed): the engine cannot observe fills, so
"actual trades" are counted as actionable signals issued. The counter
increments only when a BUY decision is recorded.

`InMemorySignalState` lives in process memory only and is intended for
tests and tooling. The runtime uses `SqliteSignalState` (below), backed by
the operational store, which makes the daily limit restart-proof. No market
data is stored by either class.
"""

from __future__ import annotations

import datetime as dt
import typing


class InMemorySignalState:
    def __init__(self) -> None:
        self._counts: dict[dt.date, int] = {}
        self._keys: set[str] = set()
        self._active: dict[str, float] = {}

    def trades_today(self, trading_date: dt.date) -> int:
        return self._counts.get(trading_date, 0)

    def is_duplicate(self, idempotency_key: str) -> bool:
        return idempotency_key in self._keys

    def active_entry_reference(self, instrument_key: str) -> float | None:
        return self._active.get(instrument_key)

    def record_signal(self, decision: typing.Any) -> bool:
        """Record an actionable decision; returns False if it was a duplicate."""
        if not getattr(decision, "actionable", False) or decision.plan is None:
            return False
        key = decision.idempotency_key
        if key is None or key in self._keys:
            return False
        self._keys.add(key)
        self._counts[decision.trading_date] = (
            self._counts.get(decision.trading_date, 0) + 1
        )
        self._active[decision.plan.instrument_key] = decision.plan.entry_reference_ask
        return True

    def close_signal(self, instrument_key: str) -> None:
        """Mark a signal's lifecycle as finished (frees the active slot)."""
        self._active.pop(instrument_key, None)


class SqliteSignalState:
    """Restart-safe signal state backed by the operational store (Phase 10).

    Satisfies the risk manager's `SignalState` protocol. All SQL stays in
    `data.operational_store`; this class only delegates. The daily limit is
    enforced atomically inside the store's recording transaction, so neither
    a restart nor duplicate processing can exceed it.
    """

    def __init__(self, store: typing.Any, max_daily_trades: int):
        self._store = store
        self._max_daily_trades = max_daily_trades

    def trades_today(self, trading_date: dt.date) -> int:
        return self._store.trades_today(trading_date)

    def is_duplicate(self, idempotency_key: str) -> bool:
        return self._store.is_duplicate(idempotency_key)

    def active_entry_reference(self, instrument_key: str) -> float | None:
        return self._store.active_entry_reference(instrument_key)

    def record_signal(self, decision: typing.Any, opportunity: typing.Any = None) -> bool:
        """Persist an actionable decision; False if duplicate, over limit or
        another opportunity is still active.

        With an OpportunityDraft the ACTIVE opportunity and its PENDING
        Telegram alert are stored in the same transaction.
        """
        outcome, _ = self.record_signal_outcome(decision, opportunity)
        return outcome is not None and outcome.value == "RECORDED"

    def record_signal_outcome(
        self, decision: typing.Any, opportunity: typing.Any = None
    ) -> tuple[typing.Any, str | None]:
        """Like `record_signal` but returns the store's (outcome, signal id).

        For ACTIVE_OPPORTUNITY_EXISTS the id is the still-active opportunity.
        Returns (None, None) for a decision that is not actionable.
        """
        if not getattr(decision, "actionable", False) or decision.plan is None:
            return None, None
        return self._store.record_signal(
            decision, self._max_daily_trades, opportunity
        )

    def close_signal(
        self,
        instrument_key: str,
        closed_at: dt.datetime | None = None,
        reason: str = "closed",
    ) -> int:
        stamp = closed_at or dt.datetime.now(dt.timezone.utc)
        return self._store.close_signal(instrument_key, stamp, reason)
