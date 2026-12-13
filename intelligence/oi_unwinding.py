"""Optional OI-unwinding-with-momentum evidence module (Phase 6).

This module never gates or creates a setup. It only attaches explanatory
evidence when the option-chain change data is reliable enough to interpret:
- Reliability requires OI-change coverage of at least `min_oi_contracts`
  contracts on BOTH the CE and PE sides (values come from the Phase 4 chain
  coverage counts over the monitored universe).
- With reliable data: a bullish setup gains supportive evidence when PE open
  interest is unwinding (net negative OI change) while CE OI builds (net
  positive change); a bearish setup gains the mirror. Contradictory or flat
  readings produce neutral evidence strings, never vetoes.
- Without reliable data the module reports itself unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OiUnwindingEvidence:
    available: bool
    supportive: bool
    detail: str


def evaluate_oi_unwinding(
    direction: str,
    ce_oi_change_total: float | None,
    pe_oi_change_total: float | None,
    ce_change_contracts: int,
    pe_change_contracts: int,
    min_oi_contracts: int,
) -> OiUnwindingEvidence:
    if (
        ce_oi_change_total is None
        or pe_oi_change_total is None
        or ce_change_contracts < min_oi_contracts
        or pe_change_contracts < min_oi_contracts
    ):
        return OiUnwindingEvidence(
            available=False,
            supportive=False,
            detail=(
                "OI-unwinding evidence unavailable: reliable OI-change coverage "
                f"requires at least {min_oi_contracts} contracts per side "
                f"(CE {ce_change_contracts}, PE {pe_change_contracts})"
            ),
        )
    bullish_supportive = pe_oi_change_total < 0 and ce_oi_change_total > 0
    bearish_supportive = ce_oi_change_total < 0 and pe_oi_change_total > 0
    if direction == "BULLISH":
        supportive = bullish_supportive
        contrary = bearish_supportive
    else:
        supportive = bearish_supportive
        contrary = bullish_supportive
    if supportive:
        detail = (
            "OI participation supports the setup: CE OI change "
            f"{ce_oi_change_total:+.0f}, PE OI change {pe_oi_change_total:+.0f} "
            f"over the monitored universe aligns with a {direction.lower()} "
            "move"
        )
    elif contrary:
        detail = (
            "OI participation is contrary to the setup: CE OI change "
            f"{ce_oi_change_total:+.0f}, PE OI change {pe_oi_change_total:+.0f}; "
            "kept as non-gating context only"
        )
    else:
        detail = (
            "OI participation is neutral for the setup: CE OI change "
            f"{ce_oi_change_total:+.0f}, PE OI change {pe_oi_change_total:+.0f}"
        )
    return OiUnwindingEvidence(
        available=True, supportive=supportive, detail=detail
    )
