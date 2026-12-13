"""Option-chain feature calculations over monitored contracts (Phase 4).

Documented scope:
- Metrics cover ONLY the monitored ATM +/- strike-span universe resolved in
  Phase 1; they are never presented as whole-market chain statistics.
- Strike-wise OI, change in OI, volume (cumulative today), volume change,
  premium (LTP) and premium change are computed per instrument key.
- Changes are computed exclusively against a supplied PRIOR in-memory
  observation captured earlier in the same session. Without a prior value
  the change is marked unavailable; nothing is inferred or fabricated.
- PCR = sum(PE OI) / sum(CE OI) across monitored strikes where OI is
  supplied. It is unavailable unless at least one CE and one PE OI value
  exist; contributing counts are exposed so coverage stays visible.
- Volume-based conclusions require volume on both sides of the delta.

Correlation policy: OI change and volume change describe participation;
they feed one participation evidence group in later phases.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass, field

from features.technical import FeatureResult, unavailable


@dataclass(frozen=True)
class ContractObservation:
    """Flat snapshot of the feed fields relevant to chain features."""

    instrument_key: str
    oi: float | None = None
    volume_today: int | None = None
    ltp: float | None = None


@dataclass(frozen=True)
class StrikeMetrics:
    instrument_key: str
    option_type: str
    strike: float
    oi: float | None
    oi_change: float | None
    volume_today: int | None
    volume_change: int | None
    premium: float | None
    premium_change: float | None


@dataclass(frozen=True)
class OptionChainMetrics:
    strikes: typing.Tuple[StrikeMetrics, ...]
    pcr: FeatureResult
    ce_oi_total: float | None
    pe_oi_total: float | None
    coverage: dict[str, int] = field(default_factory=dict)


def observation_from_quote(quote: typing.Any) -> ContractObservation:
    """Project a collector Quote into the fields chain features consume."""
    return ContractObservation(
        instrument_key=quote.instrument_key,
        oi=(float(quote.oi) if quote.oi is not None else None),
        volume_today=(
            int(quote.volume_today) if quote.volume_today is not None else None
        ),
        ltp=(float(quote.ltp) if quote.ltp is not None else None),
    )


def _change(current: float | None, prior: float | None) -> float | None:
    if current is None or prior is None:
        return None
    return current - prior


def compute_chain_metrics(
    contracts: typing.Sequence[typing.Any],
    current: dict[str, ContractObservation],
    prior: dict[str, ContractObservation] | None,
) -> OptionChainMetrics:
    """Compute strike-wise metrics and PCR for the monitored universe."""
    prior = prior or {}
    strike_rows: list[StrikeMetrics] = []
    ce_oi_values: list[float] = []
    pe_oi_values: list[float] = []
    coverage = {
        "contracts": 0,
        "with_oi": 0,
        "with_oi_change": 0,
        "with_volume": 0,
        "with_volume_change": 0,
        "with_premium": 0,
        "with_premium_change": 0,
    }

    for contract in contracts:
        key = contract.instrument_key
        observation = current.get(key)
        previous = prior.get(key)
        coverage["contracts"] += 1
        oi = observation.oi if observation else None
        volume = observation.volume_today if observation else None
        premium = observation.ltp if observation else None
        oi_change = _change(oi, previous.oi if previous else None)
        volume_change = _change(volume, previous.volume_today if previous else None)
        premium_change = _change(premium, previous.ltp if previous else None)
        coverage["with_oi"] += int(oi is not None)
        coverage["with_oi_change"] += int(oi_change is not None)
        coverage["with_volume"] += int(volume is not None)
        coverage["with_volume_change"] += int(volume_change is not None)
        coverage["with_premium"] += int(premium is not None)
        coverage["with_premium_change"] += int(premium_change is not None)
        if oi is not None:
            (ce_oi_values if contract.option_type == "CE" else pe_oi_values).append(
                oi
            )
        strike_rows.append(
            StrikeMetrics(
                instrument_key=key,
                option_type=contract.option_type,
                strike=float(contract.strike),
                oi=oi,
                oi_change=oi_change,
                volume_today=volume,
                volume_change=volume_change,
                premium=premium,
                premium_change=premium_change,
            )
        )

    if ce_oi_values and pe_oi_values:
        ce_total = sum(ce_oi_values)
        pe_total = sum(pe_oi_values)
        if ce_total > 0:
            pcr: FeatureResult = FeatureResult(
                "pcr",
                pe_total / ce_total,
                True,
                detail=(
                    f"scope: monitored strikes only; CE OI from "
                    f"{len(ce_oi_values)} contracts, PE OI from "
                    f"{len(pe_oi_values)} contracts"
                ),
            )
        else:
            pcr = unavailable("pcr", "CE open interest summed to zero")
    else:
        ce_total = sum(ce_oi_values) if ce_oi_values else None
        pe_total = sum(pe_oi_values) if pe_oi_values else None
        pcr = unavailable(
            "pcr",
            "open interest missing for CE or PE side of the monitored chain",
        )

    return OptionChainMetrics(
        strikes=tuple(strike_rows),
        pcr=pcr,
        ce_oi_total=(sum(ce_oi_values) if ce_oi_values else None),
        pe_oi_total=(sum(pe_oi_values) if pe_oi_values else None),
        coverage=coverage,
    )
