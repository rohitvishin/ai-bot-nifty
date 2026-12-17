"""Market-data collector tests (Phase 2) with fully mocked feed sockets."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import threading
from zoneinfo import ZoneInfo

import pytest

from broker.protobuf import market_data_feed_v3_pb2 as pb
from broker.websocket_client import (
    FeedAuthError,
    FeedDisconnectedError,
    build_subscription_message,
    chunk_keys,
)
from data.collector import MarketDataCollector

ZONE = ZoneInfo("Asia/Kolkata")
NOW = dt.datetime(2026, 12, 14, 10, 0, 0, tzinfo=ZONE)


class FakeClock:
    def __init__(self):
        self.current = NOW

    def __call__(self):
        return self.current


class FakeSleep:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def feed_frame(key: str, ltp: float, ltt: int) -> bytes:
    response = pb.FeedResponse()
    response.type = pb.Type.live_feed
    feed = response.feeds[key]
    feed.fullFeed.marketFF.ltpc.ltp = ltp
    feed.fullFeed.marketFF.ltpc.ltt = ltt
    feed.fullFeed.marketFF.ltpc.ltq = 10
    return response.SerializeToString()


def market_info_frame() -> bytes:
    response = pb.FeedResponse()
    response.type = pb.Type.market_info
    response.marketInfo.segmentStatus["NSE_FO"] = pb.NORMAL_OPEN
    return response.SerializeToString()


class FakeSocket:
    """Scripted socket: sends recorded, receive script per connection."""

    def __init__(self, scripts_per_connection, sent_sink):
        self.scripts_per_connection = list(scripts_per_connection)
        self.sent_sink = sent_sink
        self.script: list = []
        self.closed = False

    async def connect(self):
        self.script = list(self.scripts_per_connection.pop(0)) if self.scripts_per_connection else []

    async def send(self, payload: bytes):
        self.sent_sink.append(json.loads(payload.decode("utf-8")))

    async def recv(self) -> bytes:
        if not self.script:
            # Block-ish: collector recv timeout will poll stop event.
            await asyncio.sleep(0.05)
            raise FeedDisconnectedError("script drained")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if item == "DISCONNECT":
            raise FeedDisconnectedError("scripted disconnect")
        return item

    async def close(self):
        self.closed = True


def build_collector(socket, clock, sleeps=None, **overrides):
    params = dict(
        instrument_keys=["NSE_INDEX|Nifty 50", "NSE_FO:CE1", "NSE_FO:PE1"],
        mode="full",
        authorize=lambda: "wss://feed/authorized",
        socket_factory=lambda url: socket,
        stale_after_seconds=15,
        chunk_size=500,
        reconnect_base_seconds=0.0,
        reconnect_max_attempts=1,
        recv_timeout_seconds=0.2,
        clock=clock,
        async_sleep=sleeps or FakeSleep(),
    )
    params.update(overrides)
    return MarketDataCollector(**params)


def run_until(stop, collector):
    asyncio.run(collector.run_async(stop))


def test_subscribe_message_shape_and_mode_validation():
    payload = build_subscription_message("guid-1", "full", ["A", "B"])
    decoded = json.loads(payload.decode())
    assert decoded == {
        "guid": "guid-1",
        "method": "sub",
        "data": {"mode": "full", "instrumentKeys": ["A", "B"]},
    }
    with pytest.raises(ValueError):
        build_subscription_message("g", "full_d30", ["A"])
    with pytest.raises(ValueError):
        build_subscription_message("g", "full", [])


def test_chunk_keys_respects_chunk_size_and_dedupes():
    chunks = chunk_keys(["A", "A", "B", "C", "D"], 2)
    assert chunks == [["A", "B"], ["C", "D"]]
    with pytest.raises(ValueError):
        chunk_keys(["A"], 0)


def test_collector_requires_keys():
    with pytest.raises(ValueError):
        MarketDataCollector(instrument_keys=[])


def test_duplicate_and_out_of_order_updates_are_rejected():
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[
            feed_frame("NSE_FO:CE1", 10.0, 1000),
            feed_frame("NSE_FO:CE1", 10.0, 1000),   # duplicate LTT
            feed_frame("NSE_FO:CE1", 9.5, 900),     # older LTT
            feed_frame("NSE_FO:CE1", 10.5, 1100),   # newer LTT
        ]],
        sent,
    )
    collector = build_collector(socket, clock)
    stop = threading.Event()
    run_until(stop, collector)

    quote = collector.quote("NSE_FO:CE1")
    assert quote is not None
    assert quote.ltp == 10.5
    assert quote.exchange_ts_ms == 1100
    stats = collector.health_snapshot()["stats"]
    assert stats["duplicates"] == 1
    assert stats["out_of_order"] == 1
    assert stats["quote_updates"] == 4
    assert stats["frames"] == 4


def test_malformed_frames_are_counted_without_crashing():
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[b"garbage-not-proto", b"", market_info_frame(), feed_frame("NSE_FO:PE1", 3.0, 5)]],
        sent,
    )
    collector = build_collector(socket, clock)
    stop = threading.Event()
    run_until(stop, collector)
    health = collector.health_snapshot()
    assert health["stats"]["malformed_frames"] == 2
    assert health["stats"]["frames"] == 2
    assert health["stats"]["market_info_frames"] == 1
    assert health["segment_statuses"] == {"NSE_FO": "NORMAL_OPEN"}
    assert collector.quote("NSE_FO:PE1").ltp == 3.0


def test_stale_keys_detected_individually_via_clock():
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[feed_frame("NSE_INDEX|Nifty 50", 1.0, 1), feed_frame("NSE_FO:CE1", 2.0, 2)]],
        sent,
    )
    collector = build_collector(socket, clock)
    stop = threading.Event()
    run_until(stop, collector)
    # Freshen only the index late in the window so it is not stale at +60s.
    collector.apply_frame_fields(
        {"NSE_INDEX|Nifty 50": {"ltp": 1.5, "exchange_ts_ms": 3}},
        clock.current + dt.timedelta(seconds=50),
    )
    clock.current = clock.current + dt.timedelta(seconds=60)
    health = collector.health_snapshot()
    assert health["stale_instrument_keys"] == ["NSE_FO:CE1"]
    assert health["quotes_stored"] == 2
    assert health["expected_subscriptions"] == 3


def test_subscription_verification_counts_expected_keys_only():
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[
            feed_frame("NSE_INDEX|Nifty 50", 1.0, 1),
            feed_frame("NSE_FO:UNKNOWN", 2.0, 2),
            feed_frame("NSE_FO:CE1", 3.0, 3),
        ]],
        sent,
    )
    collector = build_collector(socket, clock)
    stop = threading.Event()
    run_until(stop, collector)
    health = collector.health_snapshot()
    assert health["verified_subscriptions"] == 2  # unknown key not counted
    assert health["expected_subscriptions"] == 3


def test_reconnect_reauthorizes_resubscribes_and_restores_verification():
    clock = FakeClock()
    sent: list[dict] = []
    auth_calls: list[str] = []
    socket1 = FakeSocket(
        [[
            market_info_frame(),
            feed_frame("NSE_INDEX|Nifty 50", 1.0, 1),
            feed_frame("NSE_FO:CE1", 2.0, 2),
            "DISCONNECT",
        ]],
        sent,
    )
    socket2 = FakeSocket(
        [[
            feed_frame("NSE_INDEX|Nifty 50", 1.1, 11),
            feed_frame("NSE_FO:CE1", 2.1, 12),
            feed_frame("NSE_FO:PE1", 3.1, 13),
        ]],
        sent,
    )
    sockets = [socket1, socket2]
    collector = build_collector(
        socket1, clock, reconnect_base_seconds=0.0
    )
    collector._authorize = lambda: (auth_calls.append("auth") or "wss://feed/2")
    collector._socket_factory = lambda url: sockets.pop(0) if len(sockets) > 1 else socket2
    stop = threading.Event()
    run_until(stop, collector)

    health = collector.health_snapshot()
    assert health["connection_state"] == "STOPPED"
    stats = health["stats"]
    assert stats["connect_count"] >= 2
    assert stats["disconnect_count"] >= 1
    assert stats["reconnect_attempts"] >= 1
    # Subscription sends happened for every connection, full key set each.
    subscribe_messages = [m for m in sent if m["method"] == "sub"]
    assert len(subscribe_messages) >= 2
    for message in subscribe_messages:
        assert message["data"]["mode"] == "full"
        assert len(message["data"]["instrumentKeys"]) == 3
    # Verification reset per connection and re-attained from live frames.
    assert health["verified_subscriptions"] == 3
    assert auth_calls, "reauthorization must happen for each connection"
    # Quote store merged updates across connections (newest LTT kept).
    assert collector.quote("NSE_FO:CE1").ltp == 2.1


def test_reconnect_backoff_is_bounded_and_exponential():
    clock = FakeClock()
    sleeps = FakeSleep()
    sent: list[dict] = []
    socket = FakeSocket([[]], sent)
    collector = build_collector(
        socket, clock, sleeps=sleeps,
        reconnect_base_seconds=1.0, reconnect_max_attempts=3,
    )

    def always_failing_authorize():
        raise FeedAuthError("auth down")

    collector._authorize = always_failing_authorize
    stop = threading.Event()
    run_until(stop, collector)
    health = collector.health_snapshot()
    assert health["connection_state"] == "STOPPED"
    assert health["reconnect_exhausted"] is True
    assert health["stats"]["auth_failures"] == 3
    assert sleeps.calls == [2.0, 4.0]  # exponential; final attempt stops


def test_live_classmethod_wires_real_transport_pieces():
    class StubRest:
        def authorize_market_data_feed(self):
            return "wss://live/feed"

    collector = MarketDataCollector.live(
        rest_client=StubRest(),
        instrument_keys=["NSE_INDEX|Nifty 50"],
        mode="full",
        stale_after_seconds=10,
        chunk_size=100,
        reconnect_base_seconds=1.0,
        reconnect_max_attempts=2,
    )
    assert collector.health_snapshot()["expected_subscriptions"] == 1


def test_observers_receive_only_accepted_updates():
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[
            feed_frame("NSE_FO:CE1", 10.0, 1000),
            feed_frame("NSE_FO:CE1", 10.0, 1000),   # duplicate
            feed_frame("NSE_FO:CE1", 9.5, 900),     # out-of-order
            feed_frame("NSE_FO:PE1", 3.0, 2000),
        ]],
        sent,
    )
    collector = build_collector(socket, clock)
    events: list[tuple[str, dict]] = []
    collector.attach_observer(lambda key, fields: events.append((key, fields)))
    stop = threading.Event()
    run_until(stop, collector)

    assert [(key, fields["ltp"]) for key, fields in events] == [
        ("NSE_FO:CE1", 10.0),
        ("NSE_FO:PE1", 3.0),
    ]
    assert all("exchange_ts_ms" in fields for _, fields in events)
    age = collector.quote_age_seconds("NSE_FO:CE1")
    assert age is not None and age >= 0.0
    assert collector.quote_age_seconds("NSE_FO:UNKNOWN") is None


def test_faulty_observer_never_stops_the_feed_and_is_counted():
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[feed_frame("NSE_FO:CE1", 10.0, 1000), feed_frame("NSE_FO:CE1", 11.0, 2000)]],
        sent,
    )
    collector = build_collector(socket, clock)
    seen: list[float] = []

    def broken(key, fields):
        raise RuntimeError("consumer bug")

    collector.attach_observer(broken)
    collector.attach_observer(lambda key, fields: seen.append(fields["ltp"]))
    run_until(threading.Event(), collector)
    assert seen == [10.0, 11.0]  # later observers and later frames still processed
    assert collector.quote("NSE_FO:CE1").ltp == 11.0
    assert collector.health_snapshot()["stats"]["observer_errors"] == 2


def test_observers_can_call_back_into_the_collector_without_deadlock():
    """Regression: observers once ran while the collector lock was held."""
    clock = FakeClock()
    sent: list[dict] = []
    socket = FakeSocket(
        [[market_info_frame(), feed_frame("NSE_FO:CE1", 10.0, 1000)]], sent
    )
    collector = build_collector(socket, clock)
    observed: list[tuple] = []

    def observer(key, fields):
        observed.append((
            collector.quote(key).ltp,
            collector.segment_status("NSE_FO"),
            collector.quote_age_seconds(key),
            collector.connection_state(),
        ))

    collector.attach_observer(observer)
    worker = threading.Thread(target=run_until, args=(threading.Event(), collector))
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "collector deadlocked inside an observer callback"
    assert observed and observed[0][0] == 10.0 and observed[0][1] == "NORMAL_OPEN"


# --- Daily feed pause window ---

PAUSE = ("20:00", "08:00")


def at(hour, minute=0, second=0):
    return dt.datetime(2026, 12, 14, hour, minute, second, tzinfo=ZONE)


class ClockSleep(FakeSleep):
    """Sleep that advances the fake clock and records the collector state."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.collector = None
        self.states: list[str] = []

    async def __call__(self, seconds: float) -> None:
        await super().__call__(seconds)
        if self.collector is not None:
            self.states.append(self.collector.health_snapshot()["connection_state"])
        self.clock.current += dt.timedelta(seconds=seconds)


def test_pause_window_blocks_connections_until_it_ends():
    clock = FakeClock()
    clock.current = at(7, 59, 50)
    sleeps = ClockSleep(clock)
    sent: list[dict] = []
    socket = FakeSocket([[feed_frame("NSE_INDEX|Nifty 50", 1.0, 1)]], sent)
    auth_times: list[dt.datetime] = []
    collector = build_collector(socket, clock, sleeps=sleeps, pause_window=PAUSE)
    sleeps.collector = collector
    collector._authorize = lambda: (auth_times.append(clock.current) or "wss://feed")
    run_until(threading.Event(), collector)
    assert auth_times, "feed must connect once the window ends"
    assert min(auth_times) >= at(8, 0, 0)
    assert sleeps.states[:5] == ["PAUSED"] * 5
    # Waiting out the pause is not a failure.
    assert collector.health_snapshot()["stats"]["auth_failures"] == 0


def test_pause_window_start_closes_a_live_connection_and_resumes_later():
    clock = FakeClock()
    clock.current = at(19, 59, 59)
    sleeps = ClockSleep(clock)
    sent: list[dict] = []

    class PausingSocket(FakeSocket):
        async def recv(self) -> bytes:
            frame = await super().recv()
            clock.current = at(20, 0, 1)  # the window opens mid-stream
            return frame

    socket1 = PausingSocket(
        [[feed_frame("NSE_INDEX|Nifty 50", 1.0, 1), feed_frame("NSE_FO:CE1", 2.0, 2)]],
        sent,
    )
    socket2 = FakeSocket([[feed_frame("NSE_INDEX|Nifty 50", 1.5, 11)]], sent)
    sockets = [socket1, socket2]

    class FastForward(ClockSleep):
        async def __call__(self, seconds: float) -> None:
            await super().__call__(seconds)
            if self.clock.current.hour == 20:
                self.clock.current = at(8, 0, 0) + dt.timedelta(days=1)

    sleeps = FastForward(clock)
    collector = build_collector(socket1, clock, sleeps=sleeps, pause_window=PAUSE)
    sleeps.collector = collector
    collector._socket_factory = lambda url: sockets.pop(0) if len(sockets) > 1 else socket2
    run_until(threading.Event(), collector)
    assert socket1.closed
    assert "PAUSED" in sleeps.states
    assert collector.health_snapshot()["stats"]["connect_count"] >= 2
    assert collector.quote("NSE_INDEX|Nifty 50").ltp == 1.5


def test_stop_request_during_pause_exits_without_connecting():
    clock = FakeClock()
    clock.current = at(23, 0, 0)
    stop = threading.Event()

    class StopOnSleep(FakeSleep):
        async def __call__(self, seconds: float) -> None:
            await super().__call__(seconds)
            stop.set()

    auth_calls: list[str] = []
    collector = build_collector(
        FakeSocket([[]], []), clock, sleeps=StopOnSleep(), pause_window=PAUSE
    )
    collector._authorize = lambda: (auth_calls.append("auth") or "wss://feed")
    run_until(stop, collector)
    assert auth_calls == []
    assert collector.health_snapshot()["connection_state"] == "STOPPED"


def test_pause_does_not_consume_reconnect_attempts():
    clock = FakeClock()
    clock.current = at(23, 0, 0)

    class FastForward(ClockSleep):
        async def __call__(self, seconds: float) -> None:
            await super().__call__(seconds)
            self.clock.current = at(9, 0, 0) + dt.timedelta(days=1)

    sleeps = FastForward(clock)
    collector = build_collector(
        FakeSocket([[]], []), clock, sleeps=sleeps, pause_window=PAUSE,
        reconnect_max_attempts=1,
    )
    run_until(threading.Event(), collector)
    health = collector.health_snapshot()
    assert health["stats"]["reconnect_attempts"] <= 1
    assert health["reconnect_exhausted"] is True


def test_live_factory_passes_the_pause_window_to_the_collector():
    """Regression: live() accepted pause_window but never forwarded it."""
    class NeverAuthorize:
        def authorize_market_data_feed(self):
            raise AssertionError("must not authorize during the pause window")

    collector = MarketDataCollector.live(
        rest_client=NeverAuthorize(), instrument_keys=["NSE_INDEX|Nifty 50"],
        mode="full", stale_after_seconds=15, chunk_size=500,
        reconnect_base_seconds=0.0, reconnect_max_attempts=1,
        pause_window=PAUSE,
    )
    assert collector._pause_window == PAUSE
    collector._clock = lambda: at(20, 30)
    stop = threading.Event()

    class StopOnSleep(FakeSleep):
        async def __call__(self, seconds: float) -> None:
            await super().__call__(seconds)
            stop.set()

    collector._sleep = StopOnSleep()
    run_until(stop, collector)
    health = collector.health_snapshot()
    assert health["stats"]["unexpected_errors"] == 0
    assert health["stats"]["connect_count"] == 0
