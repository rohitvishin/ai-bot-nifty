"""Vendored Upstox Market Data Feed V3 protobuf bindings.

Files here are byte-identical copies of the official artifacts published in
Upstox's public example repository (upstox/upstox-python, path
examples/websocket/market_data/v3/):

- MarketDataFeedV3.proto        schema (source of truth)
- market_data_feed_v3_pb2.py    generated Python bindings (protoc 4.25.1)

Regeneration, if Upstox publishes a schema change:
  curl -o MarketDataFeedV3.proto <official raw url>
  python -m grpc_tools.protoc --proto_path=. MarketDataFeedV3.proto
Then re-run the test suite; normalizer tests exercise decoding against the
generated bindings.
"""
