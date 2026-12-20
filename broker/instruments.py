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
- Active expiry is the earliest contract expiry on/after the current exchange
  date, which also implements expiry rollover across sessions.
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

CE = "CE"
PE = "PE"

UNDERLYING_INDEX = "index"
UNDERLYING_EQUITY = "equity"
UNDERLYING_TYPES = (UNDERLYING_INDEX, UNDERLYING_EQUITY)


class InstrumentResolutionError(Exception):
    """The requested instrument could not be resolved from valid metadata."""


class InstrumentDataError(Exception):
    """Instrument metadata was missing, inconsistent or unusable."""


@dataclass(frozen=True)
class IndexInstrument:
    """The option underlying: an NSE index or, for stock options, an NSE equity."""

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


def resolve_equity(client: UpstoxClient, symbol: str) -> IndexInstrument:
    """Resolve an NSE equity (e.g. SUNPHARMA) as the option underlying.

    Equities match on trading symbol only: Upstox returns the company name
    (e.g. "SUN PHARMACEUTICAL IND L") in `name`. Only NSE_EQ rows qualify.
    """
    rows = list(client.iter_search(query=symbol, exchanges="NSE", segments="EQ"))
    target = _normalize_name(symbol)
    exact = [
        row
        for row in rows
        if _normalize_name(row.get("trading_symbol")) == target
        and row.get("segment") == "NSE_EQ"
    ]

    if not exact:
        raise InstrumentResolutionError(
            f"equity {symbol!r} not found in NSE EQ instrument search "
            f"({len(rows)} candidate rows returned; no identifier guessed)"
        )
    row = exact[0]
    return IndexInstrument(
        instrument_key=str(_require(row, "instrument_key")),
        trading_symbol=str(_require(row, "trading_symbol")),
        name=str(_require(row, "name")),
        segment="NSE_EQ",
    )


def resolve_underlying(
    client: UpstoxClient, name: str, underlying_type: str = UNDERLYING_INDEX
) -> IndexInstrument:
    """Resolve the option underlying by type: an NSE index or an NSE equity."""
    if underlying_type == UNDERLYING_INDEX:
        return resolve_index(client, name)
    if underlying_type == UNDERLYING_EQUITY:
        return resolve_equity(client, name)
    raise InstrumentResolutionError(
        f"unsupported underlying type {underlying_type!r}; "
        f"expected one of {', '.join(UNDERLYING_TYPES)}"
    )


def resolve_active_expiry(
    expiry_values: typing.Iterable[typing.Any],
    as_of: dt.date,
    min_days_to_expiry: int = 0,
) -> dt.date:
    """Earliest expiry on/after `as_of`; implements expiry rollover.

    `min_days_to_expiry` (calendar days) skips expiries that are too close,
    e.g. to avoid holding physically settled stock options into expiry week.
    0 keeps the nearest expiry, including today's.
    """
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
    eligible = [e for e in upcoming if (e - as_of).days >= min_days_to_expiry]
    if not eligible:
        raise InstrumentDataError(
            f"no option expiry is at least {min_days_to_expiry} days after "
            f"{as_of.isoformat()} (latest listed: {upcoming[-1].isoformat()}); "
            "lower OPTION_MIN_DAYS_TO_EXPIRY"
        )
    return eligible[0]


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
    min_days_to_expiry: int = 0,
) -> OptionUniverse:
    """Build the ATM-centred monitoring universe for CE and PE contracts."""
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

    active_expiry = expiry or resolve_active_expiry(
        (row.get("expiry") for row in rows), as_of, min_days_to_expiry
    )
    at_expiry = [c for c in parsed if c.expiry == active_expiry]
    if not at_expiry:
        raise InstrumentDataError(
            f"no valid contracts resolved for active expiry "
            f"{active_expiry.isoformat()}"
        )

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

    return OptionUniverse(
        underlying_index=index,
        expiry=active_expiry,
        strike_interval=strike_interval,
        lot_size=lot_size,
        atm_strike=atm_strike,
        monitored_contracts=monitored,
        contracts_at_expiry=len(at_expiry),
        malformed_rows_skipped=skipped,
    )


def _quote_for_key(quotes: dict, instrument_key: str) -> typing.Optional[dict]:
    """Fetch a quote by instrument key, tolerating Upstox key-format drift.

    Instrument metadata uses pipe-separated keys ("NSE_INDEX|Nifty 50") while
    quote responses key entries by colon form ("NSE_INDEX:Nifty 50"), or by
    trading symbol for equities ("NSE_EQ:SUNPHARMA").
    """
    if not isinstance(quotes, dict):
        return None
    quote = quotes.get(instrument_key)
    if isinstance(quote, dict):
        return quote
    colon_key = instrument_key.replace("|", ":")
    quote = quotes.get(colon_key)
    if isinstance(quote, dict):
        return quote
    # Equities are keyed by trading symbol ("NSE_EQ:SUNPHARMA"); the ISIN-based
    # instrument key is only present in each entry's `instrument_token`.
    for candidate in quotes.values():
        if isinstance(candidate, dict) and candidate.get("instrument_token") == instrument_key:
            return candidate
    return None


def discover_universe(
    client: UpstoxClient,
    index_name: str,
    as_of: dt.date,
    strike_span: int,
    underlying_type: str = UNDERLYING_INDEX,
    min_days_to_expiry: int = 0,
) -> OptionUniverse:
    """End-to-end discovery: underlying -> LTP -> active expiry -> monitoring set."""
    index = resolve_underlying(client, index_name, underlying_type)
    quotes = client.get_ltp([index.instrument_key])
    quote = _quote_for_key(quotes, index.instrument_key)
    if quote is None or quote.get("last_price") is None:
        raise InstrumentDataError(
            "underlying LTP unavailable from the market-quote API; cannot compute "
            "the ATM strike (no value fabricated)"
        )
    return build_option_universe(
        client=client,
        index=index,
        index_ltp=float(quote["last_price"]),
        as_of=as_of,
        strike_span=strike_span,
        min_days_to_expiry=min_days_to_expiry,
    )
