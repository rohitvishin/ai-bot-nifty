"""Exit rules, executable pricing and MAE/MFE tracking for active opportunities."""
from __future__ import annotations

import dataclasses
import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from data.operational_store import OperationalStore, OpportunityDraft, signal_id_for
from notifications.message_formatter import build_alert_view, format_alert
from signals.opportunity_monitor import MonitorSettings, OpportunityMonitor
from test_active_opportunity_lock import variant
from test_opportunities import KEY, SIGNAL_TIME, Clock, ms

ZONE = ZoneInfo("Asia/Kolkata")
INDEX = "NSE_INDEX|Nifty 50"


@pytest.fixture()
def store():
    instance = OperationalStore(":memory:")
    yield instance
    instance.close()


class Market:
    """Mutable stand-ins for the collector's quote store and the 1m candle series."""

    def __init__(self):
        self.quotes: dict[str, SimpleNamespace] = {}
        self.ages: dict[str, float] = {}
        self.candles: list = []

    def set_option(self, ltp, bid, ts, age=0.5):
        self.quotes[KEY] = SimpleNamespace(ltp=ltp, bid_price=bid, exchange_ts_ms=ts)
        self.ages[KEY] = age


def draft(bundle, decision=None, context=None, seed=None):
    decision = decision or bundle.decision
    text = format_alert(build_alert_view(
        signal_id_for(decision.idempotency_key), decision, bundle.regime_label,
        bundle.candidate, bundle.score, bundle.assessment, bundle.spot, 1))
    return OpportunityDraft(
        "TRENDING_BULLISH",
        {"normalized_score": 81.0, "coverage_percent": 90.0, "version": "2.0",
         "components": {}, "unavailable": []},
        text, context=context, excursion_seed=seed,
    )


BULLISH_CONTEXT = {"exit_invalidation_level": 25980.0, "exit_reference_level": 25990.0,
                   "entry_spot": 26000.0, "scoring_version": "2.0"}
BULLISH_SEED = {"entry_underlying": 26000.0, "entry_premium": 100.0}


def setup(bundle, store, context=BULLISH_CONTEXT, seed=BULLISH_SEED, decision=None, advance=60):
    decision = decision or bundle.decision
    outcome, signal_id = store.record_signal(decision, 5, draft(bundle, decision, context, seed))
    assert signal_id
    clock = Clock(SIGNAL_TIME + dt.timedelta(seconds=advance))
    market = Market()
    monitor = OpportunityMonitor(
        store,
        MonitorSettings(close_time="15:30", max_price_age_seconds=30.0,
                        max_quote_age_seconds=15.0, timezone="Asia/Kolkata"),
        clock,
        segment_provider=lambda: "NORMAL_OPEN",
        underlying_key=INDEX,
        quote_lookup=lambda key: market.quotes.get(key),
        age_lookup=lambda key: market.ages.get(key),
        candles_provider=lambda: list(market.candles),
    )
    monitor.refresh()
    return signal_id, clock, market, monitor


def stamp(clock, age=1.0):
    return ms(clock.now - dt.timedelta(seconds=age))


def option_tick(monitor, clock, market, ltp, bid, age=1.0):
    ts = stamp(clock, age)
    market.set_option(ltp, bid, ts)
    monitor.on_quote(KEY, {"ltp": ltp, "exchange_ts_ms": ts})


def spot_tick(monitor, clock, price, age=1.0):
    monitor.on_quote(INDEX, {"ltp": price, "exchange_ts_ms": stamp(clock, age)})


def candle(start, close):
    return SimpleNamespace(start=start, close=close)


# ------------------------------------------------------------- executable pricing
def test_target_requires_the_bid_not_just_the_ltp(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    option_tick(monitor, clock, market, ltp=121.0, bid=118.0)   # last trade is above, bid is not
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    option_tick(monitor, clock, market, ltp=121.0, bid=120.5)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["observed_premium"] == 120.5
    assert row["exit_reason"] == "TARGET_PREMIUM" and row["exit_price_basis"] == "BID"
    text = store.get_notification(f"outcome:{signal_id}:TARGET_HIT")["message_text"]
    assert "Observed Premium: 120.50 (BID)" in text


def test_stop_is_priced_on_the_bid_and_reported_as_a_premium_stop(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    option_tick(monitor, clock, market, ltp=95.0, bid=89.0)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "STOP_LOSS_HIT" and row["observed_premium"] == 89.0
    assert row["exit_reason"] == "STOP_PREMIUM" and row["exit_price_basis"] == "BID"


def test_missing_bid_falls_back_to_ltp_and_says_so(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    option_tick(monitor, clock, market, ltp=121.0, bid=None)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["exit_price_basis"] == "LTP_FALLBACK"
    assert "(LTP, no bid available)" in store.get_notification(
        f"outcome:{signal_id}:TARGET_HIT")["message_text"]


def test_stale_option_prices_never_trigger_an_exit(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    option_tick(monitor, clock, market, ltp=95.0, bid=85.0, age=120.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"


# --------------------------------------------------------- underlying exit rules
def test_underlying_invalidation_ends_the_opportunity_priced_on_the_bid(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    option_tick(monitor, clock, market, ltp=98.0, bid=97.0)       # fresh executable quote
    spot_tick(monitor, clock, 25985.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    spot_tick(monitor, clock, 25979.5)                            # trades through 25980
    row = store.get_opportunity(signal_id)
    assert row["status"] == "STOP_LOSS_HIT" and row["exit_reason"] == "UNDERLYING_INVALIDATION"
    assert row["observed_premium"] == 97.0 and row["exit_price_basis"] == "BID"
    text = store.get_notification(f"outcome:{signal_id}:STOP_LOSS_HIT")["message_text"]
    assert "Exit rule: Underlying invalidation level traded" in text
    assert "Observed Premium: 97.00 (BID)" in text and "Stop-Loss: 90.00" not in text


def test_underlying_exit_is_still_recorded_when_no_option_quote_is_usable(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    spot_tick(monitor, clock, 25970.0)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "STOP_LOSS_HIT" and row["observed_premium"] is None
    assert row["exit_price_basis"] == "UNAVAILABLE"
    text = store.get_notification(f"outcome:{signal_id}:STOP_LOSS_HIT")["message_text"]
    assert "Observed Premium: unavailable" in text


def test_completed_candle_close_back_through_the_level_exits(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store, advance=200)
    first_after_alert = SIGNAL_TIME.replace(second=0) + dt.timedelta(minutes=1)
    market.candles = [candle(first_after_alert, 25995.0)]          # holds the level
    monitor.sweep(clock.now, True, market.quotes.get, market.ages.get)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    market.candles.append(candle(first_after_alert + dt.timedelta(minutes=1), 25988.0))
    monitor.sweep(clock.now, True, market.quotes.get, market.ages.get)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "STOP_LOSS_HIT" and row["exit_reason"] == "UNDERLYING_CANDLE_CLOSE"
    assert "closed at 25988" in row["outcome_detail"]


def test_the_alert_minute_candle_and_unfinished_candles_do_not_count(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store, advance=100)
    alert_minute = SIGNAL_TIME.replace(second=0)
    forming = alert_minute + dt.timedelta(minutes=1)               # ends after `now`: still forming
    market.candles = [candle(alert_minute, 25950.0), candle(forming, 25950.0)]
    clock.now = alert_minute + dt.timedelta(minutes=1, seconds=40)  # 10:31:40, forming ends 10:32:00
    monitor.sweep(clock.now, True, market.quotes.get, market.ages.get)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"


def test_bearish_rules_mirror_the_bullish_ones(bundle, store):
    pe = variant(bundle, 1, "PE")
    context = {"exit_invalidation_level": 26020.0, "exit_reference_level": 26010.0, "entry_spot": 26000.0}
    signal_id, clock, market, monitor = setup(bundle, store, context=context, decision=pe)
    market.quotes[pe.plan.instrument_key] = SimpleNamespace(
        ltp=98.0, bid_price=96.5, exchange_ts_ms=stamp(clock))
    market.ages[pe.plan.instrument_key] = 0.5
    spot_tick(monitor, clock, 26015.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"   # above entry but not through 26020
    spot_tick(monitor, clock, 26020.5)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "STOP_LOSS_HIT" and row["exit_reason"] == "UNDERLYING_INVALIDATION"
    assert row["observed_premium"] == 96.5


def test_first_rule_to_fire_wins_and_later_events_change_nothing(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    option_tick(monitor, clock, market, ltp=121.0, bid=120.5)
    spot_tick(monitor, clock, 25900.0)
    option_tick(monitor, clock, market, ltp=80.0, bid=79.0)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "TARGET_HIT" and row["exit_reason"] == "TARGET_PREMIUM"
    assert store.notification_counts()["PENDING"] == 2              # alert + exactly one outcome


def test_stale_pre_alert_or_future_underlying_ticks_are_ignored(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    spot_tick(monitor, clock, 25900.0, age=120.0)                   # stale
    monitor.on_quote(INDEX, {"ltp": 25900.0, "exchange_ts_ms": ms(SIGNAL_TIME - dt.timedelta(seconds=5))})
    monitor.on_quote(INDEX, {"ltp": 25900.0, "exchange_ts_ms": stamp(clock, age=-60.0)})
    monitor.on_quote(INDEX, {"ltp": float("nan"), "exchange_ts_ms": stamp(clock)})
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"


def test_opportunities_without_stored_rules_use_premium_rules_only(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store, context=None, seed=None)
    spot_tick(monitor, clock, 25000.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"
    option_tick(monitor, clock, market, ltp=95.0, bid=89.0)
    assert store.get_opportunity(signal_id)["exit_reason"] == "STOP_PREMIUM"


def test_closed_segment_pauses_the_underlying_rules_too(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    monitor._segment_provider = lambda: "NORMAL_CLOSE"
    spot_tick(monitor, clock, 25900.0)
    assert store.get_opportunity(signal_id)["status"] == "ACTIVE"


def test_end_of_day_close_records_the_exit_reason_and_a_fresh_bid(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    clock.now = SIGNAL_TIME.replace(hour=15, minute=30, second=1)
    market.set_option(104.0, 103.0, stamp(clock))
    monitor.sweep(clock.now, True, market.quotes.get, market.ages.get)
    row = store.get_opportunity(signal_id)
    assert row["status"] == "CLOSED_BY_TIME" and row["exit_reason"] == "CLOSED_BY_TIME"
    assert row["observed_premium"] == 103.0 and row["exit_price_basis"] == "BID"


# ---------------------------------------------------------------------- MAE / MFE
def test_underlying_and_premium_excursions_are_tracked_with_timestamps(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    spot_tick(monitor, clock, 26010.0)
    clock.advance(seconds=10)
    spot_tick(monitor, clock, 25985.0)
    clock.advance(seconds=10)
    spot_tick(monitor, clock, 26025.0)
    for bid in (104.0, 96.0, 110.0):
        clock.advance(seconds=1)
        option_tick(monitor, clock, market, ltp=bid + 1, bid=bid)
    state = monitor.excursions_for(signal_id)
    assert state["underlying_mfe"] == 25.0 and state["underlying_mae"] == 15.0
    assert state["premium_mfe"] == 10.0 and state["premium_mae"] == 4.0
    assert state["premium_basis"] == "BID" and state["observations"] == 3
    assert state["underlying_mfe_at"].startswith("2026-12-14T10:31") and state["underlying_mae_at"]


def test_excursions_are_persisted_at_finalization_and_survive_a_restart(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    first = OperationalStore(path)
    signal_id, clock, market, monitor = setup(bundle, first)
    spot_tick(monitor, clock, 26012.0)
    clock.advance(seconds=10)
    monitor.sweep(clock.now, True, market.quotes.get, market.ages.get)   # throttled persist
    first.close()

    reopened = OperationalStore(path)
    market2 = Market()
    resumed = OpportunityMonitor(
        reopened, MonitorSettings(), Clock(SIGNAL_TIME + dt.timedelta(seconds=90)),
        segment_provider=lambda: "NORMAL_OPEN", underlying_key=INDEX,
        quote_lookup=market2.quotes.get, age_lookup=market2.ages.get,
        candles_provider=lambda: [],
    )
    resumed.refresh()
    assert resumed.excursions_for(signal_id)["underlying_mfe"] == 12.0
    # The stored exit rules are restored too: a breach after the restart still exits.
    resumed._clock.now = SIGNAL_TIME + dt.timedelta(seconds=100)
    resumed.on_quote(INDEX, {"ltp": 25970.0, "exchange_ts_ms": ms(resumed._clock.now - dt.timedelta(seconds=1))})
    row = reopened.get_opportunity(signal_id)
    assert row["exit_reason"] == "UNDERLYING_INVALIDATION"
    final = reopened.get_excursions(signal_id)
    assert final["underlying_mfe"] == 12.0 and final["underlying_mae"] == 30.0
    reopened.close()


def test_final_excursions_include_the_window_from_alert_to_outcome(bundle, store):
    signal_id, clock, market, monitor = setup(bundle, store)
    spot_tick(monitor, clock, 26030.0)
    option_tick(monitor, clock, market, ltp=121.0, bid=120.5)
    saved = store.get_excursions(signal_id)
    assert saved["underlying_mfe"] == 30.0 and saved["premium_mfe"] == pytest.approx(20.5)
    assert saved["entry_underlying"] == 26000.0 and saved["entry_premium"] == 100.0


def test_active_opportunity_lock_still_blocks_a_second_signal(bundle, store):
    setup(bundle, store)
    second = variant(bundle, 2)
    outcome, _ = store.record_signal(second, 5, draft(bundle, second, BULLISH_CONTEXT, BULLISH_SEED))
    assert outcome.name == "ACTIVE_OPPORTUNITY_EXISTS"
