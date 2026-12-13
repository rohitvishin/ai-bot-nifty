"""Feature snapshot assembly (Phase 4).

The snapshot is the single in-memory feature view for NIFTY and the
monitored option universe. It is rebuilt from completed 1m candles, the
latest index quote, current option quotes and the prior option observation
set (captured earlier in the same session for change calculations).
"""

from __future__ import annotations

import typing
from dataclasses import dataclass

from features.option_chain import (
    ContractObservation,
    OptionChainMetrics,
    compute_chain_metrics,
    observation_from_quote,
)
from features.technical import FeatureResult, build_price_features
from features.volatility import build_volatility_features


@dataclass(frozen=True)
class FeatureSnapshot:
    price: dict[str, FeatureResult]
    volatility: dict[str, FeatureResult]
    chain: OptionChainMetrics


def build_feature_snapshot(
    index_candles_1m: typing.Sequence[typing.Any],
    index_quote: typing.Any | None,
    option_contracts: typing.Sequence[typing.Any],
    option_quotes_current: typing.Mapping[str, typing.Any],
    option_quotes_prior: typing.Mapping[str, typing.Any] | None = None,
) -> FeatureSnapshot:
    closes = [float(c.close) for c in index_candles_1m]
    # A contract with no quote yet (feed still connecting, or it has not
    # ticked) is simply unavailable; it must never crash the snapshot.
    current_observations = {
        key: observation_from_quote(quote)
        for key, quote in option_quotes_current.items()
        if quote is not None
    }
    prior_observations = (
        {
            key: observation_from_quote(quote)
            for key, quote in option_quotes_prior.items()
            if quote is not None
        }
        if option_quotes_prior
        else {}
    )
    return FeatureSnapshot(
        price=build_price_features(index_candles_1m, index_quote),
        volatility=build_volatility_features(closes),
        chain=compute_chain_metrics(
            option_contracts, current_observations, prior_observations
        ),
    )


def summarize_snapshot(snapshot: FeatureSnapshot) -> dict[str, typing.Any]:
    """Compact availability-oriented summary for logs and CLI reports."""
    def result_line(result: FeatureResult) -> str:
        return "available" if result.available else f"unavailable ({result.detail})"

    price_summary = {
        name: result_line(result) for name, result in snapshot.price.items()
    }
    volatility_summary = {
        name: result_line(result) for name, result in snapshot.volatility.items()
    }
    return {
        "price_features": price_summary,
        "volatility_features": volatility_summary,
        "pcr": result_line(snapshot.chain.pcr),
        "chain_coverage": dict(snapshot.chain.coverage),
    }
