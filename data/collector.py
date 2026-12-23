"""Live market-data collector orchestration for the Upstox v3 feed.

Phase 2 behaviour:
- Connect via a freshly authorized single-use URL, subscribe in chunks to
  the NIFTY index plus the option-universe instrument keys.
- Decode protobuf frames, merge supplied fields into in-memory Quote objects,
  and keep per-instrument local receive timestamps.
- Reject duplicates (same exchange LTT) and out-of-order updates (older
  exchange LTT) with counters; count malformed frames without crashing.
- Reconnect with bounded exponential backoff, re-authorizing the URL each
  time (the code is single-use), re-subscribing, and re-verifying that
  subscribed instruments actually deliver data on the new connection.
- Nothing here persists market data; the only outputs are in-memory quotes,
  counters and health snapshots.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import enum
import logging
import threading
import typing
import uuid
from zoneinfo import ZoneInfo

from broker.upstox_client import UpstoxClient
from broker.websocket_client import (
    FeedAuthError,
    FeedDisconnectedError,
    WebsocketsFeedSocket,
    authorize_feed_url,
    build_subscription_message,
    build_unsubscription_message,
    chunk_keys,
)
from data.feed_window import in_window
from data.normalizer import FrameDecodeError, Quote, decode_feed_frame

logger = logging.getLogger("nifty-signal-engine.collector")
# While paused the loop wakes this often to check the clock and stop request.
PAUSE_POLL_SECONDS = 2.0


class CollectorState(enum.Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"


class MarketDataCollector:
    """Manages one live feed connection lifecycle and the quote store."""

    def __init__(
        self,
        instrument_keys: list[str],
        mode: str = "full",
        authorize: typing.Callable[[], str] | None = None,
        socket_factory: typing.Callable[[str], typing.Any] | None = None,
        stale_after_seconds: float = 15.0,
        chunk_size: int = 500,
        reconnect_base_seconds: float = 1.0,
        reconnect_max_attempts: int = 10,
        recv_timeout_seconds: float = 1.0,
        guid_factory: typing.Callable[[], str] | None = None,
        clock: typing.Callable[[], dt.datetime] | None = None,
        async_sleep: typing.Callable[[float], typing.Awaitable[None]] | None = None,
        pause_window: tuple[str, str] | None = None,
    ):
        if not instrument_keys:
            raise ValueError("collector requires at least one instrument key")
        self._keys = list(dict.fromkeys(instrument_keys))
        self._mode = mode
        self._authorize = authorize
        self._socket_factory = socket_factory
        self._stale_after = stale_after_seconds
        self._chunk_size = chunk_size
        self._reconnect_base = reconnect_base_seconds
        self._reconnect_max = reconnect_max_attempts
        self._recv_timeout = recv_timeout_seconds
        self._guid_factory = guid_factory or (lambda: uuid.uuid4().hex)
        self._clock = clock or (lambda: dt.datetime.now(ZoneInfo("Asia/Kolkata")))
        self._sleep = async_sleep or asyncio.sleep
        # Daily (start, end) "HH:MM" window, exchange time, during which the
        # feed is deliberately not connected. None disables pausing.
        self._pause_window = pause_window

        self._state = CollectorState.DISCONNECTED
        self._connected_since: dt.datetime | None = None
        self._expected_keys: set[str] = set(self._keys)
        # Subscription changes requested while connected; applied by the recv
        # loop (which owns the socket). A reconnect subscribes to the full
        # current key set, so anything still pending then is discarded.
        self._pending_subscribe: list[str] = []
        self._pending_unsubscribe: list[str] = []
        self._verified_keys: set[str] = set()
        self._connection_verified_keys: set[str] = set()
        self._quotes: dict[str, Quote] = {}
        self._last_update: dict[str, dt.datetime] = {}
        self._segment_statuses: dict[str, str] = {}
        self._last_frame_at: dt.datetime | None = None
        self._stats = {
            "connect_count": 0,
            "disconnect_count": 0,
            "auth_failures": 0,
            "frames": 0,
            "market_info_frames": 0,
            "quote_updates": 0,
            "duplicates": 0,
            "out_of_order": 0,
            "malformed_frames": 0,
            "reconnect_attempts": 0,
            "observer_errors": 0,
            "unexpected_errors": 0,
        }
        self._reconnect_exhausted = False
        self._lock = threading.Lock()
        self._observers: list[typing.Callable[[str, dict], None]] = []

    # ------------------------------------------------------------------ live factory
    @classmethod
    def live(
        cls,
        rest_client: UpstoxClient,
        instrument_keys: list[str],
        mode: str,
        stale_after_seconds: float,
        chunk_size: int,
        reconnect_base_seconds: float,
        reconnect_max_attempts: int,
        timezone_name: str = "Asia/Kolkata",
        pause_window: tuple[str, str] | None = None,
    ) -> "MarketDataCollector":
        zone = ZoneInfo(timezone_name)
        return cls(
            instrument_keys=instrument_keys,
            mode=mode,
            authorize=lambda: authorize_feed_url(rest_client),
            socket_factory=lambda url: WebsocketsFeedSocket(url),
            stale_after_seconds=stale_after_seconds,
            chunk_size=chunk_size,
            reconnect_base_seconds=reconnect_base_seconds,
            reconnect_max_attempts=reconnect_max_attempts,
            clock=lambda: dt.datetime.now(zone),
            pause_window=pause_window,
        )

    # ------------------------------------------------------------------ store access
    def attach_observer(
        self, callback: typing.Callable[[str, dict], None]
    ) -> None:
        """Register a synchronous observer for accepted quote updates."""
        with self._lock:
            self._observers.append(callback)

    def segment_status(self, segment: str) -> str | None:
        """Latest feed-reported market status for a segment (e.g. NSE_FO)."""
        with self._lock:
            return self._segment_statuses.get(segment)

    def connection_state(self) -> str:
        with self._lock:
            return self._state.value

    def quote_age_seconds(self, instrument_key: str) -> float | None:
        with self._lock:
            last_update = self._last_update.get(instrument_key)
            if last_update is None:
                return None
            return (self._clock() - last_update).total_seconds()

    def quote(self, instrument_key: str) -> Quote | None:
        with self._lock:
            return self._quotes.get(instrument_key)

    def apply_frame_fields(
        self,
        updates: dict[str, dict[str, typing.Any]],
        receive_ts: dt.datetime,
    ) -> None:
        """Merge decoded feed updates with duplicate/order accounting."""
        observers = list(self._observers)
        delivered: list[tuple[str, dict]] = []
        with self._lock:
            for key, fields in updates.items():
                self._stats["quote_updates"] += 1
                stored = self._quotes.get(key)
                new_ts = fields.get("exchange_ts_ms")
                if stored is not None and new_ts is not None:
                    if stored.exchange_ts_ms is not None:
                        if new_ts == stored.exchange_ts_ms:
                            self._stats["duplicates"] += 1
                            continue
                        if new_ts < stored.exchange_ts_ms:
                            self._stats["out_of_order"] += 1
                            continue
                base = stored or Quote(instrument_key=key)
                self._quotes[key] = base.merge(fields, receive_ts)
                self._last_update[key] = receive_ts
                if key in self._expected_keys:
                    self._verified_keys.add(key)
                    self._connection_verified_keys.add(key)
                delivered.append((key, fields))
        # Observers run OUTSIDE the lock so they may safely call back into the
        # collector (quote(), segment_status(), ...) without deadlocking.
        for key, fields in delivered:
            for observer in observers:
                try:
                    observer(key, fields)
                except Exception:
                    # A faulty consumer must never kill the feed thread.
                    with self._lock:
                        self._stats["observer_errors"] += 1

    def instrument_keys(self) -> list[str]:
        """The instrument keys the feed is (or will be) subscribed to."""
        with self._lock:
            return list(self._keys)

    def update_instrument_keys(self, instrument_keys: list[str]) -> tuple[list[str], list[str]]:
        """Change the subscription set; returns (added, removed) keys.

        Safe to call from any thread. While connected, the recv loop sends the
        unsub/sub messages within about one receive timeout; while paused or
        reconnecting nothing is sent, the next connection simply subscribes to
        the new set. Quotes of removed keys are dropped so they cannot show up
        as stale instruments or be mistaken for live prices.
        """
        new_keys = list(dict.fromkeys(instrument_keys))
        if not new_keys:
            raise ValueError("collector requires at least one instrument key")
        new_set = set(new_keys)
        with self._lock:
            old_set = set(self._keys)
            added = [key for key in new_keys if key not in old_set]
            removed = [key for key in self._keys if key not in new_set]
            self._keys = new_keys
            self._expected_keys = new_set
            self._verified_keys &= new_set
            self._connection_verified_keys &= new_set
            for key in removed:
                self._quotes.pop(key, None)
                self._last_update.pop(key, None)
            if self._state == CollectorState.CONNECTED:
                self._pending_unsubscribe = [
                    key for key in dict.fromkeys(self._pending_unsubscribe + removed)
                    if key not in new_set
                ]
                self._pending_subscribe = [
                    key for key in dict.fromkeys(self._pending_subscribe + added)
                    if key in new_set
                ]
                # a key removed then re-added before being sent needs no message
                self._pending_unsubscribe = [
                    key for key in self._pending_unsubscribe if key not in new_set
                ]
        if added or removed:
            logger.info(
                "Feed subscriptions updated: +%d / -%d keys (now %d)",
                len(added), len(removed), len(new_keys),
            )
        return added, removed

    def note_market_statuses(self, statuses: dict[str, str]) -> None:
        with self._lock:
            self._segment_statuses.update(statuses)

    # ------------------------------------------------------------------ health
    def health_snapshot(self) -> dict[str, typing.Any]:
        now = self._clock()
        with self._lock:
            stale_keys: list[str] = []
            for key, last_update in self._last_update.items():
                if (now - last_update).total_seconds() > self._stale_after:
                    stale_keys.append(key)
            return {
                "connection_state": self._state.value,
                "connected_since": (
                    self._connected_since.isoformat()
                    if self._connected_since
                    else None
                ),
                "uptime_seconds": (
                    round((now - self._connected_since).total_seconds(), 1)
                    if self._connected_since
                    else None
                ),
                "last_frame_age_seconds": (
                    round((now - self._last_frame_at).total_seconds(), 1)
                    if self._last_frame_at
                    else None
                ),
                "expected_subscriptions": len(self._expected_keys),
                "verified_subscriptions": len(self._verified_keys),
                "connection_verified_subscriptions": len(
                    self._connection_verified_keys
                ),
                "quotes_stored": len(self._quotes),
                "stale_after_seconds": self._stale_after,
                "stale_instrument_keys": sorted(stale_keys),
                "segment_statuses": dict(self._segment_statuses),
                "stats": dict(self._stats),
                "reconnect_exhausted": self._reconnect_exhausted,
            }

    # ------------------------------------------------------------------ run loop
    def run(self, stop_event: threading.Event) -> None:
        asyncio.run(self.run_async(stop_event))

    def _paused_now(self) -> bool:
        if self._pause_window is None:
            return False
        start, end = self._pause_window
        return in_window(self._clock().strftime("%H:%M"), start, end)

    async def _wait_for_pause_end(
        self, stop_event: asyncio.Event | threading.Event
    ) -> None:
        self._set_state(CollectorState.PAUSED)
        start, end = self._pause_window or ("?", "?")
        logger.info(
            "Feed paused until %s (daily pause window %s-%s); no connection "
            "attempts are made meanwhile.", end, start, end,
        )
        while self._paused_now() and not _stop_requested(stop_event):
            await self._sleep(PAUSE_POLL_SECONDS)
        if not _stop_requested(stop_event):
            logger.info("Feed pause window ended; reconnecting.")

    async def run_async(self, stop_event: asyncio.Event | threading.Event) -> None:
        attempt = 0
        while not _stop_requested(stop_event):
            if self._paused_now():
                attempt = 0
                await self._wait_for_pause_end(stop_event)
                continue
            socket: typing.Any = None
            progress: set[str] = set()
            try:
                self._set_state(CollectorState.CONNECTING)
                if self._authorize is None or self._socket_factory is None:
                    raise RuntimeError(
                        "collector lacks authorize/socket wiring"
                    )
                url = self._authorize()
                socket = self._socket_factory(url)
                await socket.connect()
                self._set_state(CollectorState.CONNECTED)
                with self._lock:
                    self._stats["connect_count"] += 1
                    self._connected_since = self._clock()
                    self._connection_verified_keys = set()
                await self._subscribe(socket)
                await self._recv_loop(socket, stop_event, progress)
            except FeedAuthError:
                with self._lock:
                    self._stats["auth_failures"] += 1
            except FeedDisconnectedError:
                pass
            except Exception:
                # Defence in depth: an unexpected error must never kill the
                # feed thread silently. Log it and retry with backoff like any
                # other connection failure.
                logger.exception("Unexpected feed error; will reconnect")
                with self._lock:
                    self._stats["unexpected_errors"] += 1
            finally:
                made_progress = bool(progress)
                if socket is not None:
                    await socket.close()
                with self._lock:
                    if self._state == CollectorState.CONNECTED:
                        self._stats["disconnect_count"] += 1

            if _stop_requested(stop_event):
                break
            if self._paused_now():
                # Deliberate pause, not a failure: no backoff, no attempt count.
                attempt = 0
                continue

            attempt = 0 if made_progress else attempt + 1
            with self._lock:
                self._stats["reconnect_attempts"] += 1
            if attempt >= self._reconnect_max:
                with self._lock:
                    self._reconnect_exhausted = True
                self._set_state(CollectorState.STOPPED)
                return
            self._set_state(CollectorState.RECONNECTING)
            await self._sleep(min(self._reconnect_base * (2 ** attempt), 30.0))
        self._set_state(CollectorState.STOPPED)

    async def _sync_subscriptions(self, socket: typing.Any) -> None:
        """Send queued unsub/sub changes on the live socket."""
        with self._lock:
            unsub, sub = self._pending_unsubscribe, self._pending_subscribe
            self._pending_unsubscribe, self._pending_subscribe = [], []
        for chunk in chunk_keys(unsub, self._chunk_size) if unsub else []:
            await socket.send(build_unsubscription_message(self._guid_factory(), chunk))
        for chunk in chunk_keys(sub, self._chunk_size) if sub else []:
            await socket.send(
                build_subscription_message(self._guid_factory(), self._mode, chunk)
            )

    async def _subscribe(self, socket: typing.Any) -> None:
        with self._lock:
            # the full current set is sent below; queued deltas are redundant
            self._pending_unsubscribe, self._pending_subscribe = [], []
        for chunk in chunk_keys(self._keys, self._chunk_size):
            message = build_subscription_message(
                self._guid_factory(), self._mode, chunk
            )
            await socket.send(message)

    async def _recv_loop(
        self, socket: typing.Any, stop_event: typing.Any, progress: set[str]
    ) -> None:
        while not _stop_requested(stop_event):
            if self._paused_now():
                return
            if self._pending_subscribe or self._pending_unsubscribe:
                await self._sync_subscriptions(socket)
            try:
                raw = await asyncio.wait_for(
                    socket.recv(), timeout=self._recv_timeout
                )
            except asyncio.TimeoutError:
                continue
            except FeedDisconnectedError:
                raise
            try:
                frame = decode_feed_frame(raw)
            except FrameDecodeError:
                with self._lock:
                    self._stats["malformed_frames"] += 1
                continue
            now = self._clock()
            with self._lock:
                self._stats["frames"] += 1
                self._last_frame_at = now
            progress.add("frame")
            if frame.frame_type == "market_info":
                with self._lock:
                    self._stats["market_info_frames"] += 1
                if frame.segment_statuses:
                    self.note_market_statuses(frame.segment_statuses)
            if frame.updates:
                self.apply_frame_fields(frame.updates, now)


    def _set_state(self, state: CollectorState) -> None:
        with self._lock:
            self._state = state


def _stop_requested(stop_event: typing.Any) -> bool:
    is_set = getattr(stop_event, "is_set", None)
    if callable(is_set):
        return bool(stop_event.is_set())
    return bool(stop_event)
