"""Contract selection/evaluation tests (Phase 8) using mocked contracts and
quote views only (no network)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import pytest

from config import load_config
from options.contract_selector import (
    option_type_for,
    select_contract,
    target_strike,
)
from options.option_evaluator import (
    ContractQuoteView,
    OptionSettings,
    build_quote_views,
    evaluate_contract,
    option_settings_from_config,
    quote_view_from_quote,
)

ZONE = ZoneInfo("Asia/Kolkata")
NOW = dt.datetime(2026, 12, 14, 10, 30, tzinfo=ZONE)  # Monday, mid-session
EXPIRY = dt.date(2026, 12, 17)


@dataclass(frozen=True)
class Contract:
    instrument_key: str
    trading_symbol: str
    expiry: dt.date
    strike: float
    option_type: str
    lot_size: int = 65


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    direction: str
    expiry: object = None

    def is_expired_as_of(self, now) -> bool:
        return self.expiry is not None and now > self.expiry


def settings(**overrides) -> OptionSettings:
    params = dict(
        strike_offsets=(0, 1),
        max_spread_percent=5.0,
        min_bid_qty=100,
        min_volume=1000,
        min_oi=5000.0,
        min_premium=5.0,
        max_quote_age_seconds=10.0,
        expiry_day_cutoff="14:30",
        min_minutes_to_close=15,
        min_abs_delta=0.25,
        max_abs_delta=0.75,
        require_premium_confirmation=False,
    )
    params.update(overrides)
    return OptionSettings(**params)


def view(key="K", **overrides) -> ContractQuoteView:
    params = dict(
        instrument_key=key, ltp=100.0, bid_price=99.0, ask_price=101.0,
        bid_qty=500, ask_qty=500, volume_today=5000, oi=20000.0,
        greeks=None, iv=None, age_seconds=2.0, prior_ltp=95.0,
    )
    params.update(overrides)
    return ContractQuoteView(**params)


def contract(strike=26000.0, option_type="CE", expiry=EXPIRY, key=None):
    return Contract(
        instrument_key=key or f"{option_type}{int(strike)}",
        trading_symbol=f"NIFTY {int(strike)} {option_type}",
        expiry=expiry, strike=strike, option_type=option_type,
    )


def evaluate(v=None, c=None, now=NOW, cfg=None):
    return evaluate_contract(c or contract(), v if v is not None else view(),
                             now, cfg or settings())


def has(reasons, fragment):
    return any(fragment in reason for reason in reasons)


# ----------------------------------------------------------------- settings
def test_settings_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        OptionSettings(strike_offsets=()).validate()
    with pytest.raises(ValueError):
        OptionSettings(max_spread_percent=0.0).validate()
    with pytest.raises(ValueError):
        OptionSettings(min_abs_delta=0.8, max_abs_delta=0.5).validate()
    with pytest.raises(ValueError):
        OptionSettings(max_quote_age_seconds=0).validate()


# --------------------------------------------------------------- evaluation
def test_healthy_contract_passes_with_quality_and_reasons():
    result = evaluate()
    assert result.passed is True
    assert result.fail_reasons == ()
    assert result.quality is not None and 0.0 < result.quality <= 1.0
    assert has(result.pass_reasons, "spread")
    assert has(result.pass_reasons, "premium rising")
    assert result.metrics["spread_percent"] == pytest.approx(2.0)
    assert result.trading_symbol == "NIFTY 26000 CE"
    assert result.lot_size == 65


def test_stale_quote_is_rejected_and_unknown_age_blocks():
    stale = evaluate(view(age_seconds=30.0))
    assert not stale.passed and has(stale.fail_reasons, "stale quote")
    unknown = evaluate(view(age_seconds=None))
    assert not unknown.passed and has(unknown.fail_reasons, "freshness unverifiable")


def test_missing_ltp_or_no_view_blocks_immediately():
    assert has(evaluate(view(ltp=None)).fail_reasons, "no usable option LTP")
    result = evaluate_contract(contract(), None, NOW, settings())
    assert not result.passed and has(result.fail_reasons, "no usable option LTP")


def test_missing_or_crossed_bid_ask_blocks():
    missing = evaluate(view(bid_price=None))
    assert not missing.passed and has(missing.fail_reasons, "bid/ask unavailable")
    crossed = evaluate(view(bid_price=102.0, ask_price=100.0))
    assert not crossed.passed and has(crossed.fail_reasons, "crossed market")


def test_wide_spread_is_rejected_with_explicit_reason():
    result = evaluate(view(bid_price=90.0, ask_price=110.0))
    assert not result.passed
    assert has(result.fail_reasons, "excessive spread")
    assert result.metrics["spread_percent"] == pytest.approx(20.0)


def test_spread_boundary_is_inclusive():
    # spread 5.0 on mid 100 -> exactly 5.0%
    result = evaluate(view(bid_price=97.5, ask_price=102.5))
    assert result.passed is True


def test_thin_depth_low_volume_and_low_oi_are_rejected_separately():
    assert has(evaluate(view(bid_qty=10)).fail_reasons, "thin top-of-book depth")
    assert has(evaluate(view(volume_today=100)).fail_reasons, "low traded volume")
    assert has(evaluate(view(oi=100.0)).fail_reasons, "low open interest")


def test_missing_depth_and_volume_are_critical_but_missing_oi_is_a_caution():
    assert has(evaluate(view(bid_qty=None)).fail_reasons, "depth quantities unavailable")
    assert has(evaluate(view(volume_today=None)).fail_reasons, "traded volume unavailable")
    result = evaluate(view(oi=None))
    assert result.passed is True
    assert "open_interest" in result.unavailable
    assert has(result.cautions, "open interest not supplied")


def test_cheap_premium_below_floor_is_rejected():
    result = evaluate(view(ltp=3.0, bid_price=2.95, ask_price=3.05))
    assert not result.passed and has(result.fail_reasons, "below the 5 floor")


def test_falling_premium_contradicts_long_option_setup():
    result = evaluate(view(prior_ltp=110.0))
    assert not result.passed and has(result.fail_reasons, "premium falling")


def test_missing_prior_premium_is_caution_unless_confirmation_required():
    relaxed = evaluate(view(prior_ltp=None))
    assert relaxed.passed and "premium_change" in relaxed.unavailable
    assert has(relaxed.cautions, "premium movement unconfirmed")
    strict = evaluate(view(prior_ltp=None), cfg=settings(require_premium_confirmation=True))
    assert not strict.passed and has(strict.fail_reasons, "premium confirmation required")
    flat_strict = evaluate(view(prior_ltp=100.0), cfg=settings(require_premium_confirmation=True))
    assert not flat_strict.passed and has(flat_strict.fail_reasons, "premium unchanged")


def test_greeks_used_only_when_reliable():
    ok = evaluate(view(greeks={"delta": 0.5, "theta": -2.0, "gamma": 0.01, "vega": 3.0, "rho": 0.1}))
    assert ok.passed and ok.metrics["delta"] == 0.5
    out_of_range = evaluate(view(greeks={"delta": 0.9, "theta": -1.0, "gamma": 0.0, "vega": 1.0, "rho": 0.0}))
    assert not out_of_range.passed and has(out_of_range.fail_reasons, "|delta|")
    zero_block = evaluate(view(greeks={"delta": 0.0, "theta": 0.0, "gamma": 0.0, "vega": 0.0, "rho": 0.0}))
    assert zero_block.passed and "greeks" in zero_block.unavailable
    none_block = evaluate(view(greeks=None))
    assert none_block.passed and has(none_block.cautions, "not reliably supplied")


def test_outside_hours_and_near_close_are_blocked():
    before_open = dt.datetime(2026, 12, 14, 9, 0, tzinfo=ZONE)
    after_close = dt.datetime(2026, 12, 14, 15, 45, tzinfo=ZONE)
    near_close = dt.datetime(2026, 12, 14, 15, 20, tzinfo=ZONE)
    assert has(evaluate(now=before_open).fail_reasons, "outside trading hours")
    assert has(evaluate(now=after_close).fail_reasons, "outside trading hours")
    assert has(evaluate(now=near_close).fail_reasons, "minutes to close")


def test_expired_and_expiry_day_rules():
    expired = evaluate(c=contract(expiry=dt.date(2026, 12, 10)))
    assert not expired.passed and has(expired.fail_reasons, "contract expired")

    expiry_day_morning = evaluate(c=contract(expiry=dt.date(2026, 12, 14)))
    assert expiry_day_morning.passed
    assert has(expiry_day_morning.cautions, "expiry day")

    late = dt.datetime(2026, 12, 14, 14, 45, tzinfo=ZONE)
    expiry_day_late = evaluate(c=contract(expiry=dt.date(2026, 12, 14)), now=late)
    assert not expiry_day_late.passed
    assert has(expiry_day_late.fail_reasons, "cutoff")

    tomorrow = evaluate(c=contract(expiry=dt.date(2026, 12, 15)))
    assert has(tomorrow.cautions, "expires tomorrow")


def test_quality_prefers_tight_spread_and_depth_not_cheaper_price():
    tight = evaluate(view(ltp=200.0, bid_price=199.5, ask_price=200.5, prior_ltp=190.0))
    wide = evaluate(view(ltp=50.0, bid_price=49.0, ask_price=51.0, prior_ltp=48.0))
    assert tight.passed and wide.passed
    assert tight.quality > wide.quality  # price level is irrelevant to quality


def test_quote_view_helpers_project_collector_quotes():
    @dataclass
    class Quote:
        instrument_key: str
        ltp: float | None = 10.0
        bid_price: float | None = 9.9
        ask_price: float | None = 10.1
        bid_qty: int | None = 200
        ask_qty: int | None = 200
        volume_today: int | None = 4000
        oi: float | None = 9000.0
        greeks: dict | None = None
        iv: float | None = None

    quote = Quote("K1")
    prior = Quote("K1", ltp=9.0)
    projected = quote_view_from_quote(quote, 1.5, prior)
    assert projected.ltp == 10.0 and projected.prior_ltp == 9.0
    assert projected.age_seconds == 1.5
    assert quote_view_from_quote(None, None) is None

    views = build_quote_views(
        ["K1", "K2"],
        quote_lookup=lambda key: quote if key == "K1" else None,
        age_lookup=lambda key: 2.0,
        prior_lookup=lambda key: prior,
    )
    assert set(views) == {"K1"}


# ----------------------------------------------------------------- selection
def universe():
    contracts = []
    for strike in (25950.0, 26000.0, 26050.0, 26100.0):
        contracts.append(contract(strike, "CE"))
        contracts.append(contract(strike, "PE"))
    contracts.append(contract(26000.0, "CE", expiry=dt.date(2026, 12, 24), key="CE26000-NEXT"))
    return contracts


def views_for(contracts, **per_key):
    views = {}
    for item in contracts:
        overrides = per_key.get(item.instrument_key, {})
        views[item.instrument_key] = view(item.instrument_key, **overrides)
    return views


def test_option_type_and_target_strike_mapping():
    assert option_type_for("BULLISH") == "CE"
    assert option_type_for("BEARISH") == "PE"
    with pytest.raises(ValueError):
        option_type_for("SIDEWAYS")
    assert target_strike(26000.0, 50.0, "CE", 1) == 26050.0
    assert target_strike(26000.0, 50.0, "CE", -1) == 25950.0
    assert target_strike(26000.0, 50.0, "PE", 1) == 25950.0
    assert target_strike(26000.0, 50.0, "PE", -1) == 26050.0


def test_no_candidate_means_no_selection_attempt():
    contracts = universe()
    result = select_contract(None, contracts, 26000.0, 50.0, EXPIRY,
                             views_for(contracts), NOW, settings())
    assert result.selected is None and result.considered == ()
    assert has(result.reasons, "no directional setup candidate")


def test_bullish_candidate_selects_only_ce_contracts():
    contracts = universe()
    candidate = Candidate("c-bull", "BULLISH")
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views_for(contracts), NOW, settings())
    assert result.option_type == "CE"
    assert result.selected is not None and result.selected.option_type == "CE"
    assert all(a.option_type == "CE" for a in result.considered)
    assert all(a.expiry == EXPIRY for a in result.considered)  # next expiry ignored
    assert result.setup_candidate_id == "c-bull"


def test_bearish_candidate_selects_only_pe_contracts_with_mirrored_offsets():
    contracts = universe()
    candidate = Candidate("c-bear", "BEARISH")
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views_for(contracts), NOW, settings(strike_offsets=(1,)))
    assert result.option_type == "PE"
    assert result.selected.strike == 25950.0  # one step OTM for a put
    assert result.selected.option_type == "PE"


def test_selection_ranks_by_quality_not_by_cheapest_premium():
    contracts = universe()
    candidate = Candidate("c1", "BULLISH")
    views = views_for(
        contracts,
        CE26000=dict(ltp=60.0, bid_price=58.5, ask_price=61.5, volume_today=1500,
                     bid_qty=120, ask_qty=120),
        CE26050=dict(ltp=250.0, bid_price=249.9, ask_price=250.1, volume_today=20000,
                     bid_qty=900, ask_qty=900),
    )
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views, NOW, settings())
    assert result.selected.strike == 26050.0  # tighter and deeper, though pricier
    assert has(result.reasons, "never by price")


def test_failing_contracts_are_excluded_and_reasons_recorded():
    contracts = universe()
    candidate = Candidate("c1", "BULLISH")
    views = views_for(contracts, CE26000=dict(age_seconds=60.0))
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views, NOW, settings())
    assert result.selected.strike == 26050.0
    failed = [a for a in result.considered if not a.passed]
    assert failed and has(failed[0].fail_reasons, "stale quote")
    assert has(result.reasons, "FAIL")


def test_all_contracts_failing_leaves_nothing_selected():
    contracts = universe()
    candidate = Candidate("c1", "BULLISH")
    views = views_for(
        contracts,
        CE26000=dict(bid_price=None), CE26050=dict(volume_today=None),
    )
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views, NOW, settings())
    assert result.selected is None
    assert has(result.reasons, "no evaluated contract passed")
    assert all(not a.passed for a in result.considered)


def test_missing_monitored_contract_is_reported_not_guessed():
    contracts = [c for c in universe() if not (c.option_type == "CE" and c.strike == 26050.0)]
    candidate = Candidate("c1", "BULLISH")
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views_for(contracts), NOW, settings())
    assert result.unresolved_offsets == (1,)
    assert has(result.reasons, "not guessed")
    assert result.selected is not None and result.selected.strike == 26000.0


def test_missing_quote_view_blocks_that_contract():
    contracts = universe()
    candidate = Candidate("c1", "BULLISH")
    views = views_for(contracts)
    views.pop("CE26000")
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views, NOW, settings(strike_offsets=(0,)))
    assert result.selected is None
    assert has(result.considered[0].fail_reasons, "no usable option LTP")


def test_expired_candidate_is_refused():
    contracts = universe()
    candidate = Candidate("c1", "BULLISH", expiry=NOW - dt.timedelta(minutes=1))
    result = select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                             views_for(contracts), NOW, settings())
    assert result.selected is None
    assert has(result.reasons, "setup candidate has expired")


def test_selection_cannot_modify_the_setup_candidate():
    contracts = universe()
    candidate = Candidate("c1", "BULLISH")
    before = (candidate.candidate_id, candidate.direction, candidate.expiry)
    select_contract(candidate, contracts, 26000.0, 50.0, EXPIRY,
                    views_for(contracts), NOW, settings())
    assert (candidate.candidate_id, candidate.direction, candidate.expiry) == before
    with pytest.raises(Exception):
        candidate.direction = "BEARISH"  # frozen dataclass: no silent change


def test_option_settings_bridge_from_typed_config():
    env = {"UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}
    config = load_config(env=env)
    bridged = option_settings_from_config(config)
    assert bridged.strike_offsets == (0, 1)
    assert bridged.max_spread_percent == 5.0
    assert bridged.market_open == "09:15" and bridged.market_close == "15:30"
    assert bridged.require_premium_confirmation is False


# ------------------------------------------------- quote sanity and executable prices
def good_contract():
    return Contract("K", "NIFTY 26000 CE 17 DEC 26", EXPIRY, 26000.0, "CE")


def test_executable_sides_are_recorded_entry_on_ask_exit_on_bid():
    result = evaluate_contract(good_contract(), view(), NOW, settings())
    assert result.passed
    assert result.metrics["entry_price_basis"] == "ASK" and result.metrics["exit_price_basis"] == "BID"
    assert result.metrics["bid"] == 99.0 and result.metrics["ask"] == 101.0
    assert result.metrics["bid_qty"] == 500 and result.metrics["ask_qty"] == 500


def test_an_old_ltp_outside_a_fresh_spread_is_a_caution_not_a_rejection():
    stale_trade = view(ltp=80.0, bid_price=99.0, ask_price=101.0, age_seconds=1.0, prior_ltp=79.0)
    result = evaluate_contract(good_contract(), stale_trade, NOW, settings())
    assert result.passed, result.fail_reasons
    assert result.metrics["ltp_outside_spread_percent"] > 3.0
    assert any("older than the displayed market" in c for c in result.cautions)


def test_ltp_inside_the_spread_raises_no_mismatch_caution():
    result = evaluate_contract(good_contract(), view(), NOW, settings())
    assert result.metrics["ltp_outside_spread_percent"] == 0.0
    assert not any("older than the displayed market" in c for c in result.cautions)


def test_ltp_mismatch_tolerance_is_configurable_and_can_be_disabled():
    far = view(ltp=96.0, prior_ltp=95.0)  # 3 points under a 99 bid
    assert any("older" in c for c in evaluate_contract(good_contract(), far, NOW, settings(ltp_mismatch_percent=1.0)).cautions)
    assert not any("older" in c for c in evaluate_contract(good_contract(), far, NOW, settings(ltp_mismatch_percent=0.0)).cautions)


def test_a_stale_feed_is_still_rejected_whatever_the_ltp():
    result = evaluate_contract(good_contract(), view(age_seconds=45.0), NOW, settings())
    assert not result.passed and any("stale quote" in r for r in result.fail_reasons)


def test_a_crossed_market_is_rejected_and_missing_bid_ask_is_explicit():
    crossed = evaluate_contract(good_contract(), view(bid_price=102.0, ask_price=101.0), NOW, settings())
    assert not crossed.passed and any("crossed market" in r for r in crossed.fail_reasons)
    no_book = evaluate_contract(good_contract(), view(bid_price=None, ask_price=None), NOW, settings())
    assert not no_book.passed and any("bid/ask unavailable" in r for r in no_book.fail_reasons)
    assert "entry_price_basis" in no_book.metrics  # the limitation is explicit, not silent


def test_gamma_is_reported_only_when_the_greeks_are_reliable():
    reliable = view(greeks={"delta": 0.5, "gamma": 0.004, "theta": -3.0, "vega": 10.0, "rho": 0.1})
    assert evaluate_contract(good_contract(), reliable, NOW, settings()).metrics["gamma"] == 0.004
    zeros = view(greeks={"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0, "rho": 0.0})
    assert "gamma" not in evaluate_contract(good_contract(), zeros, NOW, settings()).metrics
    assert "gamma" not in evaluate_contract(good_contract(), view(), NOW, settings()).metrics


def test_spread_percentage_and_days_to_expiry_are_stored_in_the_metrics():
    result = evaluate_contract(good_contract(), view(bid_price=98.0, ask_price=102.0), NOW, settings())
    assert result.metrics["spread_percent"] == pytest.approx(4.0)
    assert result.metrics["days_to_expiry"] == 3 and result.metrics["quote_age_seconds"] == 2.0
