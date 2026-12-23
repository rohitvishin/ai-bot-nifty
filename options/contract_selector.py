"""Option contract selection (Phase 8).

Rules honoured:
- CE candidates are considered only after a BULLISH setup candidate exists;
  PE candidates only after a BEARISH one. No candidate means no selection.
- The active expiry and the monitored contracts come from the verified
  Phase 1 instrument universe. A target strike with no matching monitored
  contract is reported as unavailable; no instrument identifier is guessed.
- Strikes are ATM-relative offsets (configurable). Positive offsets are
  out-of-the-money for the option type, negative offsets in-the-money. ATM
  is not assumed to be best: every configured offset is evaluated.
- Among contracts that PASS evaluation, the highest quality (spread, volume,
  depth) wins; ties follow the configured offset order. Premium level never
  ranks a contract, so the cheapest premium is never preferred for being
  cheap.
- Selection never mutates or reinterprets the setup candidate; it only
  references the candidate id and direction.
"""

from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass, field

from options.expiry import expiry_is_tradable, parse_clock

from options.option_evaluator import (
    ContractAssessment,
    ContractQuoteView,
    OptionSettings,
    evaluate_contract,
)

DIRECTION_BULLISH = "BULLISH"
DIRECTION_BEARISH = "BEARISH"


def option_type_for(direction: str) -> str:
    if direction == DIRECTION_BULLISH:
        return "CE"
    if direction == DIRECTION_BEARISH:
        return "PE"
    raise ValueError(f"unsupported setup direction {direction!r}")


def target_strike(
    atm_strike: float, strike_interval: float, option_type: str, offset: int
) -> float:
    """ATM-relative strike; positive offsets are OTM for the option type."""
    if option_type == "CE":
        return atm_strike + offset * strike_interval
    if option_type == "PE":
        return atm_strike - offset * strike_interval
    raise ValueError(f"unsupported option type {option_type!r}")


@dataclass(frozen=True)
class ContractSelection:
    setup_candidate_id: str | None
    setup_direction: str | None
    option_type: str | None
    selected: ContractAssessment | None
    considered: tuple[ContractAssessment, ...] = ()
    reasons: tuple[str, ...] = ()
    unresolved_offsets: tuple[int, ...] = field(default_factory=tuple)


def select_contract(
    candidate: typing.Any | None,
    contracts: typing.Sequence[typing.Any],
    atm_strike: float,
    strike_interval: float,
    active_expiry: dt.date,
    quote_views: typing.Mapping[str, ContractQuoteView],
    exchange_now: dt.datetime,
    settings: OptionSettings,
) -> ContractSelection:
    settings.validate()
    if candidate is None:
        return ContractSelection(
            setup_candidate_id=None,
            setup_direction=None,
            option_type=None,
            selected=None,
            reasons=(
                "no directional setup candidate exists; contract selection "
                "is not attempted",
            ),
        )

    direction = getattr(candidate, "direction")
    option_type = option_type_for(direction)
    reasons: list[str] = []
    if candidate.is_expired_as_of(exchange_now):
        return ContractSelection(
            setup_candidate_id=candidate.candidate_id,
            setup_direction=direction,
            option_type=option_type,
            selected=None,
            reasons=("setup candidate has expired; contract selection refused",),
        )

    if not expiry_is_tradable(active_expiry, exchange_now, parse_clock(settings.market_close)):
        return ContractSelection(
            setup_candidate_id=candidate.candidate_id,
            setup_direction=direction,
            option_type=option_type,
            selected=None,
            reasons=(
                f"active expiry {active_expiry.isoformat()} is not tradable at "
                f"{exchange_now.isoformat(timespec='seconds')}; the option universe "
                "must be rebuilt, no contract is considered",
            ),
        )
    # CE and PE are always drawn from the same active expiry, and a row without a
    # usable instrument key can never be selected.
    by_strike: dict[float, typing.Any] = {
        float(contract.strike): contract
        for contract in contracts
        if contract.option_type == option_type
        and contract.expiry == active_expiry
        and getattr(contract, "instrument_key", None)
    }
    assessments: list[tuple[int, ContractAssessment]] = []
    unresolved: list[int] = []
    for order, offset in enumerate(settings.strike_offsets):
        strike = target_strike(atm_strike, strike_interval, option_type, offset)
        contract = by_strike.get(float(strike))
        if contract is None:
            unresolved.append(offset)
            reasons.append(
                f"offset {offset:+d}: no monitored {option_type} contract at "
                f"strike {strike:g} for expiry {active_expiry.isoformat()}; "
                "not guessed"
            )
            continue
        assessment = evaluate_contract(
            contract, quote_views.get(contract.instrument_key), exchange_now, settings
        )
        assessments.append((order, assessment))
        verdict = "PASS" if assessment.passed else "FAIL"
        detail = (
            "; ".join(assessment.fail_reasons)
            if not assessment.passed
            else f"quality {assessment.quality}"
        )
        reasons.append(
            f"offset {offset:+d} {assessment.trading_symbol}: {verdict} - {detail}"
        )

    passing = [(order, a) for order, a in assessments if a.passed]
    selected: ContractAssessment | None = None
    if passing:
        passing.sort(key=lambda item: (-(item[1].quality or 0.0), item[0]))
        selected = passing[0][1]
        reasons.append(
            f"selected {selected.trading_symbol} (quality {selected.quality}); "
            "ranked by spread, volume and depth, never by price"
        )
    else:
        reasons.append(
            "no evaluated contract passed; the setup cannot proceed to a "
            "tradable contract"
        )

    return ContractSelection(
        setup_candidate_id=candidate.candidate_id,
        setup_direction=direction,
        option_type=option_type,
        selected=selected,
        considered=tuple(a for _, a in assessments),
        reasons=tuple(reasons),
        unresolved_offsets=tuple(unresolved),
    )
