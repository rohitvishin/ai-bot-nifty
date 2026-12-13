"""Feed frame decoding tests (Phase 2).

Frames are built with the vendored protobuf bindings and serialized, exactly
mirroring live feed payloads; assertions cover present fields, absent fields
and market-info mapping.
"""

from __future__ import annotations

import datetime as dt

import pytest

from broker.protobuf import market_data_feed_v3_pb2 as pb
from data.normalizer import FeedFrame, FrameDecodeError, Quote, decode_feed_frame

RECEIVE_TS = dt.datetime(2026, 12, 14, 10, 0, 0)


def market_full_feed_frame() -> bytes:
    response = pb.FeedResponse()
    response.type = pb.Type.live_feed
    response.currentTs = 1765689900000
    feed = response.feeds["NSE_FO:NIFTY2611725900CE"]
    market = feed.fullFeed.marketFF
    market.ltpc.ltp = 120.5
    market.ltpc.ltt = 1765689899000
    market.ltpc.ltq = 75
    market.ltpc.cp = 110.0
    level = market.marketLevel.bidAskQuote.add()
    level.bidQ = 1500
    level.bidP = 120.4
    level.askQ = 900
    level.askP = 120.7
    market.vtt = 123456
    market.oi = 987654.0
    market.iv = 12.5
    market.tbq = 4500.0
    market.tsq = 4700.0
    market.atp = 119.9
    return response.SerializeToString()


def index_full_feed_frame() -> bytes:
    response = pb.FeedResponse()
    response.type = pb.Type.initial_feed
    response.currentTs = 1765689900000
    feed = response.feeds["NSE_INDEX|Nifty 50"]
    index = feed.fullFeed.indexFF
    index.ltpc.ltp = 25921.8
    index.ltpc.ltt = 1765689899000
    index.ltpc.ltq = 0
    index.ltpc.cp = 25719.45
    return response.SerializeToString()


def market_info_frame() -> bytes:
    response = pb.FeedResponse()
    response.type = pb.Type.market_info
    response.marketInfo.segmentStatus["NSE_FO"] = pb.NORMAL_OPEN
    response.marketInfo.segmentStatus["NSE_COM"] = pb.NORMAL_CLOSE
    return response.SerializeToString()


def market_first_level_frame() -> bytes:
    response = pb.FeedResponse()
    response.type = pb.Type.live_feed
    feed = response.feeds["NSE_FO:X"]
    first = feed.firstLevelWithGreeks
    first.ltpc.ltp = 55.0
    first.ltpc.ltt = 1765689899111
    first.ltpc.ltq = 15
    first.ltpc.cp = 60.0
    first.firstDepth.bidP = 54.9
    first.firstDepth.askP = 55.2
    first.optionGreeks.delta = 0.4
    first.vtt = 1000
    first.oi = 5000.0
    return response.SerializeToString()


def test_decode_market_full_feed_extracts_present_fields_only():
    frame = decode_feed_frame(market_full_feed_frame())
    assert isinstance(frame, FeedFrame)
    assert frame.frame_type == "live"
    assert frame.current_ts_ms == 1765689900000
    update = frame.updates["NSE_FO:NIFTY2611725900CE"]
    assert update["ltp"] == 120.5
    assert update["exchange_ts_ms"] == 1765689899000
    assert update["ltq"] == 75
    assert update["close_price"] == 110.0
    assert update["bid_price"] == 120.4
    assert update["ask_price"] == 120.7
    assert update["volume_today"] == 123456
    assert update["oi"] == 987654.0
    assert update["iv"] == 12.5
    assert update["total_buy_qty"] == 4500.0
    assert update["atp"] == 119.9
    assert len(update["depth_levels"]) == 1


def test_decode_index_feed_has_no_option_fields():
    frame = decode_feed_frame(index_full_feed_frame())
    assert frame.frame_type == "initial"
    update = frame.updates["NSE_INDEX|Nifty 50"]
    assert update["ltp"] == 25921.8
    assert update["close_price"] == 25719.45
    assert "oi" not in update
    assert "volume_today" not in update
    assert "bid_price" not in update


def test_decode_market_info_maps_segment_statuses():
    frame = decode_feed_frame(market_info_frame())
    assert frame.frame_type == "market_info"
    assert frame.segment_statuses["NSE_FO"] == "NORMAL_OPEN"
    assert frame.segment_statuses["NSE_COM"] == "NORMAL_CLOSE"
    assert frame.updates == {}


def test_decode_first_level_with_greeks_variant():
    frame = decode_feed_frame(market_first_level_frame())
    update = frame.updates["NSE_FO:X"]
    assert update["ltp"] == 55.0
    assert update["bid_price"] == 54.9
    assert update["greeks"]["delta"] == 0.4
    assert update["volume_today"] == 1000
    assert update["oi"] == 5000.0


def test_empty_and_garbage_frames_raise_decode_error():
    with pytest.raises(FrameDecodeError):
        decode_feed_frame(b"")
    with pytest.raises(FrameDecodeError):
        decode_feed_frame(b"\xff\xff\xff\xff")


def test_quote_merge_records_availability_and_receive_ts():
    quote = Quote(instrument_key="k")
    merged = quote.merge(
        {"ltp": 100.0, "exchange_ts_ms": 1, "oi": 5.0}, RECEIVE_TS
    )
    assert merged.ltp == 100.0
    assert merged.availability >= {"ltp", "exchange_ts_ms", "oi"}
    assert merged.receive_ts == RECEIVE_TS
    later = merged.merge({"ltp": 101.0, "volume_today": 7}, RECEIVE_TS)
    assert later.oi == 5.0  # earlier supplied fields persist
    assert later.volume_today == 7
    assert later.ltp == 101.0
