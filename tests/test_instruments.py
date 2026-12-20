"""Instrument discovery tests (Phase 1), using fully mocked API payloads."""

from __future__ import annotations

import datetime as dt

import pytest

from broker import instruments
from broker.instruments import (
    InstrumentDataError,
    InstrumentResolutionError,
    build_option_universe,
    discover_universe,
    infer_strike_interval,
    resolve_active_expiry,
    resolve_index,
    select_atm_strike,
)
from broker.upstox_client import UpstoxClient

AS_OF = dt.date(2026, 12, 13)
INDEX_KEY = "NSE_INDEX|Nifty 50"


class FakeApi:
    """Mocked Upstox REST surface for discovery tests."""

    def __init__(self, search_rows=None, contract_rows=None, ltp=None):
        self.search_rows = search_rows or []
        self.contract_rows = contract_rows or []
        self.ltp = ltp if ltp is not None else {"NSE_INDEX|Nifty 50": {"last_price": 24010.0}}
        self.contract_calls: list[dict] = []

    # UpstoxClient-compatible surface -------------------------------------
    def iter_search(self, query, **filters):
        yield from self.search_rows

    def get_option_contracts(self, underlying_key, expiry_date=None):
        self.contract_calls.append(
            {"instrument_key": underlying_key, "expiry_date": expiry_date}
        )
        return self.contract_rows

    def get_ltp(self, keys):
        out: dict = {}
        for key in keys:
            quote = self.ltp.get(key) or self.ltp.get(key.replace("|", ":"))
            if quote is not None:
                # Mirror live payloads, which key entries by colon form.
                out[key] = quote
                out[key.replace("|", ":")] = quote
        return out


def make_client(api: FakeApi) -> FakeApi:
    """Discovery modules duck-type the client surface; tests pass the fake."""
    return api


def index_rows() -> list[dict]:
    return [
        {"name": "NIFTY 50", "segment": "NSE_INDEX", "instrument_key": INDEX_KEY,
         "trading_symbol": "NIFTY 50", "exchange": "NSE"},
        {"name": "NIFTY BANK", "segment": "NSE_INDEX", "instrument_key": "NSE_INDEX|Nifty Bank",
         "trading_symbol": "NIFTY BANK", "exchange": "NSE"},
    ]


def contract_row(strike: float, option_type: str, expiry="2026-12-17", lot=75,
                 key=None, weekly=True) -> dict:
    return {
        "segment": "NSE_FO",
        "exchange": "NSE",
        "expiry": expiry,
        "instrument_key": key or f"NSE_FO:NIFTY2617{int(strike)}{option_type}",
        "exchange_token": "123",
        "trading_symbol": f"NIFTY {int(strike)} {option_type} 17 DEC 26",
        "tick_size": 0.05,
        "lot_size": lot,
        "instrument_type": option_type,
        "strike_price": strike,
        "minimum_lot": lot,
        "underlying_key": INDEX_KEY,
        "underlying_symbol": "NIFTY 50",
        "weekly": weekly,
    }


def full_contract_rows() -> list[dict]:
    rows = []
    for strike in (23850, 23900, 23950, 24000, 24050, 24100, 24150):
        for option_type in ("CE", "PE"):
            rows.append(contract_row(strike, option_type))
    # Older, already-expired contracts must be ignored during rollover.
    rows.append(contract_row(24000, "CE", expiry="2026-12-10"))
    return rows


# ---------------------------------------------------------------- resolve_index
def test_resolve_index_returns_exact_nse_index_instrument():
    api = FakeApi(search_rows=index_rows())
    index = resolve_index(make_client(api), "NIFTY 50")
    assert index.instrument_key == INDEX_KEY
    assert index.segment == "NSE_INDEX"
    assert index.trading_symbol == "NIFTY 50"


def test_resolve_index_rejects_unexpected_segment():
    rows = [dict(row, segment="BSE_INDEX") for row in index_rows()]
    api = FakeApi(search_rows=rows)
    with pytest.raises(InstrumentResolutionError, match="segment"):
        resolve_index(make_client(api), "NIFTY 50")


def test_resolve_index_fails_readably_when_search_returns_nothing():
    api = FakeApi(search_rows=[])
    with pytest.raises(InstrumentResolutionError, match="not found"):
        resolve_index(make_client(api), "NIFTY 50")


def test_resolve_index_ignores_similar_but_non_matching_names():
    rows = [
        dict(row, name="NIFTY BANK", trading_symbol="NIFTY BANK")
        for row in index_rows()
    ]
    api = FakeApi(search_rows=rows)
    with pytest.raises(InstrumentResolutionError):
        resolve_index(make_client(api), "NIFTY 50")


# ------------------------------------------------------- expiry and strikes
def test_active_expiry_is_earliest_on_or_after_as_of():
    expiry = resolve_active_expiry(
        ["2026-12-10", "2026-12-17", "2026-12-24"], AS_OF
    )
    assert expiry == dt.date(2026, 12, 17)


def test_active_expiry_rolls_over_when_nearest_contract_expired():
    expiry = resolve_active_expiry(["2026-12-10", "2026-12-24"], AS_OF)
    assert expiry == dt.date(2026, 12, 24)


def test_active_expiry_fails_when_every_contract_is_expired():
    with pytest.raises(InstrumentDataError, match="expired"):
        resolve_active_expiry(["2026-12-10"], AS_OF)


def test_active_expiry_rejects_malformed_dates():
    with pytest.raises(InstrumentDataError, match="date"):
        resolve_active_expiry(["17-12-2026"], AS_OF)


def test_strike_interval_inferred_from_most_common_gap():
    assert infer_strike_interval([23850, 23900, 23950, 24000, 24050]) == 50


def test_strike_interval_requires_two_distinct_strikes():
    with pytest.raises(InstrumentDataError, match="distinct strikes"):
        infer_strike_interval([24000])


def test_atm_strike_rounds_to_nearest_interval_step():
    assert select_atm_strike(24010.0, 50) == 24000
    assert select_atm_strike(24026.0, 50) == 24050
    assert select_atm_strike(24025.0, 50) == 24000  # banker-free midpoint check


def test_atm_strike_rejects_missing_ltp():
    with pytest.raises(InstrumentDataError, match="LTP unavailable"):
        select_atm_strike(None, 50)


# ------------------------------------------------------------- universe build
def test_build_universe_maps_contracts_around_atm():
    api = FakeApi(contract_rows=full_contract_rows(), ltp={INDEX_KEY: {"last_price": 24010.0}})
    index = instruments.IndexInstrument(
        instrument_key=INDEX_KEY, trading_symbol="NIFTY 50", name="NIFTY 50", segment="NSE_INDEX"
    )
    universe = build_option_universe(
        client=make_client(api), index=index, index_ltp=24010.0,
        as_of=AS_OF, strike_span=1,
    )
    assert universe.expiry == dt.date(2026, 12, 17)
    assert universe.strike_interval == 50
    assert universe.lot_size == 75
    assert universe.atm_strike == 24000
    # Span 1 => ATM and one strike each side, both option types.
    assert len(universe.monitored_contracts) == 6
    assert {c.strike for c in universe.monitored_contracts} == {23950, 24000, 24050}
    assert len(universe.contracts_of_type("CE")) == 3
    assert len(universe.contracts_of_type("PE")) == 3
    summary = universe.summary()
    assert summary["monitored_ce"] == 3 and summary["monitored_pe"] == 3
    assert summary["contracts_at_expiry"] == 14
    assert summary["malformed_rows_skipped"] == 0
    assert len(set(universe.monitoring_instrument_keys)) == 6


def test_build_universe_skips_and_counts_malformed_rows():
    rows = full_contract_rows()
    rows.append({"instrument_key": "NSE_FO:broken"})  # missing required fields
    rows.append(contract_row(24000, "XX"))  # invalid option type
    api = FakeApi(contract_rows=rows)
    index = instruments.IndexInstrument(
        instrument_key=INDEX_KEY, trading_symbol="NIFTY 50", name="NIFTY 50", segment="NSE_INDEX"
    )
    universe = build_option_universe(
        client=make_client(api), index=index, index_ltp=24010.0,
        as_of=AS_OF, strike_span=1,
    )
    assert universe.malformed_rows_skipped == 2
    assert universe.contracts_at_expiry == 14


def test_build_universe_fails_when_all_rows_malformed():
    api = FakeApi(contract_rows=[{"instrument_key": None}])
    index = instruments.IndexInstrument(
        instrument_key=INDEX_KEY, trading_symbol="NIFTY 50", name="NIFTY 50", segment="NSE_INDEX"
    )
    with pytest.raises(InstrumentDataError, match="no valid contract"):
        build_option_universe(
            client=make_client(api), index=index, index_ltp=24010.0,
            as_of=AS_OF, strike_span=1,
        )


def test_build_universe_fails_on_inconsistent_lot_sizes():
    rows = full_contract_rows()
    rows.append(contract_row(24200, "CE", lot=76))
    api = FakeApi(contract_rows=rows)
    index = instruments.IndexInstrument(
        instrument_key=INDEX_KEY, trading_symbol="NIFTY 50", name="NIFTY 50", segment="NSE_INDEX"
    )
    with pytest.raises(InstrumentDataError, match="lot sizes"):
        build_option_universe(
            client=make_client(api), index=index, index_ltp=24010.0,
            as_of=AS_OF, strike_span=1,
        )


def test_build_universe_uses_only_active_expiry_contracts():
    rows = [contract_row(24000, "CE", expiry="2026-12-10")]
    rows += full_contract_rows()
    api = FakeApi(contract_rows=rows)
    index = instruments.IndexInstrument(
        instrument_key=INDEX_KEY, trading_symbol="NIFTY 50", name="NIFTY 50", segment="NSE_INDEX"
    )
    universe = build_option_universe(
        client=make_client(api), index=index, index_ltp=24010.0,
        as_of=AS_OF, strike_span=1,
    )
    assert all(c.expiry == dt.date(2026, 12, 17) for c in universe.monitored_contracts)


def test_discover_universe_end_to_end_with_mocked_api():
    api = FakeApi(search_rows=index_rows(), contract_rows=full_contract_rows())
    universe = discover_universe(
        client=make_client(api), index_name="NIFTY 50",
        as_of=AS_OF, strike_span=15,
    )
    assert universe.underlying_index.instrument_key == INDEX_KEY
    assert api.contract_calls[0]["instrument_key"] == INDEX_KEY
    assert universe.expiry == dt.date(2026, 12, 17)
    assert universe.atm_strike == 24000
    assert len(universe.monitored_contracts) == 14  # all strikes within span


def test_discover_universe_fails_when_index_ltp_missing():
    api = FakeApi(
        search_rows=index_rows(),
        contract_rows=full_contract_rows(),
        ltp={INDEX_KEY: {"last_price": None}},
    )
    with pytest.raises(InstrumentDataError, match="LTP unavailable"):
        discover_universe(
            client=make_client(api), index_name="NIFTY 50",
            as_of=AS_OF, strike_span=15,
        )


def test_resolve_index_matches_live_upstox_name_casing():
    """Live feed returns the index name as 'Nifty 50'; config uses 'NIFTY 50'."""
    rows = [
        {"name": "Nifty 50", "segment": "NSE_INDEX", "instrument_key": INDEX_KEY,
         "trading_symbol": "NIFTY 50", "exchange": "NSE"},
        {"name": "Nifty Bank", "segment": "NSE_INDEX", "instrument_key": "NSE_INDEX|Nifty Bank",
         "trading_symbol": "NIFTY BANK", "exchange": "NSE"},
        {"name": "Nifty Next 50", "segment": "NSE_INDEX", "instrument_key": "NSE_INDEX|Nifty Next 50",
         "trading_symbol": "NIFTY NEXT 50", "exchange": "NSE"},
    ]
    api = FakeApi(search_rows=rows)
    index = resolve_index(make_client(api), "NIFTY 50")
    assert index.instrument_key == INDEX_KEY


def test_resolve_index_rejects_similar_names_despite_case_insensitivity():
    rows = [
        dict(row, name="Nifty Next 50", trading_symbol="NIFTY NEXT 50")
        for row in index_rows()
    ]
    api = FakeApi(search_rows=rows)
    with pytest.raises(InstrumentResolutionError):
        resolve_index(make_client(api), "NIFTY 50")


def test_discover_universe_matches_quote_key_colon_format():
    """Live quote responses key entries as 'NSE_INDEX:Nifty 50'."""
    api = FakeApi(
        search_rows=index_rows(),
        contract_rows=full_contract_rows(),
        ltp={"NSE_INDEX:Nifty 50": {"last_price": 24010.0}},
    )
    universe = discover_universe(
        client=make_client(api), index_name="NIFTY 50",
        as_of=AS_OF, strike_span=15,
    )
    assert universe.atm_strike == 24000


def test_discover_universe_still_fails_when_no_quote_for_index():
    api = FakeApi(
        search_rows=index_rows(),
        contract_rows=full_contract_rows(),
        ltp={"NSE_INDEX:Something Else": {"last_price": 24010.0}},
    )
    with pytest.raises(InstrumentDataError, match="LTP unavailable"):
        discover_universe(
            client=make_client(api), index_name="NIFTY 50",
            as_of=AS_OF, strike_span=15,
        )


# ------------------------------------------------------- equity underlyings
EQUITY_KEY = "NSE_EQ|INE044A01036"


def equity_rows() -> list[dict]:
    return [
        {"name": "SUN PHARMACEUTICAL IND L", "segment": "NSE_EQ",
         "instrument_key": EQUITY_KEY, "trading_symbol": "SUNPHARMA",
         "exchange": "NSE", "instrument_type": "EQ"},
        {"name": "SUN PHARMA ADV RES CO L", "segment": "NSE_EQ",
         "instrument_key": "NSE_EQ|INE232I01014", "trading_symbol": "SPARC",
         "exchange": "NSE", "instrument_type": "EQ"},
    ]


def test_resolve_equity_matches_trading_symbol_not_company_name():
    api = FakeApi(search_rows=equity_rows())
    underlying = instruments.resolve_equity(make_client(api), "sunpharma")
    assert underlying.instrument_key == EQUITY_KEY
    assert underlying.trading_symbol == "SUNPHARMA"
    assert underlying.segment == "NSE_EQ"


def test_resolve_equity_ignores_non_nse_eq_rows():
    rows = [dict(equity_rows()[0], segment="BSE_EQ", instrument_key="BSE_EQ|INE044A01036")]
    api = FakeApi(search_rows=rows)
    with pytest.raises(InstrumentResolutionError, match="not found in NSE EQ"):
        instruments.resolve_equity(make_client(api), "SUNPHARMA")


def test_resolve_underlying_rejects_unknown_type():
    with pytest.raises(InstrumentResolutionError, match="unsupported underlying type"):
        instruments.resolve_underlying(make_client(FakeApi()), "SUNPHARMA", "futures")


def test_resolve_underlying_index_type_keeps_index_behaviour():
    api = FakeApi(search_rows=index_rows())
    underlying = instruments.resolve_underlying(make_client(api), "NIFTY 50", "index")
    assert underlying.instrument_key == INDEX_KEY


def test_discover_universe_for_equity_uses_equity_key_for_chain_and_ltp():
    contracts = [
        contract_row(strike, side, expiry="2026-12-29", lot=350)
        for strike in (1680.0, 1700.0, 1720.0, 1740.0)
        for side in ("CE", "PE")
    ]
    api = FakeApi(
        search_rows=equity_rows(),
        contract_rows=contracts,
        ltp={EQUITY_KEY: {"last_price": 1712.5}},
    )
    universe = discover_universe(
        client=make_client(api), index_name="SUNPHARMA", as_of=AS_OF,
        strike_span=1, underlying_type="equity",
    )
    assert api.contract_calls[0]["instrument_key"] == EQUITY_KEY
    assert universe.underlying_index.segment == "NSE_EQ"
    assert universe.strike_interval == 20.0
    assert universe.atm_strike == 1720.0
    assert universe.lot_size == 350


# ------------------------------------------------------ min days to expiry
def test_min_days_to_expiry_rolls_to_next_month():
    expiries = ["2026-12-15", "2027-01-26"]
    assert resolve_active_expiry(expiries, AS_OF) == dt.date(2026, 12, 15)
    assert resolve_active_expiry(expiries, AS_OF, min_days_to_expiry=3) == dt.date(2027, 1, 26)


def test_min_days_to_expiry_boundary_is_inclusive():
    assert resolve_active_expiry(["2026-12-16"], AS_OF, min_days_to_expiry=3) == dt.date(2026, 12, 16)


def test_min_days_to_expiry_fails_readably_when_nothing_is_far_enough():
    with pytest.raises(InstrumentDataError, match="OPTION_MIN_DAYS_TO_EXPIRY"):
        resolve_active_expiry(["2026-12-15"], AS_OF, min_days_to_expiry=5)


def test_discover_universe_applies_min_days_to_expiry():
    contracts = [
        contract_row(strike, side, expiry=expiry, lot=350)
        for expiry in ("2026-12-15", "2027-01-26")
        for strike in (1700.0, 1720.0, 1740.0)
        for side in ("CE", "PE")
    ]
    api = FakeApi(search_rows=equity_rows(), contract_rows=contracts,
                  ltp={EQUITY_KEY: {"last_price": 1712.5}})
    universe = discover_universe(
        client=make_client(api), index_name="SUNPHARMA", as_of=AS_OF,
        strike_span=1, underlying_type="equity", min_days_to_expiry=4,
    )
    assert universe.expiry == dt.date(2027, 1, 26)


class SymbolKeyedLtpApi(FakeApi):
    """Mirrors live equity LTP payloads: keyed by trading symbol, ISIN key in instrument_token."""

    def get_ltp(self, keys):
        return {"NSE_EQ:SUNPHARMA": {"last_price": 2170.8, "instrument_token": EQUITY_KEY}}


def test_discover_universe_reads_equity_ltp_keyed_by_trading_symbol():
    contracts = [
        contract_row(strike, side, expiry="2026-12-29", lot=350)
        for strike in (2140.0, 2160.0, 2180.0, 2200.0)
        for side in ("CE", "PE")
    ]
    api = SymbolKeyedLtpApi(search_rows=equity_rows(), contract_rows=contracts)
    universe = discover_universe(
        client=make_client(api), index_name="SUNPHARMA", as_of=AS_OF,
        strike_span=1, underlying_type="equity",
    )
    assert universe.atm_strike == 2180.0
