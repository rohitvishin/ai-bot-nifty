"""One active opportunity at a time (global across CE/PE and every strike)."""
from __future__ import annotations

import dataclasses
import logging
import threading
from types import SimpleNamespace

import pytest

import main as app_main
from data.operational_store import OperationalStore, RecordOutcome, signal_id_for
from signals.signal_manager import SqliteSignalState
from test_opportunities import SIGNAL_TIME, Clock, draft_for, make_monitor

TERMINAL = ("TARGET_HIT", "STOP_LOSS_HIT", "CLOSED_BY_TIME", "MANUAL_REVIEW")


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


def variant(bundle, n, option_type="CE"):
    """A distinct actionable decision: other key, strike and (optionally) side."""
    plan = dataclasses.replace(
        bundle.decision.plan,
        option_type=option_type,
        instrument_key=f"NSE_FO|{1000 + n}",
        trading_symbol=f"NIFTY {26000 + 50 * n} {option_type} 17 DEC 26",
        strike=float(26000 + 50 * n),
    )
    return dataclasses.replace(
        bundle.decision,
        idempotency_key=f"2026-12-14:cand-{n}:NSE_FO|{1000 + n}",
        plan=plan,
        option_type=option_type,
        state="BUY_CE" if option_type == "CE" else "BUY_PE",
    )


def record(store, bundle, decision, limit=10):
    return store.record_signal(decision, limit, draft_for(bundle))


def test_second_opportunity_is_refused_for_any_direction_or_strike(bundle, store):
    first, first_id = record(store, bundle, variant(bundle, 1))
    assert first is RecordOutcome.RECORDED
    for decision in (variant(bundle, 2), variant(bundle, 3, "PE")):
        outcome, blocking_id = record(store, bundle, decision)
        assert outcome is RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS
        assert blocking_id == first_id
    assert store.active_opportunity_id() == first_id
    # Nothing was written for the refused signals.
    counts = store.row_counts()
    assert counts["signals"] == counts["opportunities"] == counts["notification_events"] == 1
    assert store.trades_today(SIGNAL_TIME.date()) == 1


@pytest.mark.parametrize("status", TERMINAL)
def test_lock_is_released_by_every_terminal_status(bundle, store, status):
    _, first_id = record(store, bundle, variant(bundle, 1))
    assert store.active_opportunity_id() == first_id
    assert store.finalize_opportunity(first_id, status, SIGNAL_TIME, 100.0, "done")
    assert store.active_opportunity_id() is None
    outcome, second_id = record(store, bundle, variant(bundle, 2, "PE"))
    assert outcome is RecordOutcome.RECORDED
    assert store.active_opportunity_id() == second_id
    # ...and the new one locks again.
    assert record(store, bundle, variant(bundle, 3))[0] is RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS


def test_lock_survives_an_application_restart(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    first_store = OperationalStore(path)
    _, first_id = record(first_store, bundle, variant(bundle, 1))
    first_store.close()
    reopened = OperationalStore(path)  # a fresh process reads SQLite only
    try:
        assert reopened.active_opportunity_id() == first_id
        outcome, blocking_id = record(reopened, bundle, variant(bundle, 2, "PE"))
        assert outcome is RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS
        assert blocking_id == first_id
    finally:
        reopened.close()


def test_simultaneous_signals_cannot_both_be_accepted(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    OperationalStore(path).close()  # create the schema once
    workers = 6
    barrier = threading.Barrier(workers)
    results: list[RecordOutcome] = []
    guard = threading.Lock()

    def attempt(n: int) -> None:
        own_store = OperationalStore(path)  # separate connection per "process"
        try:
            decision = variant(bundle, n, "CE" if n % 2 else "PE")
            draft = draft_for(bundle)
            barrier.wait()
            outcome, _ = own_store.record_signal(decision, 10, draft)
            with guard:
                results.append(outcome)
        finally:
            own_store.close()

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(1, workers + 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(results) == workers
    assert results.count(RecordOutcome.RECORDED) == 1
    assert results.count(RecordOutcome.ACTIVE_OPPORTUNITY_EXISTS) == workers - 1
    check = OperationalStore(path)
    try:
        assert check.opportunity_counts()["total"] == 1
        assert check.trades_today(SIGNAL_TIME.date()) == 1
    finally:
        check.close()


def test_daily_limit_outcome_is_unchanged_by_the_lock(bundle, store):
    record(store, bundle, variant(bundle, 1), limit=1)
    outcome, _ = record(store, bundle, variant(bundle, 2), limit=1)
    assert outcome is RecordOutcome.LIMIT_REACHED


def test_report_opportunity_logs_the_skip_once_and_sends_no_alert(bundle, store, caplog):
    state = SqliteSignalState(store, 10)
    monitor, _ = make_monitor(store, Clock(SIGNAL_TIME))
    regime = SimpleNamespace(regime="TRENDING_BULLISH")
    blocked: set[str] = set()
    skip_logged: set[tuple[str, str]] = set()

    def report(decision):
        return app_main.report_opportunity(
            decision, store, state, monitor, regime, [bundle.candidate],
            {"CE": bundle.score}, {"CE": bundle.selection}, bundle.spot, blocked,
            skip_logged,
        )

    assert report(bundle.decision) is True
    first_id = signal_id_for(bundle.decision.idempotency_key)
    other = dataclasses.replace(
        bundle.decision, idempotency_key="2026-12-14:cand-1:NSE_FO|999"
    )
    other_id = signal_id_for(other.idempotency_key)
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        assert report(other) is False
        assert report(other) is False  # next cycle: no second log line
    lines = [r.getMessage() for r in caplog.records
             if "SIGNAL_SKIPPED_ACTIVE_OPPORTUNITY" in r.getMessage()]
    assert len(lines) == 1
    assert other_id in lines[0] and first_id in lines[0]
    assert store.opportunity_counts()["total"] == 1
    assert store.get_notification(f"alert:{other_id}") is None
    assert blocked == set()  # a skip must not poison the key for later
    # Once the first opportunity closes, the very same signal is allowed.
    store.finalize_opportunity(first_id, "TARGET_HIT", SIGNAL_TIME, 120.0, "target")
    assert report(other) is True
    assert store.active_opportunity_id() == other_id
