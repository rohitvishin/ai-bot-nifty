"""Container/deployment tests: health probe, heartbeat, clean startup
failures and static guards on the Docker files (no Docker needed)."""

from __future__ import annotations

import datetime
import os
import pathlib
import signal
import time

import pytest

import main as app_main
from broker.instruments import InstrumentDataError, InstrumentResolutionError
from broker.upstox_client import UpstoxApiError, UpstoxAuthError, UpstoxRateLimitError
from config import load_config
from scripts import healthcheck

ROOT = pathlib.Path(__file__).resolve().parent.parent
VALID_ENV = {
    "UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c",
}


# ------------------------------------------------------------ health probe
def test_healthcheck_reports_missing_fresh_and_stale_heartbeats(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    assert healthcheck.main([]) == 1  # no heartbeat yet
    beat = tmp_path / "heartbeat"
    beat.write_text("now")
    assert healthcheck.main([]) == 0
    old = time.time() - 300
    os.utime(beat, (old, old))
    assert healthcheck.main([]) == 1
    assert healthcheck.main(["600"]) == 0  # custom limit honoured


def test_heartbeat_is_written_and_failures_are_swallowed(tmp_path):
    path = tmp_path / "heartbeat"
    app_main.write_heartbeat(str(path))
    assert "T" in path.read_text() and path.stat().st_size > 0
    first = path.stat().st_mtime
    time.sleep(0.02)
    app_main.write_heartbeat(str(path))
    assert path.stat().st_mtime >= first
    app_main.write_heartbeat(str(tmp_path / "missing-dir" / "heartbeat"))  # no raise


def test_probe_and_runtime_agree_on_the_heartbeat_location(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    assert healthcheck.heartbeat_path() == os.path.join(
        str(tmp_path), app_main.HEARTBEAT_FILENAME)


# ----------------------------------------------- clean startup failures (exit code)
@pytest.fixture()
def run_config(tmp_path):
    env = dict(VALID_ENV)
    env["OPERATIONAL_DB_PATH"] = str(tmp_path / "ops.sqlite3")
    env["LOG_DIR"] = str(tmp_path / "logs")
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield load_config(env=env)
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize(
    "error, expected_code",
    [
        (UpstoxAuthError("token expired"), 3),
        (UpstoxRateLimitError("slow down"), 3),
        (UpstoxApiError(500, "X", "server"), 4),
        (InstrumentResolutionError("no index"), 4),
        (InstrumentDataError("no contracts"), 4),
    ],
)
def test_startup_failures_exit_cleanly_with_a_code_instead_of_a_traceback(
    run_config, monkeypatch, error, expected_code
):
    def failing_discovery(**kwargs):
        raise error

    monkeypatch.setattr(app_main.instruments, "discover_universe", failing_discovery)
    assert app_main.run(run_config) == expected_code


def test_unusable_store_path_refuses_to_start(tmp_path, monkeypatch):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    env = dict(VALID_ENV)
    env["OPERATIONAL_DB_PATH"] = str(blocker / "sub" / "ops.sqlite3")
    env["LOG_DIR"] = str(tmp_path / "logs")
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        assert app_main.run(load_config(env=env)) == 5
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


# --------------------------------------------------------- static Docker guards
# These inspect repository files that .dockerignore keeps out of the image, so
# they run on the host and are skipped when the suite runs inside the image.
host_only = pytest.mark.skipif(
    not (ROOT / "Dockerfile").exists(),
    reason="Dockerfile is not part of the image; guard runs on the host",
)


def dockerfile() -> str:
    return (ROOT / "Dockerfile").read_text()


@host_only
def test_image_copies_every_runtime_package_and_entrypoints():
    text = dockerfile()
    packages = sorted(
        p.name for p in ROOT.iterdir()
        if p.is_dir() and (p / "__init__.py").exists() and p.name != "tests"
    )
    assert {"broker", "data", "features", "intelligence", "notifications",
            "options", "risk", "signals"} <= set(packages)
    for package in packages:
        assert f"COPY {package} ./{package}" in text, f"{package} missing from image"
    assert "COPY scripts ./scripts" in text
    assert "COPY main.py config.py" in text
    assert "requirements.txt" in text


@host_only
def test_secrets_and_local_state_are_never_baked_into_the_image():
    text = dockerfile()
    assert ".env" not in text.replace(".env.example", "")
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    for pattern in (".env", ".venv/", "*.sqlite3", "logs/", ".git/"):
        assert pattern in ignore, f"{pattern} must be in .dockerignore"
    assert "!.env.example" in ignore


@host_only
def test_image_runs_unprivileged_with_exec_form_and_a_real_healthcheck():
    text = dockerfile()
    assert "USER engine" in text and "useradd" in text
    assert 'CMD ["python", "main.py"]' in text  # exec form: receives SIGTERM
    assert "HEALTHCHECK" in text and "scripts/healthcheck.py" in text
    assert "OPERATIONAL_DB_PATH=/data/operational.sqlite3" in text
    assert "LOG_DIR=/data/logs" in text
    assert text.startswith("# NIFTY") and "python:3.12" in text


@host_only
def test_compose_file_is_secure_persistent_and_publishes_no_ports():
    text = (ROOT / "docker-compose.yml").read_text()
    assert "env_file: .env" in text
    assert "engine-data:/data" in text and "restart: unless-stopped" in text
    assert "init: true" in text and "stop_grace_period" in text
    assert "read_only: true" in text and "cap_drop" in text
    assert "no-new-privileges" in text
    assert "ports:" not in text  # outbound-only service
    assert "OPERATIONAL_DB_PATH: /data/operational.sqlite3" in text
    assert "max-size" in text  # bounded container logs


# ------------------------------------- feed resilience (found by outage test)
def test_network_errors_become_typed_retryable_failures_not_raw_exceptions():
    """Regression: a requests ConnectionError used to escape and kill the
    feed thread during re-authorization after a network outage."""
    import requests

    from broker.upstox_client import UpstoxClient, _RequestsTransport
    from broker.websocket_client import FeedAuthError, authorize_feed_url

    calls: list[int] = []

    class OfflineSession:
        def get(self, url, params=None, timeout=None):
            calls.append(1)
            raise requests.exceptions.ConnectionError(
                "HTTPSConnectionPool(host='api.upstox.com'): token=SECRETVALUE"
            )

    transport = _RequestsTransport("access-token", 1.0)
    transport._session = OfflineSession()
    status, body = transport("GET", "https://api.upstox.com/v3/x", None)
    assert status == 0 and body["message"] == "network error (ConnectionError)"
    assert "SECRET" not in str(body)

    client = UpstoxClient("access-token", requester=transport, max_attempts=3,
                          backoff_base_seconds=0.0, sleep=lambda _s: None)
    with pytest.raises(UpstoxApiError) as raised:
        client.authorize_market_data_feed()
    assert raised.value.status_code == 0 and "SECRET" not in str(raised.value)
    assert len(calls) == 1 + 3  # one direct probe above + three bounded attempts
    with pytest.raises(FeedAuthError):  # the collector handles this and retries
        authorize_feed_url(client)


def test_unexpected_feed_error_never_kills_the_collector_thread():
    import asyncio

    from data.collector import MarketDataCollector

    attempts: list[int] = []

    def exploding_authorize():
        attempts.append(1)
        raise RuntimeError("unexpected bug")

    async def no_sleep(_seconds):
        return None

    collector = MarketDataCollector(
        instrument_keys=["NSE_INDEX|Nifty 50"], mode="full",
        authorize=exploding_authorize, socket_factory=lambda url: None,
        reconnect_base_seconds=0.0, reconnect_max_attempts=3,
        async_sleep=no_sleep,
    )
    import threading

    asyncio.run(collector.run_async(threading.Event()))  # returns, does not raise
    health = collector.health_snapshot()
    assert len(attempts) == 3 and health["stats"]["unexpected_errors"] == 3
    assert health["reconnect_exhausted"] is True and health["connection_state"] == "STOPPED"


def test_engine_exits_for_restart_when_the_feed_thread_is_gone(
    run_config, monkeypatch, telegram_outbox
):
    """The engine must not keep running (and looking healthy) without a feed."""
    from data.operational_store import OperationalStore

    class FakeIndex:
        instrument_key = "NSE_INDEX|Nifty 50"

    class FakeUniverse:
        underlying_index = FakeIndex()
        monitoring_instrument_keys = ["NSE_FO|1"]
        monitored_contracts = ()
        expiry = datetime.date.today() + datetime.timedelta(days=7)
        available_expiries = ()
        skipped_expiries = ()
        atm_strike = 26000.0
        strike_interval = 50.0

        def summary(self):
            return {}

        def is_tradable(self, now):
            return True

        def expected_expiry(self, now):
            return self.expiry

    class DeadFeed:
        def run(self, stop):  # returns at once: the thread is dead
            return None

        def attach_observer(self, callback):
            return None

        def segment_status(self, segment):
            return None

        def connection_state(self):
            return "STOPPED"

        def note_market_statuses(self, statuses):
            return None

        def health_snapshot(self):
            return {"reconnect_exhausted": True}

    monkeypatch.setattr(app_main.instruments, "discover_universe", lambda **kw: FakeUniverse())
    monkeypatch.setattr(app_main.MarketDataCollector, "live",
                        classmethod(lambda cls, **kw: DeadFeed()))
    monkeypatch.setattr(app_main, "LOOP_INTERVAL_SECONDS", 0.05)

    assert app_main.run(run_config) == app_main.EXIT_FEED_STOPPED == 6
    assert not os.path.exists(os.path.join(run_config.log_dir, app_main.HEARTBEAT_FILENAME))
    store = OperationalStore(run_config.database_path)
    events = [e["event_type"] for e in store.data_quality_events()]
    assert "FEED_COLLECTOR_STOPPED" in events and "ENGINE_STOPPED" in events
    store.close()
    # The stop is announced on Telegram, with the right reason, before exit.
    stopped = [m for m in telegram_outbox if "ENGINE STOPPED" in m]
    assert len(stopped) == 1
    assert "Market-data feed stopped after repeated reconnect failures" in stopped[0]
    assert "Signals today: 0/2" in stopped[0]
