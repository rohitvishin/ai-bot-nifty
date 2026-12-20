"""Engine start/stop and market open/close Telegram notices."""

from __future__ import annotations

import datetime as dt
import os
import signal
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

import pytest

import main as app_main
from broker.upstox_client import UpstoxApiError, UpstoxAuthError, UpstoxClient
from config import load_config
from data.market_status import MarketStatusPoller
from data.operational_store import (
    _SCHEMA_V1,
    _SCHEMA_V2,
    OperationalStore,
    StoreError,
)
from notifications.dispatcher import DispatchSettings, NotificationDispatcher
from notifications.lifecycle import (
    MarketStateWatcher,
    MarketTransition,
    MarketView,
    StartedView,
    StoppedView,
    format_engine_started,
    format_engine_stopped,
    format_market_event,
    market_key,
    market_label,
    queue_notice,
    started_key,
    stopped_key,
)
from notifications.message_formatter import PlaceholderError
from notifications.telegram_bot import SendResult

ZONE = ZoneInfo("Asia/Kolkata")
AT = dt.datetime(2026, 12, 14, 9, 15, 3, tzinfo=ZONE)
VALID_ENV = {"UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}


# ------------------------------------------------------------------ watcher
def test_first_status_is_a_baseline_never_an_event():
    watcher = MarketStateWatcher()
    assert watcher.observe(None, AT) is None
    assert watcher.observe("NORMAL_CLOSE", AT) is None  # restart on a closed market
    assert watcher.last_status == "NORMAL_CLOSE"
    watcher_open = MarketStateWatcher()
    assert watcher_open.observe("NORMAL_OPEN", AT) is None  # restart mid-session


def test_open_and_close_transitions_are_detected_once():
    watcher = MarketStateWatcher()
    watcher.observe("NORMAL_CLOSE", AT)
    opened = watcher.observe("NORMAL_OPEN", AT)
    assert opened == MarketTransition("OPEN", "NORMAL_CLOSE", "NORMAL_OPEN", AT)
    assert watcher.observe("NORMAL_OPEN", AT) is None  # unchanged
    closed = watcher.observe("NORMAL_CLOSE", AT)
    assert closed == MarketTransition("CLOSED", "NORMAL_OPEN", "NORMAL_CLOSE", AT)
    assert watcher.observe("NORMAL_CLOSE", AT) is None


def test_pre_open_and_unknown_gaps_do_not_create_events():
    watcher = MarketStateWatcher()
    watcher.observe("NORMAL_CLOSE", AT)
    assert watcher.observe("PRE_OPEN_START", AT) is None
    assert watcher.observe(None, AT) is None  # a failed poll keeps the baseline
    assert watcher.observe("PRE_OPEN_END", AT) is None
    assert watcher.observe("NORMAL_OPEN", AT).event == "OPEN"
    assert watcher.observe("CLOSING_START", AT).event == "CLOSED"
    assert watcher.observe("CLOSING_END", AT) is None


def test_market_labels_are_human_readable():
    assert market_label("NORMAL_OPEN") == "OPEN"
    assert market_label("NORMAL_CLOSE") == "CLOSED"
    assert market_label("PRE_OPEN_START") == "PRE-OPEN"
    assert market_label("SOMETHING_ELSE") == "SOMETHING_ELSE"
    assert "unknown" in market_label(None)


# ----------------------------------------------------------------- messages
def started_view(**overrides):
    params = dict(at=AT, segment="NSE_FO", market_status="NORMAL_CLOSE",
                  feed_state="CONNECTED", trades_today=0, max_daily_trades=2,
                  resumed_opportunities=1, warmup_minutes=60,
                  previous_run_unclean=False)
    params.update(overrides)
    return StartedView(**params)


def test_engine_started_message_content():
    text = format_engine_started(started_view())
    for fragment in ("NIFTY SIGNAL ENGINE", "STATUS: ENGINE STARTED",
                     "Time: 2026-12-14 09:15:03 IST", "no orders are ever placed",
                     "Market (NSE_FO): CLOSED", "Market data feed: CONNECTED",
                     "Signals today: 0/2", "Active opportunities resumed: 1",
                     "about 60 minutes"):
        assert fragment in text, fragment
    assert "did not stop cleanly" not in text


def test_engine_started_flags_an_unclean_previous_run_and_unknown_market():
    text = format_engine_started(started_view(previous_run_unclean=True, market_status=None))
    assert "did not stop cleanly (crash, kill or power loss)" in text
    assert "Market (NSE_FO): unknown" in text


@pytest.mark.parametrize(
    "kind, fragment",
    [
        ("shutdown", "Shutdown requested"),
        ("feed_stopped", "Market-data feed stopped after repeated reconnect failures"),
        ("startup_failed", "Startup failed."),
        ("unexpected_error", "Stopped by an unexpected error."),
    ],
)
def test_engine_stopped_message_names_the_reason(kind, fragment):
    text = format_engine_stopped(StoppedView(
        at=AT, kind=kind, detail="Renew UPSTOX_ACCESS_TOKEN in .env." if kind == "startup_failed" else "",
        trades_today=1, max_daily_trades=2, active_opportunities=3))
    assert "STATUS: ENGINE STOPPED" in text and fragment in text
    assert "Signals today: 1/2" in text and "Active opportunities: 3" in text
    assert "monitoring is paused" in text
    if kind == "startup_failed":
        assert "Detail: Renew UPSTOX_ACCESS_TOKEN in .env." in text


def market_view(event):
    prev, now = ("NORMAL_CLOSE", "NORMAL_OPEN") if event == "OPEN" else ("NORMAL_OPEN", "NORMAL_CLOSE")
    return MarketView(MarketTransition(event, prev, now, AT), "NSE_FO", 1, 2, 2, "15:30")


def test_market_open_and_closed_messages():
    opened = format_market_event(market_view("OPEN"))
    assert "MARKET OPEN" in opened and "Status: NORMAL_CLOSE -> NORMAL_OPEN" in opened
    assert "Segment: NSE_FO" in opened and "needs live candles first" in opened
    closed = format_market_event(market_view("CLOSED"))
    assert "MARKET CLOSED" in closed and "Status: NORMAL_OPEN -> NORMAL_CLOSE" in closed
    assert "closed by time at 15:30" in closed and "Active opportunities: 2" in closed


def test_lifecycle_messages_are_placeholder_free_and_claim_no_orders():
    for text in (
        format_engine_started(started_view()),
        format_engine_stopped(StoppedView(AT, "shutdown", "", 0, 2, 0)),
        format_market_event(market_view("OPEN")),
        format_market_event(market_view("CLOSED")),
    ):
        lowered = text.lower()
        for banned in ("<", "none", "nan", "order placed", "order was placed", "filled"):
            assert banned not in lowered, banned
        assert "->" in text or "ENGINE" in text  # arrows are fine; <...> never is
        assert len(text) < 1200
    with pytest.raises(PlaceholderError):  # naive timestamps are refused
        format_engine_started(started_view(at=dt.datetime(2026, 12, 14, 9, 15)))


# ------------------------------------------------------------- keys / store
def test_idempotency_keys_use_minute_or_hour_granularity():
    assert market_key("OPEN", AT) == "system:market_open:202612140915"
    assert market_key("CLOSED", AT) == "system:market_closed:202612140915"
    soon = AT + dt.timedelta(milliseconds=5)
    later = AT + dt.timedelta(minutes=7)
    # Starts and requested shutdowns are unique per event (quick restarts count).
    assert started_key(AT) != started_key(soon)
    assert stopped_key("shutdown", AT) != stopped_key("shutdown", soon)
    assert started_key(AT).startswith("system:started:20261214091503")
    # Failure-type stops are deduplicated per hour so a crash loop cannot flood.
    for kind in ("feed_stopped", "startup_failed", "unexpected_error"):
        assert stopped_key(kind, AT) == stopped_key(kind, later)
        assert stopped_key(kind, AT) != stopped_key(kind, AT + dt.timedelta(hours=1))


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


def test_system_notices_are_signal_free_idempotent_and_validated(store):
    assert store.schema_version() == 4
    assert store.enqueue_system_notice("system:started:1", "hello", AT) is True
    assert store.enqueue_system_notice("system:started:1", "hello again", AT) is False
    row = store.get_notification("system:started:1")
    assert row["signal_id"] is None and row["status"] == "PENDING"
    assert row["message_text"] == "hello" and row["created_at"] == AT.isoformat()
    with pytest.raises(StoreError, match="must start with 'system:'"):
        store.enqueue_system_notice("alert:x", "no", AT)
    with pytest.raises(StoreError):
        store.enqueue_system_notice("system:empty", "   ", AT)
    with pytest.raises(StoreError, match="unknown signal"):  # signal-linked rows still validated
        store.ensure_notification("SIG-NONE", "telegram", "alert:SIG-NONE")


def test_queue_notice_rejects_unsafe_text_before_it_reaches_the_store(store):
    with pytest.raises(PlaceholderError):
        queue_notice(store, "system:x:1", "Market <status> opened", AT)
    assert store.get_notification("system:x:1") is None
    assert queue_notice(store, "system:x:2", "Market opened normally.", AT) is True
    assert queue_notice(store, "system:x:2", "Market opened normally.", AT) is False


def test_lifecycle_event_markers_detect_an_unclean_previous_run(store):
    assert store.latest_lifecycle_event() is None
    store.record_data_quality_event(AT, "ENGINE_STARTED", "INFO", "up")
    assert store.latest_lifecycle_event() == "ENGINE_STARTED"  # never stopped cleanly
    store.record_data_quality_event(AT, "INDEX_STALE", "WARNING", "unrelated")
    assert store.latest_lifecycle_event() == "ENGINE_STARTED"
    store.record_data_quality_event(AT, "ENGINE_STOPPED", "INFO", "down")
    assert store.latest_lifecycle_event() == "ENGINE_STOPPED"


def test_old_system_notices_are_pruned_by_retention(store):
    old = AT - dt.timedelta(days=60)
    store.enqueue_system_notice("system:started:old", "old", old)
    store.enqueue_system_notice("system:started:new", "new", AT)
    removed = store.cleanup(AT, event_retention_days=30, signal_retention_days=365)
    assert removed["system_notices"] == 1
    assert store.get_notification("system:started:old") is None
    assert store.get_notification("system:started:new") is not None


def test_v2_database_migrates_to_v3_keeping_rows(tmp_path):
    path = str(tmp_path / "v2.sqlite3")
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA foreign_keys = ON")
    for statement in _SCHEMA_V1 + _SCHEMA_V2:
        raw.execute(statement)
    raw.execute("PRAGMA user_version = 2")
    raw.execute(
        "INSERT INTO signals VALUES ('SIG-V2','k','2026-12-01T10:00:00+05:30','2026-12-01',"
        "'BULLISH','BREAKOUT_RETEST','NSE_FO|9','NIFTY 25000 CE','2026-12-03',25000,'CE',"
        "80,'STRONG',90,100,25900,'exit','ACTIVE')")
    raw.execute(
        "INSERT INTO notification_events (signal_id, channel, idempotency_key, status, "
        "attempt_count, message_text) VALUES ('SIG-V2','telegram','alert:SIG-V2',"
        "'PENDING',0,'stored alert text')")
    raw.commit()
    raw.close()

    migrated = OperationalStore(path)
    assert migrated.schema_version() == 4
    kept = migrated.get_notification("alert:SIG-V2")
    assert kept["signal_id"] == "SIG-V2" and kept["message_text"] == "stored alert text"
    assert kept["created_at"] is None  # legacy rows have no timestamp
    assert migrated.enqueue_system_notice("system:started:1", "x", AT) is True
    migrated.close()
    assert sqlite3.connect(f"{path}.bak-v2").execute("PRAGMA user_version").fetchone()[0] == 2


# ----------------------------------------------------------------- dispatch
class Outbox:
    def __init__(self, *results):
        self.results = list(results)
        self.sent: list[str] = []

    def send_message(self, text):
        self.sent.append(text)
        return self.results.pop(0) if self.results else SendResult(ok=True, message_id=1)


def test_lifecycle_notices_deliver_once_and_survive_failures(store):
    clock = {"now": AT}
    outbox = Outbox(SendResult(ok=False, error="connection error"))
    dispatcher = NotificationDispatcher(
        store, outbox, DispatchSettings(retry_base_seconds=5.0), lambda: clock["now"])
    store.enqueue_system_notice(market_key("OPEN", AT), "Market opened normally.", AT)
    assert dispatcher.run_once()[0].action == "FAILED"
    clock["now"] += dt.timedelta(seconds=6)
    assert dispatcher.run_once()[0].action == "DELIVERED"
    assert dispatcher.run_once() == [] and len(outbox.sent) == 2
    assert store.notification_counts()["DELIVERED"] == 1


def test_stale_lifecycle_notices_are_dropped_not_sent_late(store):
    outbox = Outbox()
    dispatcher = NotificationDispatcher(
        store, outbox, DispatchSettings(max_alert_age_seconds=600.0),
        lambda: AT + dt.timedelta(minutes=11))
    store.enqueue_system_notice("system:market_open:old", "Market opened normally.", AT)
    assert dispatcher.run_once()[0].action == "ABANDONED"
    assert outbox.sent == []
    assert "was not sent late" in store.get_notification("system:market_open:old")["error_summary"]


# ------------------------------------------------------------------- poller
def test_poller_applies_status_and_survives_every_kind_of_failure():
    applied: list[dict] = []
    responses = iter([
        {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": 1},
        RuntimeError("network down"),
        {"status": None},
        {"status": "lower-case-bad"},
        "not a mapping",
        {"status": "NORMAL_CLOSE"},
    ])

    def fetch():
        value = next(responses)
        if isinstance(value, Exception):
            raise value
        return value

    poller = MarketStatusPoller(fetch, applied.append, "NSE_FO", interval_seconds=1.0)
    assert poller.poll_once() == "NORMAL_OPEN" and applied == [{"NSE_FO": "NORMAL_OPEN"}]
    for _ in range(4):
        assert poller.poll_once() is None
    assert poller.failure_streak == 4 and poller.last_status == "NORMAL_OPEN"
    assert poller.poll_once() == "NORMAL_CLOSE" and poller.failure_streak == 0
    assert applied[-1] == {"NSE_FO": "NORMAL_CLOSE"} and len(applied) == 2

    def exploding_apply(statuses):
        raise RuntimeError("consumer bug")

    guarded = MarketStatusPoller(lambda: {"status": "NORMAL_OPEN"}, exploding_apply, "NSE_FO")
    assert guarded.poll_once() is None  # swallowed: the poller thread survives
    with pytest.raises(ValueError):
        MarketStatusPoller(lambda: {}, lambda s: None, "NSE_FO", interval_seconds=0)


def test_poller_run_loop_stops_cleanly():
    stop = threading.Event()
    seen: list[dict] = []
    poller = MarketStatusPoller(
        lambda: {"status": "NORMAL_OPEN"}, seen.append, "NSE_FO", interval_seconds=0.02)
    thread = threading.Thread(target=poller.run, args=(stop,))
    thread.start()
    time.sleep(0.15)
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive() and len(seen) >= 2


def test_exchange_status_client_validates_input_and_payload():
    seen: list[str] = []

    def responder(method, url, params):
        seen.append(url)
        return 200, {"data": {"exchange": "NFO", "status": "NORMAL_CLOSE", "last_updated": 5}}

    client = UpstoxClient("tok", requester=responder)
    assert client.get_exchange_status("NFO")["status"] == "NORMAL_CLOSE"
    assert seen == ["https://api.upstox.com/v2/market/status/NFO"]
    for bad in ("nfo", "NFO/../x", "", "N", "NSE FO"):
        with pytest.raises(ValueError):
            client.get_exchange_status(bad)
    broken = UpstoxClient("tok", requester=lambda m, u, p: (200, {"data": {"exchange": "NFO"}}))
    with pytest.raises(UpstoxApiError):
        broken.get_exchange_status("NFO")


def test_lifecycle_and_market_config_defaults_and_validation():
    config = load_config(env=dict(VALID_ENV))
    assert config.notify.lifecycle_notices is True
    assert (config.market.status_exchange, config.market.poll_seconds) == ("NFO", 30.0)
    assert config.startup_summary()["market_status_exchange"] == "NFO"
    env = dict(VALID_ENV, TELEGRAM_LIFECYCLE_NOTICES="false",
               MARKET_STATUS_EXCHANGE="NSE", MARKET_STATUS_POLL_SECONDS="60")
    config = load_config(env=env)
    assert config.notify.lifecycle_notices is False and config.market.status_exchange == "NSE"
    from config import ConfigError
    for key, value in (("MARKET_STATUS_EXCHANGE", "nfo"), ("MARKET_STATUS_EXCHANGE", "N F O"),
                       ("MARKET_STATUS_POLL_SECONDS", "1")):
        with pytest.raises(ConfigError, match=key):
            load_config(env=dict(VALID_ENV, **{key: value}))


# ------------------------------------------- end to end through the real run()
class FakeUniverse:
    class _Index:
        instrument_key = "NSE_INDEX|Nifty 50"

    underlying_index = _Index()
    monitoring_instrument_keys = ["NSE_FO|1"]
    monitored_contracts = ()
    expiry = None
    atm_strike = 26000.0
    strike_interval = 50.0

    def summary(self):
        return {}


class FakeFeed:
    """Stands in for the live collector; its status is driven by the poller."""

    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.state = "CONNECTED"

    def run(self, stop):
        stop.wait()  # alive until shutdown, like the real feed thread

    def attach_observer(self, callback):
        pass

    def note_market_statuses(self, statuses):
        self.statuses.update(statuses)

    def segment_status(self, segment):
        return self.statuses.get(segment)

    def connection_state(self):
        return self.state

    def quote(self, key):
        return None

    def quote_age_seconds(self, key):
        return None

    def health_snapshot(self):
        return {
            "segment_statuses": dict(self.statuses), "connection_state": self.state,
            "reconnect_exhausted": False,
            "stats": {"frames": 0, "reconnect_attempts": 0},
        }


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    """Patch network edges so run() executes for real, quickly, offline."""
    feed = FakeFeed()
    market = {"status": "NORMAL_CLOSE"}

    class StubRest:
        def __init__(self, access_token):
            pass

        def get_exchange_status(self, exchange):
            return {"exchange": exchange, "status": market["status"]}

    class FastPoller(MarketStatusPoller):
        def __init__(self, fetch, apply, segment, interval_seconds):
            super().__init__(fetch, apply, segment, 0.03)

    monkeypatch.setattr(app_main, "UpstoxClient", StubRest)
    monkeypatch.setattr(app_main, "MarketStatusPoller", FastPoller)
    monkeypatch.setattr(app_main.instruments, "discover_universe", lambda **kw: FakeUniverse())
    monkeypatch.setattr(app_main.MarketDataCollector, "live",
                        classmethod(lambda cls, **kw: feed))
    monkeypatch.setattr(app_main, "LOOP_INTERVAL_SECONDS", 0.03)
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def make_config(**extra):
        env = dict(VALID_ENV, OPERATIONAL_DB_PATH=str(tmp_path / "ops.sqlite3"),
                   LOG_DIR=str(tmp_path / "logs"), **extra)
        return load_config(env=env)

    yield SimpleNamespaceEngine(feed, market, make_config, tmp_path)
    for sig, handler in saved.items():
        signal.signal(sig, handler)


class SimpleNamespaceEngine:
    def __init__(self, feed, market, make_config, tmp_path):
        self.feed, self.market, self.make_config = feed, market, make_config
        self.db_path = str(tmp_path / "ops.sqlite3")


def run_until_sigterm(config, after_seconds, script=None):
    """Run the real run(); deliver a genuine SIGTERM from a helper thread."""
    def driver():
        started = time.time()
        for delay, action in (script or []):
            time.sleep(max(0.0, delay - (time.time() - started)))
            action()
        time.sleep(max(0.0, after_seconds - (time.time() - started)))
        if signal.getsignal(signal.SIGTERM) is app_main._shutdown_requested:
            os.kill(os.getpid(), signal.SIGTERM)

    thread = threading.Thread(target=driver)
    thread.start()
    try:
        with pytest.raises(SystemExit):
            app_main.run(config)
    finally:
        thread.join(timeout=10)


def test_docker_stop_sends_started_then_stopped_notices(engine, telegram_outbox):
    config = engine.make_config()
    run_until_sigterm(config, after_seconds=0.6)
    assert len(telegram_outbox) == 2
    started, stopped = telegram_outbox
    assert "STATUS: ENGINE STARTED" in started and "Market (NSE_FO): CLOSED" in started
    assert "Market data feed: CONNECTED" in started
    assert "STATUS: ENGINE STOPPED" in stopped
    assert "Shutdown requested" in stopped and "Signals today: 0/2" in stopped
    store = OperationalStore(engine.db_path)
    assert store.latest_lifecycle_event() == "ENGINE_STOPPED"
    assert store.notification_counts()["DELIVERED"] == 2
    store.close()


def test_market_open_and_close_are_announced_when_the_status_changes(engine, telegram_outbox):
    config = engine.make_config()

    def to(status):
        return lambda: engine.market.__setitem__("status", status)

    run_until_sigterm(config, after_seconds=1.2,
                      script=[(0.4, to("NORMAL_OPEN")), (0.8, to("NORMAL_CLOSE"))])
    texts = [m for m in telegram_outbox if m.startswith("NIFTY SIGNAL ENGINE\n\nMARKET")]
    assert [t.splitlines()[2] for t in texts] == ["MARKET OPEN", "MARKET CLOSED"]
    assert "Status: NORMAL_CLOSE -> NORMAL_OPEN" in texts[0]
    assert "Status: NORMAL_OPEN -> NORMAL_CLOSE" in texts[1]
    # Started first, stopped last, market notices in between.
    assert "ENGINE STARTED" in telegram_outbox[0] and "ENGINE STOPPED" in telegram_outbox[-1]


def test_restart_does_not_repeat_market_notices_or_flag_a_clean_stop(engine, telegram_outbox):
    config = engine.make_config()
    engine.market["status"] = "NORMAL_OPEN"  # engine starts while the market is open
    run_until_sigterm(config, after_seconds=0.6)
    telegram_outbox.clear()
    run_until_sigterm(config, after_seconds=0.6)
    assert not any("MARKET OPEN" in m or "MARKET CLOSED" in m for m in telegram_outbox)
    assert any("Market (NSE_FO): OPEN" in m for m in telegram_outbox)
    assert not any("did not stop cleanly" in m for m in telegram_outbox)


def test_a_crashed_previous_run_is_flagged_on_the_next_start(engine, telegram_outbox):
    config = engine.make_config()
    store = OperationalStore(engine.db_path)
    store.record_data_quality_event(dt.datetime.now(ZONE), "ENGINE_STARTED", "INFO", "up")
    store.close()  # no ENGINE_STOPPED follows: simulates kill -9 / power loss
    run_until_sigterm(config, after_seconds=0.6)
    started = next(m for m in telegram_outbox if "ENGINE STARTED" in m)
    assert "did not stop cleanly" in started


def test_expired_token_reports_the_startup_failure_once_per_hour(engine, telegram_outbox, monkeypatch):
    def rejected(**kwargs):
        raise UpstoxAuthError("token expired")

    monkeypatch.setattr(app_main.instruments, "discover_universe", rejected)
    config = engine.make_config()
    assert app_main.run(config) == 3
    assert app_main.run(config) == 3  # Docker restart loop: second attempt
    stopped = [m for m in telegram_outbox if "ENGINE STOPPED" in m]
    assert len(stopped) == 1  # not spammed
    assert "Startup failed." in stopped[0] and "Renew UPSTOX_ACCESS_TOKEN" in stopped[0]
    assert not any("ENGINE STARTED" in m for m in telegram_outbox)
    assert "token expired" not in stopped[0]  # raw exception text is never sent


def test_lifecycle_notices_can_be_switched_off(engine, telegram_outbox):
    config = engine.make_config(TELEGRAM_LIFECYCLE_NOTICES="false")
    run_until_sigterm(config, after_seconds=0.5)
    assert telegram_outbox == []
    store = OperationalStore(engine.db_path)
    assert store.latest_lifecycle_event() == "ENGINE_STOPPED"  # marker still kept
    store.close()


def test_stop_notice_is_still_delivered_after_a_telegram_outage_next_start(engine, telegram_outbox, monkeypatch):
    """A notice that could not be sent at shutdown stays queued for the next run."""
    class Offline:
        def __init__(self, *a, **k):
            pass

        def send_message(self, text):
            return SendResult(ok=False, error="connection error")

    monkeypatch.setattr(app_main, "TelegramClient", Offline)
    config = engine.make_config()
    run_until_sigterm(config, after_seconds=0.5)
    store = OperationalStore(engine.db_path)
    pending = [r for r in store.pending_notifications() if "ENGINE STOPPED" in r["message_text"]]
    assert len(pending) == 1 and pending[0]["status"] == "FAILED"
    store.close()


def test_lifecycle_notices_use_the_configured_underlying_label():
    assert format_engine_started(started_view(underlying="SUNPHARMA")).startswith("SUNPHARMA SIGNAL ENGINE")
    stopped = StoppedView(AT, "shutdown", "", 0, 2, 0, underlying="SUNPHARMA")
    assert format_engine_stopped(stopped).startswith("SUNPHARMA SIGNAL ENGINE")
    import dataclasses

    market = dataclasses.replace(market_view("OPEN"), underlying="SUNPHARMA")
    assert format_market_event(market).startswith("SUNPHARMA SIGNAL ENGINE")
