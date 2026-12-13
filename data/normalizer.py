"""Normalization of Upstox v3 feed frames into internal typed objects.

Rules implemented:
- Only fields actually present in the protobuf frame are extracted; absent
  fields stay None and are omitted from the availability metadata.
- Presence is decided by protobuf message-field presence (HasField) and
  repeated-field population, not by scalar zero values.
- Exchange timestamps (LTPC.ltt, milliseconds epoch) are preserved as-is;
  receive timestamps are attached by the collector separately.
"""

from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass, field

from broker.protobuf import market_data_feed_v3_pb2 as pb


class FrameDecodeError(ValueError):
    """A feed frame could not be decoded; callers count it as malformed."""


@dataclass(frozen=True)
class DepthLevel:
    bid_qty: int | None
    bid_price: float | None
    ask_qty: int | None
    ask_price: float | None


@dataclass
class Quote:
    """Latest in-memory observation for one instrument.

    Fields not supplied by the feed remain None; `availability` records the
    names of fields that have been supplied at least once.
    """

    instrument_key: str
    ltp: float | None = None
    close_price: float | None = None
    ltq: int | None = None
    exchange_ts_ms: int | None = None
    iep: float | None = None
    vwap: float | None = None
    atp: float | None = None
    volume_today: int | None = None
    oi: float | None = None
    iv: float | None = None
    total_buy_qty: float | None = None
    total_sell_qty: float | None = None
    bid_price: float | None = None
    bid_qty: int | None = None
    ask_price: float | None = None
    ask_qty: int | None = None
    depth_levels: tuple[DepthLevel, ...] = ()
    greeks: dict[str, float] | None = None
    receive_ts: dt.datetime | None = None
    availability: frozenset[str] = frozenset()

    def merge(self, fields: dict[str, typing.Any], receive_ts: dt.datetime) -> "Quote":
        """Return a new Quote with supplied fields replaced/merged in."""
        merged = {
            **self.__dict__,
            **{key: value for key, value in fields.items()},
        }
        merged.pop("availability", None)
        merged["availability"] = self.availability | frozenset(fields)
        merged["receive_ts"] = receive_ts
        return Quote(**merged)


@dataclass(frozen=True)
class FeedFrame:
    frame_type: str  # "initial", "live", "market_info", "unknown"
    current_ts_ms: int | None
    segment_statuses: dict[str, str]
    updates: dict[str, dict[str, typing.Any]]


_FRAME_TYPE_NAMES = {"initial_feed": "initial", "live_feed": "live", "market_info": "market_info"}


def _ltpc_fields(ltpc: typing.Any) -> dict[str, typing.Any]:
    fields: dict[str, typing.Any] = {
        "ltp": float(ltpc.ltp),
        "ltq": int(ltpc.ltq),
        "exchange_ts_ms": int(ltpc.ltt),
        "close_price": float(ltpc.cp),
    }
    if ltpc.HasField("iep"):
        fields["iep"] = float(ltpc.iep.value)
    if ltpc.HasField("ctsVwap"):
        fields["vwap"] = float(ltpc.ctsVwap.value)
    return fields


def _depth_fields(market_level: typing.Any) -> dict[str, typing.Any]:
    levels: list[DepthLevel] = []
    for quote in market_level.bidAskQuote:
        levels.append(
            DepthLevel(
                bid_qty=int(quote.bidQ) if quote.bidQ else None,
                bid_price=float(quote.bidP) if quote.bidP else None,
                ask_qty=int(quote.askQ) if quote.askQ else None,
                ask_price=float(quote.askP) if quote.askP else None,
            )
        )
    fields: dict[str, typing.Any] = {"depth_levels": tuple(levels)}
    if levels:
        first = levels[0]
        fields.update(
            {
                "bid_price": first.bid_price,
                "bid_qty": first.bid_qty,
                "ask_price": first.ask_price,
                "ask_qty": first.ask_qty,
            }
        )
    return fields


def _greeks_fields(greeks: typing.Any) -> dict[str, typing.Any]:
    return {
        "greeks": {
            "delta": float(greeks.delta),
            "theta": float(greeks.theta),
            "gamma": float(greeks.gamma),
            "vega": float(greeks.vega),
            "rho": float(greeks.rho),
        }
    }


def _market_full_fields(market_ff: typing.Any) -> dict[str, typing.Any]:
    fields: dict[str, typing.Any] = {}
    if market_ff.HasField("ltpc"):
        fields.update(_ltpc_fields(market_ff.ltpc))
    if market_ff.HasField("marketLevel"):
        fields.update(_depth_fields(market_ff.marketLevel))
    if market_ff.HasField("optionGreeks"):
        fields.update(_greeks_fields(market_ff.optionGreeks))
    if market_ff.atp:
        fields["atp"] = float(market_ff.atp)
    if market_ff.vtt:
        fields["volume_today"] = int(market_ff.vtt)
    if market_ff.oi:
        fields["oi"] = float(market_ff.oi)
    if market_ff.iv:
        fields["iv"] = float(market_ff.iv)
    if market_ff.tbq:
        fields["total_buy_qty"] = float(market_ff.tbq)
    if market_ff.tsq:
        fields["total_sell_qty"] = float(market_ff.tsq)
    return fields


def _index_full_fields(index_ff: typing.Any) -> dict[str, typing.Any]:
    fields: dict[str, typing.Any] = {}
    if index_ff.HasField("ltpc"):
        fields.update(_ltpc_fields(index_ff.ltpc))
    return fields


def _feed_fields(feed: typing.Any) -> dict[str, typing.Any] | None:
    union = feed.WhichOneof("FeedUnion")
    if union == "ltpc":
        return _ltpc_fields(feed.ltpc)
    if union == "fullFeed":
        full_union = feed.fullFeed.WhichOneof("FullFeedUnion")
        if full_union == "marketFF":
            return _market_full_fields(feed.fullFeed.marketFF)
        if full_union == "indexFF":
            return _index_full_fields(feed.fullFeed.indexFF)
        return None
    if union == "firstLevelWithGreeks":
        first = feed.firstLevelWithGreeks
        fields: dict[str, typing.Any] = _ltpc_fields(first.ltpc)
        depth = first.firstDepth
        if depth.bidP or depth.askP or depth.bidQ or depth.askQ:
            fields.update(
                {
                    "bid_price": float(depth.bidP) if depth.bidP else None,
                    "bid_qty": int(depth.bidQ) if depth.bidQ else None,
                    "ask_price": float(depth.askP) if depth.askP else None,
                    "ask_qty": int(depth.askQ) if depth.askQ else None,
                }
            )
        if first.HasField("optionGreeks"):
            fields.update(_greeks_fields(first.optionGreeks))
        if first.vtt:
            fields["volume_today"] = int(first.vtt)
        if first.oi:
            fields["oi"] = float(first.oi)
        if first.iv:
            fields["iv"] = float(first.iv)
        return fields
    return None


def decode_feed_frame(raw: bytes) -> FeedFrame:
    """Decode one protobuf FeedResponse frame into typed structures."""
    if not raw:
        raise FrameDecodeError("empty feed frame")
    response = pb.FeedResponse()
    try:
        response.ParseFromString(raw)
    except Exception as exc:  # protobuf DecodeError and friends
        raise FrameDecodeError(f"unparseable feed frame: {exc}") from exc

    frame_type = _FRAME_TYPE_NAMES.get(pb.Type.Name(response.type), "unknown")
    segment_statuses: dict[str, str] = {}
    if response.HasField("marketInfo"):
        for segment, status in response.marketInfo.segmentStatus.items():
            try:
                segment_statuses[str(segment)] = pb.MarketStatus.Name(int(status))
            except ValueError:
                segment_statuses[str(segment)] = f"UNKNOWN_{int(status)}"

    updates: dict[str, dict[str, typing.Any]] = {}
    for key, feed in response.feeds.items():
        fields = _feed_fields(feed)
        if fields:
            updates[str(key)] = fields

    return FeedFrame(
        frame_type=frame_type,
        current_ts_ms=int(response.currentTs) if response.currentTs else None,
        segment_statuses=segment_statuses,
        updates=updates,
    )
