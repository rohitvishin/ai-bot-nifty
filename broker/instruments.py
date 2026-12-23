"""Instrument discovery for the NIFTY index and NIFTY option contracts.

Phase 1 rules honoured here:
- The NIFTY index instrument key is resolved from the instrument search API,
  never hard-coded.
- Option contracts (expiry, strike, CE/PE type, lot size, tick size,
  instrument keys, trading symbols) come from the Option Contracts API.
- Strike interval is inferred from the spacing of returned strikes; lot size
  must be consistent across contracts or discovery fails explicitly.
- The ATM strike is derived from the live index LTP and the inferred strike
  interval.
- Active expiry is the nearest TRADABLE expiry in the current instrument master:
  a future date, or today's date only while the session is still open. An
  expiry is never chosen by calendar date alone (an engine started after the
  15:30 expiry must not keep that expiry), nothing here assumes weekdays or
  fixed dates (holiday-shifted expiries are just other dates in the master),
  and the chosen expiry must offer both CE and PE contracts.
- Malformed contract rows are counted and skipped; identifiers are never
  guessed. If no valid contracts remain, discovery fails with a readable
  error.
"""

from __future__ import annotations

import datetime as dt
import typing
from collections import Counter
from dataclasses import dataclass

from broker.upstox_client import UpstoxClient
from options.expiry import DEFAULT_SESSION_CLOSE, expiry_is_tradable, parse_clock  # noqa: F401

CE = "CE"
PE = "PE"
DERIVATIVES_SEGMENT = "NSE_FO"


class InstrumentResolutionError(Exception):
    """The requested instrument could not be resolved from valid metadata."""


class InstrumentDataError(Exception):
    """Instrument metadata was missing, inconsistent or unusable."""


@dataclass(frozen=True)
class IndexInstrument:
    instrument_key: str
    trading_symbol: str
    name: str
    segment: str


@dataclass(frozen=True)
class OptionContract:
    instrument_key: str
    trading_symbol: str
    expiry: dt.date
    strike: float
    option_type: str  # "CE" or "PE"
    lot_size: int
    tick_size: typing.Optional[float]
    weekly: typing.Optional[bool]
    minimum_lot: typing.Optional[int]


def tradable_expiries(
    expiry_values: typing.Iterable[typing.Any],
    now: dt.datetime,
    session_close: dt.time = DEFAULT_SESSION_CLOSE,
) -> list[dt.date]:
    """Sorted distinct expiries that are still tradable at `now`."""
    parsed = {
        _parse_date(value, "expiry") for value in expiry_values if value is not None
    }
    return sorted(e for e in parsed if expiry_is_tradable(e, now, session_close))


@dataclass(frozen=True)
class OptionUniverse:
    underlying_index: IndexInstrument
    expiry: dt.date
    strike_interval: float
    lot_size: int
    atm_strike: float
    monitored_contracts: typing.Tuple[OptionContract, ...]
    contracts_at_expiry: int
    malformed_rows_skipped: int
    # Tradable expiries in the instrument master when the universe was built
    # (nearest first), the build time and the session close used to judge them.
    available_expiries: typing.Tuple[dt.date, ...] = ()
    built_at: typing.Optional[dt.datetime] = None
    session_close: dt.time = DEFAULT_SESSION_CLOSE
    skipped_expiries: typing.Tuple[typing.Tuple[dt.date, str], ...] = ()

    def is_tradable(self, now: dt.datetime) -> bool:
        return expiry_is_tradable(self.expiry, now, self.session_close)

    def expected_expiry(self, now: dt.datetime) -> typing.Optional[dt.date]:
        """Nearest still-tradable expiry known to this universe, if any.

        None means the known expiries are exhausted and the instrument master
        must be read again. Expiries this build skipped (e.g. no PE side) stay
        skipped.
        """
        skipped = {expiry for expiry, _ in self.skipped_expiries}
        for expiry in self.available_expiries:
            if expiry not in skipped and expiry_is_tradable(expiry, now, self.session_close):
                return expiry
        return None

    def contracts_of_type(self, option_type: str) -> list[OptionContract]:
        return [c for c in self.monitored_contracts if c.option_type == option_type]

    @property
    def monitoring_instrument_keys(self) -> list[str]:
        return [c.instrument_key for c in self.monitored_contracts]

    def summary(self) -> dict[str, typing.Any]:
        strikes = sorted({c.strike for c in self.monitored_contracts})
        return {
            "index_key": self.underlying_index.instrument_key,
            "index_symbol": self.underlying_index.trading_symbol,
            "expiry": self.expiry.isoformat(),
            "available_expiries": [e.isoformat() for e in self.available_expiries],
            "skipped_expiries": {e.isoformat(): why for e, why in self.skipped_expiries},
            "built_at": self.built_at.isoformat() if self.built_at else None,
            "strike_interval": self.strike_interval,
            "lot_size": self.lot_size,
            "atm_strike": self.atm_strike,
            "monitored_strikes": len(strikes),
            "monitored_ce": len(self.contracts_of_type(CE)),
            "monitored_pe": len(self.contracts_of_type(PE)),
            "contracts_at_expiry": self.contracts_at_expiry,
            "malformed_rows_skipped": self.malformed_rows_skipped,
        }


def _require(row: dict, field: str) -> typing.Any:
    value = row.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise InstrumentDataError(f"instrument row missing required field {field!r}")
    return value


def _parse_date(value: typing.Any, field: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise InstrumentDataError(
            f"instrument field {field!r} is not a valid YYYY-MM-DD date: {value!r}"
        ) from exc


def _parse_positive_number(value: typing.Any, field: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise InstrumentDataError(
            f"instrument field {field!r} is not numeric: {value!r}"
        ) from exc
    if parsed <= 0:
        raise InstrumentDataError(f"instrument field {field!r} must be positive")
    return parsed


def _parse_option_contract(row: dict) -> OptionContract:
    segment = row.get("segment")
    if segment is not None and str(segment) != DERIVATIVES_SEGMENT:
        raise InstrumentDataError(f"unexpected segment {segment!r} for an option contract")
    option_type = str(_require(row, "instrument_type"))
    if option_type not in (CE, PE):
        raise InstrumentDataError(f"unexpected option type {option_type!r}")
    strike = _parse_positive_number(_require(row, "strike_price"), "strike_price")
    lot_size = int(_parse_positive_number(_require(row, "lot_size"), "lot_size"))
    tick_size = row.get("tick_size")
    tick = float(tick_size) if tick_size is not None else None
    weekly = row.get("weekly")
    minimum_lot = row.get("minimum_lot")
    return OptionContract(
        instrument_key=str(_require(row, "instrument_key")),
        trading_symbol=str(_require(row, "trading_symbol")),
        expiry=_parse_date(_require(row, "expiry"), "expiry"),
        strike=strike,
        option_type=option_type,
        lot_size=lot_size,
        tick_size=tick,
        weekly=bool(weekly) if weekly is not None else None,
        minimum_lot=int(minimum_lot) if minimum_lot is not None else None,
    )


def _normalize_name(value: typing.Any) -> str:
    """Case/whitespace-insensitive comparison key for instrument names."""
    return " ".join(str(value).casefold().split())


def resolve_index(client: UpstoxClient, index_name: str) -> IndexInstrument:
    """Resolve the exchange index instrument (e.g. NIFTY 50) via search.

    Matching is case- and whitespace-insensitive because Upstox returns the
    NIFTY index name as "Nifty 50" while trading references commonly use
    "NIFTY 50". The instrument key still comes from the returned metadata.
    """
    rows = list(client.iter_search(query=index_name, exchanges="NSE", segments="INDEX"))
    target = _normalize_name(index_name)
    exact = [
        row
        for row in rows
        if _normalize_name(row.get("name")) == target
        or _normalize_name(row.get("trading_symbol")) == target
    ]

    if not exact:
        raise InstrumentResolutionError(
            f"index {index_name!r} not found in NSE INDEX instrument search "
            f"({len(rows)} candidate rows returned; no identifier guessed)"
        )
    row = exact[0]
    segment = row.get("segment") or "NSE_INDEX"
    if segment != "NSE_INDEX":
        raise InstrumentResolutionError(
            f"resolved instrument for {index_name!r} has unexpected segment {segment!r}"
        )
    return IndexInstrument(
        instrument_key=str(_require(row, "instrument_key")),
        trading_symbol=str(_require(row, "trading_symbol")),
        name=str(_require(row, "name")),
        segment=str(segment),
    )


def resolve_active_expiry(
    expiry_values: typing.Iterable[typing.Any],
    as_of: dt.date,
    now: typing.Optional[dt.datetime] = None,
    session_close: dt.time = DEFAULT_SESSION_CLOSE,
) -> dt.date:
    """Nearest tradable expiry; implements expiry rollover.

    With `now`, an expiry is eligible while it is in the future or is today's
    and the session is still open. Without it (legacy callers) only the date is
    compared: earliest expiry on/after `as_of`.
    """
    if now is not None:
        eligible = tradable_expiries(expiry_values, now, session_close)
        if not eligible:
            raise InstrumentDataError(
                f"all option contracts are expired as of {now.isoformat()}; "
                "no tradable expiry available from instrument metadata"
            )
        return eligible[0]
    expiries = sorted(
        {
            _parse_date(value, "expiry")
            for value in expiry_values
            if value is not None
        }
    )
    upcoming = [expiry for expiry in expiries if expiry >= as_of]
    if not upcoming:
        raise InstrumentDataError(
            f"all option contracts are expired as of {as_of.isoformat()}; "
            "no active expiry available from instrument metadata"
        )
    return upcoming[0]


def infer_strike_interval(strikes: typing.Iterable[float]) -> float:
    """Infer strike spacing from the most common consecutive strike gap."""
    ordered = sorted(set(strikes))
    if len(ordered) < 2:
        raise InstrumentDataError(
            "cannot infer strike interval: fewer than two distinct strikes returned"
        )
    gaps = Counter(
        round(float(b) - float(a), 6) for a, b in zip(ordered, ordered[1:])
    )
    gap_counts = sorted(gaps.items(), key=lambda item: (-item[1], item[0]))
    interval = gap_counts[0][0]
    if interval <= 0:
        raise InstrumentDataError("inferred strike interval must be positive")
    return interval


def select_atm_strike(ltp: float, strike_interval: float) -> float:
    """Nearest strike to the live index LTP for the given strike interval."""
    if ltp is None or ltp <= 0:
        raise InstrumentDataError(
            "index LTP unavailable; cannot determine the ATM strike"
        )
    if strike_interval <= 0:
        raise InstrumentDataError("strike interval must be positive")
    return round(ltp / strike_interval) * strike_interval


def build_option_universe(
    client: UpstoxClient,
    index: IndexInstrument,
    index_ltp: float,
    as_of: dt.date,
    strike_span: int,
    expiry: dt.date | None = None,
    now: dt.datetime | None = None,
    session_close: dt.time = DEFAULT_SESSION_CLOSE,
) -> OptionUniverse:
    """Build the ATM-centred monitoring universe for CE and PE contracts.

    The expiry is the nearest tradable one in the instrument master (see
    `expiry_is_tradable`; with no `now` only the date is compared). An expiry
    that lacks CE or PE contracts, or has none inside the strike span, is
    skipped with the reason recorded; data inconsistencies such as differing
    lot sizes still fail loudly instead of silently moving to another expiry.
    """
    rows = client.get_option_contracts(index.instrument_key)
    parsed: list[OptionContract] = []
    skipped = 0
    for row in rows:
        try:
            parsed.append(_parse_option_contract(row))
        except InstrumentDataError:
            skipped += 1
    if not parsed:
        raise InstrumentDataError(
            "option contract response contained no valid contract rows; "
            f"{len(rows)} rows were received and all failed validation"
        )

    if expiry is not None:
        candidates = [expiry]
        available: list[dt.date] = [expiry]
    elif now is not None:
        available = tradable_expiries((c.expiry for c in parsed), now, session_close)
        candidates = list(available)
    else:
        available = sorted({c.expiry for c in parsed if c.expiry >= as_of})
        candidates = list(available)
    if not candidates:
        stamp = now.isoformat() if now is not None else as_of.isoformat()
        raise InstrumentDataError(
            f"all option contracts are expired as of {stamp}; "
            "no tradable expiry available from instrument metadata"
        )

    skipped_expiries: list[tuple[dt.date, str]] = []
    for candidate in candidates:
        at_expiry = [c for c in parsed if c.expiry == candidate]
        if not at_expiry:
            raise InstrumentDataError(
                f"no valid contracts resolved for active expiry "
                f"{candidate.isoformat()}"
            )
        sides = {c.option_type for c in at_expiry}
        if not {CE, PE} <= sides:
            skipped_expiries.append(
                (candidate, f"missing {'/'.join(sorted({CE, PE} - sides))} contracts")
            )
            continue
        strike_interval = infer_strike_interval(c.strike for c in at_expiry)
        lot_sizes = sorted({c.lot_size for c in at_expiry})
        if len(lot_sizes) != 1:
            raise InstrumentDataError(
                "inconsistent lot sizes across option contracts: "
                f"{lot_sizes}; refusing to guess"
            )
        lot_size = lot_sizes[0]
        atm_strike = select_atm_strike(index_ltp, strike_interval)
        span_distance = strike_span * strike_interval
        monitored = tuple(
            sorted(
                (
                    c
                    for c in at_expiry
                    if abs(c.strike - atm_strike) <= span_distance + 1e-6
                ),
                key=lambda c: (c.strike, c.option_type),
            )
        )
        if not monitored:
            raise InstrumentDataError(
                "no option contracts found within the configured ATM strike span"
            )
        if not {c.option_type for c in monitored} >= {CE, PE}:
            skipped_expiries.append(
                (candidate, "CE or PE has no contracts inside the strike span")
            )
            continue
        return OptionUniverse(
            underlying_index=index,
            expiry=candidate,
            strike_interval=strike_interval,
            lot_size=lot_size,
            atm_strike=atm_strike,
            monitored_contracts=monitored,
            contracts_at_expiry=len(at_expiry),
            malformed_rows_skipped=skipped,
            available_expiries=tuple(available),
            built_at=now,
            session_close=session_close,
            skipped_expiries=tuple(skipped_expiries),
        )
    reasons = "; ".join(f"{e.isoformat()}: {why}" for e, why in skipped_expiries)
    raise InstrumentDataError(
        f"no tradable expiry offers both CE and PE contracts ({reasons})"
    )


def current_atm_strike(
    universe: OptionUniverse, spot: float | None
) -> tuple[float, bool]:
    """ATM strike for contract selection right now: (strike, from_live_spot).

    The universe's `atm_strike` is the ATM when discovery ran, which can be hours
    and hundreds of points stale (for example after an overnight start). Contract
    selection must follow the live spot, otherwise every ITM/OTM offset is
    measured from a strike the market left long ago. Without a usable spot the
    discovery-time ATM is returned and the flag is False.
    """
    if spot is None or spot <= 0 or universe.strike_interval <= 0:
        return universe.atm_strike, False
    return select_atm_strike(float(spot), universe.strike_interval), True


def coverage_note(universe: OptionUniverse, atm_strike: float, offsets: typing.Sequence[int]) -> str | None:
    """Warning text when the live ATM leaves too little monitored strike coverage."""
    strikes = sorted({c.strike for c in universe.monitored_contracts})
    if not strikes:
        return None
    interval = universe.strike_interval
    wanted = [atm_strike + o * interval for o in offsets] + [atm_strike - o * interval for o in offsets]
    missing = [s for s in wanted if s < strikes[0] or s > strikes[-1]]
    if not missing:
        return None
    return (
        f"live ATM {atm_strike:g} needs strikes {sorted(set(missing))} outside the monitored "
        f"range {strikes[0]:g}-{strikes[-1]:g}; restart the engine to rebuild the universe"
    )


def _quote_for_key(quotes: dict, instrument_key: str) -> typing.Optional[dict]:
    """Fetch a quote by instrument key, tolerating Upstox key-format drift.

    Instrument metadata uses pipe-separated keys ("NSE_INDEX|Nifty 50") while
    quote responses key entries by colon form ("NSE_INDEX:Nifty 50").
    """
    if not isinstance(quotes, dict):
        return None
    quote = quotes.get(instrument_key)
    if isinstance(quote, dict):
        return quote
    colon_key = instrument_key.replace("|", ":")
    quote = quotes.get(colon_key)
    return quote if isinstance(quote, dict) else None


def discover_universe(
    client: UpstoxClient,
    index_name: str,
    as_of: dt.date,
    strike_span: int,
    now: dt.datetime | None = None,
    session_close: dt.time = DEFAULT_SESSION_CLOSE,
) -> OptionUniverse:
    """End-to-end discovery: index -> LTP -> active expiry -> monitoring set."""
    index = resolve_index(client, index_name)
    quotes = client.get_ltp([index.instrument_key])
    quote = _quote_for_key(quotes, index.instrument_key)
    if quote is None or quote.get("last_price") is None:
        raise InstrumentDataError(
            "index LTP unavailable from the market-quote API; cannot compute "
            "the ATM strike (no value fabricated)"
        )
    return build_option_universe(
        client=client,
        index=index,
        index_ltp=float(quote["last_price"]),
        as_of=as_of,
        strike_span=strike_span,
        now=now,
        session_close=session_close,
    )
