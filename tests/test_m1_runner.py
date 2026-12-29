"""M1Runner: history warm-up, exchange-over-feed candles, gap and startup-minute safety,
persistence, restart without loss or duplicates, and the decision hold."""
from __future__ import annotations

import datetime as dt

import pytest

from data.operational_store import OperationalStore
from m1_fixtures import KEY, candle
from signals import m1_runner as runner_module
from signals.m1_runner import (
    HOLD_PENDING, READY, WAITING_GAP, WAITING_HISTORY, WAITING_SEAM, M1Runner,
)
from strategy.m1_conf import ARMED, CONFIRMED, M1Engine, detect_events
from test_m1_strategy import ABOVE, INSIDE, SETUP_INDEX, at, with_setup

DAY = at(0).date()


def as_candles(namespaces):
    return [candle(c.start, c.open, c.high, c.low, c.close) for c in namespaces]


def rows(candles):
    """Upstox row format, newest first."""
    return [[c.start.isoformat(), c.open, c.high, c.low, c.close, 0, 0] for c in reversed(candles)]


class FakeClient:
    def __init__(self, candles, visible_today=None, fail_history=False):
        self.candles = candles
        self.visible_today = visible_today  # how many of today's candles the exchange returns
        self.fail_history = fail_history
        self.historical_calls = 0
        self.intraday_calls = 0
        self.skip: set[dt.datetime] = set()

    def get_historical_candles(self, key, interval, to_date, from_date):
        self.historical_calls += 1
        if self.fail_history:
            raise RuntimeError("history endpoint down")
        assert key == KEY and interval == 1
        return rows([c for c in self.candles if c.start.date() < DAY])

    def get_intraday_candles(self, key, interval):
        self.intraday_calls += 1
        today = [c for c in self.candles if c.start.date() == DAY and c.start not in self.skip]
        return rows(today if self.visible_today is None else today[: self.visible_today])


@pytest.fixture()
def store(tmp_path):
    s = OperationalStore(str(tmp_path / "ops.sqlite3"))
    yield s
    s.close()


def make(store, client, now):
    runner = M1Runner(store, client, KEY, "Asia/Kolkata", "09:15", "15:30", now)
    runner.load_history(now)
    return runner


def after(candles, seconds=30):
    return candles[-1].start + dt.timedelta(minutes=1, seconds=seconds)


SCENARIO = [INSIDE, ABOVE, ABOVE, INSIDE, INSIDE]


def test_history_bootstraps_from_the_open_and_matches_the_pure_engine(store):
    candles = as_candles(with_setup(SCENARIO))
    runner = make(store, FakeClient(candles), after(candles))
    signals = runner.poll([], after(candles))
    expected = detect_events(candles)
    assert len(signals) == 1
    assert [s.signal_id for s in signals] == [e.signal.signal_id for e in expected if e.signal]
    assert runner.status == READY
    row = store.get_m1_setup(signals[0].signal_id)
    assert row["status"] == "ARMED" and row["confirmation_start"] == at(SETUP_INDEX + 3).isoformat()
    # Paused on the confirmation candle until the decision (stop_after_signal).
    assert runner.state.last_evaluated == at(SETUP_INDEX + 3)


def test_hold_evaluates_nothing_until_the_decision_is_known(store):
    candles = as_candles(with_setup(SCENARIO))
    runner = make(store, FakeClient(candles), after(candles))
    runner.poll([], after(candles))
    mark = runner.state.last_evaluated
    assert runner.poll([], after(candles), hold=True) == [] and runner.status == HOLD_PENDING
    assert runner.state.last_evaluated == mark
    assert runner.poll([], after(candles)) == [] and runner.state.last_evaluated == candles[-1].start


def test_exchange_candles_win_over_feed_built_candles(store):
    candles = as_candles(with_setup(SCENARIO))
    runner = make(store, FakeClient(candles), after(candles))
    partial = candle(candles[-1].start, 1.0, 1.0, 1.0, 1.0)
    assert runner.series([partial])[-1] == candles[-1]
    extra = candle(candles[-1].start + dt.timedelta(minutes=1), 92.0, 92.5, 91.5, 92.0)
    assert runner.series([extra])[-1] == extra           # live fills minutes the exchange lacks


def test_a_gap_waits_refetches_and_then_evaluates_in_order(store, monkeypatch):
    candles = as_candles(with_setup(SCENARIO))
    client = FakeClient(candles)
    client.skip = {at(10)}
    now = after(candles)
    runner = make(store, client, now)
    assert runner.poll([], now) == [] and runner.status == WAITING_GAP
    assert store.m1_restart_state()["last_evaluated"] is None          # nothing evaluated
    calls = client.intraday_calls
    assert runner.poll([], now + dt.timedelta(seconds=5)) == []        # throttled: no refetch yet
    assert client.intraday_calls == calls
    client.skip = set()
    signals = runner.poll([], now + dt.timedelta(seconds=31))
    assert runner.status == READY and len(signals) == 1


def test_the_startup_minute_must_come_from_the_exchange(store):
    candles = as_candles(with_setup(SCENARIO))
    startup = candles[-1].start + dt.timedelta(seconds=20)            # engine started mid-minute
    client = FakeClient(candles, visible_today=len([c for c in candles if c.start.date() == DAY]) - 1)
    runner = make(store, client, startup)
    live_partial = candle(candles[-1].start, *(0.0 + v for v in (91.0, 92.0, 90.0, 91.5)))
    now = after(candles)
    assert runner.poll([live_partial], now) == [] and runner.status == WAITING_SEAM
    client.visible_today = None
    assert len(runner.poll([live_partial], now + dt.timedelta(seconds=31))) == 1
    assert runner.status == READY


def test_history_failure_is_safe_and_retried_later(store):
    candles = as_candles(with_setup(SCENARIO))
    client = FakeClient(candles, fail_history=True)
    now = after(candles)
    runner = make(store, client, now)
    assert runner.poll([], now) == [] and runner.status == WAITING_HISTORY
    assert runner.poll([], now + dt.timedelta(seconds=60)) == [] and client.historical_calls == 1
    client.fail_history = False
    assert len(runner.poll([], now + dt.timedelta(seconds=301))) == 1


def test_without_five_prior_sessions_nothing_arms(store):
    candles = as_candles(with_setup(SCENARIO, sessions=4))
    runner = make(store, FakeClient(candles), after(candles))
    assert runner.poll([], after(candles)) == [] and runner.status == READY
    assert store.m1_funnel()["setups"] == 0


def test_restart_mid_window_loses_nothing_resets_nothing_and_never_duplicates(store, tmp_path):
    full = as_candles(with_setup(SCENARIO))
    cut = len(full) - len(SCENARIO) + 1                               # setup + one candle seen
    first = full[:cut]
    runner = make(store, FakeClient(first), after(first))
    assert runner.poll([], after(first)) == []
    assert store.m1_restart_state()["armed"][0]["setup_start"] == at(SETUP_INDEX).isoformat()
    store.close()
    # Process restarts later; the exchange now has every candle.
    reopened = OperationalStore(str(tmp_path / "ops.sqlite3"))
    try:
        again = make(reopened, FakeClient(full), after(full))
        assert sorted(again.state.armed) == ["BULLISH"]
        assert again.state.armed["BULLISH"].candle.start == at(SETUP_INDEX)  # same window
        signals = again.poll([], after(full))
        assert [s.confirmation.start for s in signals] == [at(SETUP_INDEX + 3)]
        rows_ = reopened.m1_setups_for_date(DAY)
        assert len(rows_) == 1 and rows_[0]["setup_id"] == signals[0].signal_id
        # A third process sees the confirmed-but-undecided signal and does not re-confirm it.
        third = M1Runner(reopened, FakeClient(full), KEY, "Asia/Kolkata", "09:15", "15:30", after(full))
        third.load_history(after(full))
        assert [s.signal_id for s in third.restored_pending()] == [signals[0].signal_id]
        assert third.restored_pending() == []
        assert third.poll([], after(full)) == []
        assert len(reopened.m1_setups_for_date(DAY)) == 1
    finally:
        reopened.close()


def test_restored_pending_signal_round_trips_every_field(store):
    candles = as_candles(with_setup(SCENARIO))
    runner = make(store, FakeClient(candles), after(candles))
    original = runner.poll([], after(candles))[0]
    restored = M1Runner(store, FakeClient(candles), KEY, "Asia/Kolkata", "09:15", "15:30",
                        after(candles)).restored_pending()
    assert restored == [original]


def test_cooldowns_are_restored_from_the_store(store):
    candles = as_candles(with_setup(SCENARIO))
    runner = make(store, FakeClient(candles), after(candles))
    signal = runner.poll([], after(candles))[0]
    store._conn.execute(
        "INSERT INTO m1_cooldowns VALUES ('BULLISH', ?, ?, 'now')",
        (signal.confirmation.start.isoformat(), signal.signal_id))
    restored = M1Runner(store, FakeClient(candles), KEY, "Asia/Kolkata", "09:15", "15:30", after(candles))
    assert restored.state.last_signal_start == {"BULLISH": signal.confirmation.start}
    runner.note_alert(signal)
    assert runner.state.last_signal_start == {"BULLISH": signal.confirmation.start}


def test_a_setup_left_armed_yesterday_expires_at_todays_first_candle(store, tmp_path):
    yesterday = as_candles(with_setup([INSIDE]))
    runner = make(store, FakeClient(yesterday), after(yesterday))
    runner.poll([], after(yesterday))
    assert store.m1_funnel()["armed"] == 1
    next_day = DAY + dt.timedelta(days=1)
    today = [candle(dt.datetime.combine(next_day, dt.time(9, 15), at(0).tzinfo) + dt.timedelta(minutes=i),
                    92.0, 92.5, 91.5, 92.0) for i in range(3)]
    client = FakeClient(yesterday + today)
    client.get_historical_candles = lambda *a: rows(yesterday)
    client.get_intraday_candles = lambda *a: rows(today)
    nxt = M1Runner(store, client, KEY, "Asia/Kolkata", "09:15", "15:30", after(today))
    nxt.load_history(after(today))
    nxt.poll([], after(today))
    row = store.m1_setups_for_date(DAY)[0]
    assert row["status"] == "EXPIRED" and row["status_reason"] == "session ended before confirmation"
    assert row["resolved_bar_start"] == today[0].start.isoformat()


def test_runner_contains_no_strategy_rules():
    source = open(runner_module.__file__).read()
    for rule in ("min_stretch_atr", "min_wick_fraction", "cooldown_bars", "0.25", "2.0 *"):
        assert rule not in source, rule
    assert ARMED and CONFIRMED and M1Engine
