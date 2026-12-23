"""Upstox market-data WebSocket client (v3 feed).

Verified against current official documentation and Upstox's public v3
example client (reviewed 2026-12-13):

- Authorized single-use URL: GET /v3/feed/market-data-feed/authorize
  (Bearer token) -> data.authorized_redirect_uri.
- Frames are protobuf-encoded FeedResponse messages; schema and generated
  bindings are vendored in broker/protobuf.
- Subscription request (UTF-8 JSON text frame):
    {"guid": <id>, "method": "sub",
     "data": {"mode": "ltpc"|"full", "instrumentKeys": [...]}}
- Server sends heartbeat pings; the websockets library answers pongs.
- Standard users: max 2 concurrent connections; 'full' mode caps at 2000
  instrument keys per connection (we subscribe ~63 keys).

This module keeps every broker-specific transport detail in one place and
exposes injectable pieces (authorizer, socket factory) so the collector and
its tests never touch the network.
"""

from __future__ import annotations

import typing

import websockets

from broker.upstox_client import UpstoxApiError, UpstoxClient

FEED_MODES = ("ltpc", "full")


class FeedAuthError(Exception):
    """A market-data feed URL could not be authorized."""


class FeedDisconnectedError(Exception):
    """The feed socket closed or failed; reconnect handling applies."""


def authorize_feed_url(rest_client: UpstoxClient) -> str:
    """Fetch a fresh single-use authorized feed URL (code is single-use)."""
    try:
        return rest_client.authorize_market_data_feed()
    except UpstoxApiError as exc:
        raise FeedAuthError(
            f"could not authorize the market-data feed: {exc}"
        ) from exc


class WebsocketsFeedSocket:
    """Thin async socket over websockets for the authorized feed URL."""

    def __init__(self, url: str):
        self._url = url
        self._ws: typing.Any = None

    async def connect(self) -> None:
        try:
            self._ws = await websockets.connect(self._url, open_timeout=15)
        except Exception as exc:  # connection/SSL failures -> reconnect path
            raise FeedDisconnectedError(f"feed connect failed: {exc}") from exc

    async def send(self, payload: bytes) -> None:
        try:
            await self._ws.send(payload)
        except Exception as exc:
            raise FeedDisconnectedError(f"feed send failed: {exc}") from exc

    async def recv(self) -> bytes:
        try:
            message = await self._ws.recv()
        except Exception as exc:
            raise FeedDisconnectedError(f"feed receive failed: {exc}") from exc
        if isinstance(message, str):
            message = message.encode("utf-8")
        return typing.cast(bytes, message)

    async def close(self) -> None:
        try:
            if self._ws is not None:
                await self._ws.close()
        except Exception:
            pass


def build_subscription_message(
    guid: str, mode: str, instrument_keys: typing.Sequence[str]
) -> bytes:
    """Serialize one subscribe request exactly as documented."""
    if mode not in FEED_MODES:
        raise ValueError(f"unsupported feed mode {mode!r}")
    if not instrument_keys:
        raise ValueError("subscription message requires instrument keys")
    payload = {
        "guid": guid,
        "method": "sub",
        "data": {"mode": mode, "instrumentKeys": list(instrument_keys)},
    }
    import json

    return json.dumps(payload).encode("utf-8")


def build_unsubscription_message(
    guid: str, instrument_keys: typing.Sequence[str]
) -> bytes:
    """Serialize an unsubscribe request ("unsub" method of the v3 feed)."""
    if not instrument_keys:
        raise ValueError("unsubscription message requires instrument keys")
    import json

    payload = {
        "guid": guid,
        "method": "unsub",
        "data": {"instrumentKeys": list(instrument_keys)},
    }
    return json.dumps(payload).encode("utf-8")


def chunk_keys(
    instrument_keys: typing.Sequence[str], chunk_size: int
) -> list[list[str]]:
    """Split instrument keys into subscription chunks within feed limits."""
    if chunk_size <= 0:
        raise ValueError("chunk size must be positive")
    keys = list(dict.fromkeys(instrument_keys))
    return [
        keys[index : index + chunk_size]
        for index in range(0, len(keys), chunk_size)
    ]
