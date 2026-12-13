"""Feature-calculation tests (Phase 4) against known-answer fixtures."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import pytest

from features import (
    FeatureSnapshot,
    build_feature_snapshot,
    summarize_snapshot,
)
from features.option_chain import (
    ContractObservation,
    compute_chain_metrics,
    observation_from_quote,
)
from features.technical import (
    FeatureResult,
    atr,
    ema,
    ema_pair,
    prior_close,
    rsi,
    session_range,
    swing_levels,
    vwap,
)
from features.volatility import (
    build_volatility_features,
    realized_volatility,
    volatility_expansion,
)

ZONE = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class SimpleCandle:
    start: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: int | None


@dataclass(frozen=True)
class SimpleContract:
    instrument_key: str
    option_type: str
    strike: float


@dataclass(frozen=True)
class SimpleQuote:
    instrument_key: str
    oi: float | None = None
    volume_today: int | None = None
    ltp: float | None = None
    close_price: float | None = None


def candle(minute: int, high: float, low: float, close: float,
           volume: int | None = None, open_: float | None = None) -> SimpleCandle:
    return SimpleCandle(
        start=dt.datetime(2026, 12, 14, 9, minute, tzinfo=ZONE),
        open=(open_ if open_ is not None else close),
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


# --------------------------------------------------------------------- EMA
def test_ema_known_answer_small_series():
    # values 1..5, period 3: seed SMA(1,2,3)=2, alpha=0.5:
    # ema(4)=2+0.5*(4-2)=3, ema(5)=3+0.5*(5-3)=4
    assert ema([1, 2, 3, 4, 5], 3) == FeatureResult("ema3", 4.0, True)


def test_ema_warm_up_is_enforced_not_approximated():
    values = list(range(1, 25))
    assert ema(values, 20).available is True
    result = ema(values[:19], 20)
    assert result.available is False
    assert "warm-up" in result.detail
    pair = ema_pair(values)
    assert pair["ema20"].available is True
    assert pair["ema50"].available is False  # 24 values < 50
    assert pair["ema50"].value is None


# --------------------------------------------------------------------- RSI
def test_rsi_extremes_and_warm_up():
    rising = [float(i) for i in range(1, 20)]
    falling = [float(20 - i) for i in range(20)]
    assert rsi(rising).value == pytest.approx(100.0)
    assert rsi(falling).value == pytest.approx(0.0)
    short = rsi(rising[:10])
    assert short.available is False and "warm-up" in short.detail
    flat = rsi([50.0] * 20)
    assert flat.available is False and "no price movement" in flat.detail


def test_rsi_exact_wilder_recurrence_known_answer():
    # closes [1,2,3,2,3], period 2 -> changes +1,+1,-1,+1
    # seed: avg gain=(1+1)/2=1, avg loss=(0+0)/2=0
    # smooth step 1: gain=(1*1+0)/2=0.5, loss=(0*1+1)/2=0.5
    # smooth step 2: gain=(0.5*1+1)/2=0.75, loss=(0.5*1+0)/2=0.25
    # RS=3 -> RSI=100-100/4=75
    result = rsi([1.0, 2.0, 3.0, 2.0, 3.0], period=2)
    assert result.available is True
    assert result.value == pytest.approx(75.0)


def test_rsi_literature_series_lands_in_sane_band():
    # Independent check: simple-average RSI over the final 14 changes of
    # this series computes to ~69; Wilder smoothing on short history stays
    # within a few points of that reference.
    closes = [
        44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42,
        45.60, 45.24, 45.13, 44.90, 44.66, 45.32, 45.56, 45.90,
    ]
    changes = [b - a for a, b in zip(closes, closes[1:])]
    window = changes[-14:]
    avg_gain = sum(c for c in window if c > 0) / 14
    avg_loss = sum(-c for c in window if c < 0) / 14
    simple_reference = 100 - 100 / (1 + avg_gain / avg_loss)
    result = rsi(closes)
    assert result.available is True
    assert abs(result.value - simple_reference) <= 5.0


# --------------------------------------------------------------------- ATR
def test_atr_known_answer_period_two():
    # TR sequence 1, 3, 2 -> seed avg(1,3)=2, Wilder smoothing: (2*1+2)/2=2
    candles = [
        candle(0, high=100, low=100, close=100),
        candle(1, high=101, low=100, close=100),  # TR=1
        candle(2, high=103, low=100, close=102),  # TR=3
        candle(3, high=104, low=102, close=103),   # TR=2
    ]
    result = atr(candles, period=2)
    assert result.available is True
    assert result.value == pytest.approx(2.0)


def test_atr_warm_up_enforced():
    candles = [
        candle(0, high=101, low=99, close=100),
        candle(1, high=102, low=100, close=101),
    ]
    result = atr(candles, period=14)
    assert result.available is False and "warm-up" in result.detail


# -------------------------------------------------------------------- VWAP
def test_vwap_known_answer_with_volume():
    candles = [
        candle(0, high=11, low=9, close=10, volume=10),
        candle(1, high=12, low=10, close=11, volume=20),
    ]
    result = vwap(candles)
    # typical prices 10 and 11: (10*10 + 11*20)/30 = 320/30
    assert result.value == pytest.approx(320.0 / 30.0)
    assert result.available is True


def test_vwap_unavailable_without_volume_or_candles():
    missing_volume = [
        candle(0, high=11, low=9, close=10, volume=None),
        candle(1, high=12, low=10, close=11, volume=5),
    ]
    result = vwap(missing_volume)
    assert result.available is False
    assert "volume" in result.detail
    assert vwap([]).available is False


# ----------------------------------------------------- range/swings/close
def test_session_range_and_swing_levels_known_answer():
    candles = [
        candle(0, high=3, low=1, close=2),
        candle(1, high=4, low=1, close=3),
        candle(2, high=9, low=0.5, close=8),  # swing high 9 and swing low 0.5
        candle(3, high=4, low=1, close=3),
        candle(4, high=3, low=1, close=2),
    ]
    ranges = session_range(candles)
    assert ranges["session_high"].value == 9.0
    assert ranges["session_low"].value == 0.5
    assert ranges["session_range"].value == 8.5
    swings = swing_levels(candles)
    assert swings.available is True
    assert swings.value["highs"] == [9.0]
    assert swings.value["lows"] == [0.5]
    too_short = swing_levels(candles[:2])
    assert too_short.available is False and "warm-up" in too_short.detail
    empty = session_range([])
    assert empty["session_high"].available is False


def test_prior_close_availability_follows_feed_field():
    assert prior_close(None).available is False
    assert prior_close(SimpleQuote("k", close_price=None)).available is False
    result = prior_close(SimpleQuote("k", close_price=25719.45))
    assert result.available is True and result.value == 25719.45


# ------------------------------------------------------------- volatility
def test_realized_volatility_known_behaviour():
    constant = [100.0] * 12
    result = realized_volatility(constant)
    assert result.available is True and result.value == pytest.approx(0.0)
    short = realized_volatility([100.0, 101.0, 100.5])
    assert short.available is False and "warm-up" in short.detail


def test_volatility_expansion_ratio_and_warm_up():
    calm_then_wild = [100.0 + 0.1 * i for i in range(15)] + [
        100.0 + (-1) ** i * (1.0 + 0.1 * i) for i in range(15)
    ]
    result = volatility_expansion(calm_then_wild, window=30)
    assert result.available is True and result.value > 1.0
    insufficient = volatility_expansion([100.0] * 20, window=30)
    assert insufficient.available is False
    zero_baseline = volatility_expansion([100.0] * 30, window=30)
    assert zero_baseline.available is False  # zero-dispersion baseline


def test_volatility_feature_bundle_reports_both_metrics():
    bundle = build_volatility_features([100.0] * 12)
    assert set(bundle) == {"realized_volatility", "volatility_expansion"}
    assert bundle["realized_volatility"].available is True


# ------------------------------------------------------------ option chain
def contracts() -> list[SimpleContract]:
    return [
        SimpleContract("CE1", "CE", 26000.0),
        SimpleContract("CE2", "CE", 26050.0),
        SimpleContract("PE1", "PE", 26000.0),
        SimpleContract("PE2", "PE", 26050.0),
    ]


def current_observations() -> dict[str, ContractObservation]:
    return {
        "CE1": ContractObservation("CE1", oi=100.0, volume_today=1000, ltp=50.0),
        "CE2": ContractObservation("CE2", oi=200.0, volume_today=2000, ltp=80.0),
        "PE1": ContractObservation("PE1", oi=300.0, volume_today=1500, ltp=40.0),
        "PE2": ContractObservation("PE2", oi=100.0, volume_today=500, ltp=30.0),
    }


def prior_observations() -> dict[str, ContractObservation]:
    return {
        "CE1": ContractObservation("CE1", oi=90.0, volume_today=800, ltp=45.0),
        "PE1": ContractObservation("PE1", oi=350.0, volume_today=1700, ltp=44.0),
    }


def row(metrics, key):
    return {r.instrument_key: r for r in metrics.strikes}[key]


def test_chain_metrics_known_answers_with_prior():
    metrics = compute_chain_metrics(
        contracts(), current_observations(), prior_observations()
    )
    assert metrics.ce_oi_total == 300.0
    assert metrics.pe_oi_total == 400.0
    assert metrics.pcr.available is True
    assert metrics.pcr.value == pytest.approx(400.0 / 300.0)
    assert "scope: monitored strikes only" in metrics.pcr.detail

    ce1 = row(metrics, "CE1")
    assert (ce1.oi, ce1.oi_change, ce1.volume_change, ce1.premium_change) == (
        100.0, 10.0, 200, 5.0,
    )
    pe1 = row(metrics, "PE1")
    assert (pe1.oi_change, pe1.volume_change, pe1.premium_change) == (-50.0, -200, -4.0)
    ce2 = row(metrics, "CE2")
    assert ce2.oi_change is None and ce2.volume_change is None

    coverage = metrics.coverage
    assert coverage["contracts"] == 4
    assert coverage["with_oi"] == 4
    assert coverage["with_oi_change"] == 2
    assert coverage["with_volume_change"] == 2
    assert coverage["with_premium"] == 4
    assert coverage["with_premium_change"] == 2


def test_chain_metrics_without_prior_leave_changes_unavailable():
    metrics = compute_chain_metrics(contracts(), current_observations(), None)
    assert metrics.pcr.available is True  # OI totals still valid
    assert metrics.coverage["with_oi_change"] == 0
    assert all(r.oi_change is None for r in metrics.strikes)


def test_chain_metrics_pcr_unavailable_without_oi():
    observations = {
        key: ContractObservation(key, oi=None, volume_today=100, ltp=10.0)
        for key in ("CE1", "PE1")
    }
    metrics = compute_chain_metrics(
        contracts()[:1] + [contracts()[2]], observations, None
    )
    assert metrics.pcr.available is False
    assert "open interest missing" in metrics.pcr.detail
    assert metrics.coverage["with_oi"] == 0


def test_observation_projection_preserves_missing_fields():
    projected = observation_from_quote(SimpleQuote("PE2", oi=None, volume_today=None))
    assert projected == ContractObservation("PE2", oi=None, volume_today=None, ltp=None)
    full = observation_from_quote(
        SimpleQuote("CE1", oi=12.0, volume_today=7, ltp=3.5)
    )
    assert (full.oi, full.volume_today, full.ltp) == (12.0, 7, 3.5)


# ------------------------------------------------------- snapshot assembly
def test_snapshot_with_no_history_reports_unavailability_everywhere():
    snapshot = build_feature_snapshot(
        index_candles_1m=[],
        index_quote=None,
        option_contracts=contracts(),
        option_quotes_current={},
        option_quotes_prior=None,
    )
    assert isinstance(snapshot, FeatureSnapshot)
    assert snapshot.price  # feature names present
    assert all(r.available is False for r in snapshot.price.values())
    assert all(r.available is False for r in snapshot.volatility.values())
    assert snapshot.chain.coverage["contracts"] == 4
    assert snapshot.chain.coverage["with_premium"] == 0
    summary = summarize_snapshot(snapshot)
    assert "unavailable" in summary["price_features"]["ema20"]
    assert summary["pcr"].startswith("unavailable")
    assert summary["chain_coverage"]["contracts"] == 4


def test_snapshot_with_warm_history_exposes_available_features():
    candles = [
        candle(minute=i, high=100.0 + i + 1, low=100.0 + i - 1,
               close=100.0 + i, volume=10 + i)
        for i in range(51)
    ]
    quotes = {
        contract.instrument_key: SimpleQuote(
            contract.instrument_key,
            oi=100.0 if contract.option_type == "CE" else 150.0,
            volume_today=1000,
            ltp=50.0,
        )
        for contract in contracts()
    }
    prior = {
        "CE1": SimpleQuote("CE1", oi=90.0, volume_today=800, ltp=45.0),
    }
    snapshot = build_feature_snapshot(
        index_candles_1m=candles,
        index_quote=SimpleQuote("IDX", close_price=25719.45),
        option_contracts=contracts(),
        option_quotes_current=quotes,
        option_quotes_prior=prior,
    )
    assert snapshot.price["ema20"].available is True
    assert snapshot.price["ema50"].available is True
    assert snapshot.price["rsi"].available is True
    assert snapshot.price["atr"].available is True
    assert snapshot.price["vwap"].available is True
    assert snapshot.price["prior_close"].value == 25719.45
    assert snapshot.price["session_high"].value == pytest.approx(151.0)
    assert snapshot.volatility["realized_volatility"].available is True
    assert snapshot.chain.pcr.available is True
    ce1_row = row(snapshot.chain, "CE1")
    assert ce1_row.oi_change == 10.0 and ce1_row.premium_change == 5.0


def test_snapshot_tolerates_contracts_with_no_quote_yet():
    """Regression: the main loop crashed when the feed had not yet delivered a
    quote for some contract (collector.quote() returned None)."""
    quotes = {
        "CE1": SimpleQuote("CE1", oi=100.0, volume_today=1000, ltp=50.0),
        "CE2": None,   # never ticked / feed still connecting
        "PE1": None,
        "PE2": SimpleQuote("PE2", oi=100.0, volume_today=500, ltp=30.0),
    }
    snapshot = build_feature_snapshot(
        index_candles_1m=[],
        index_quote=None,
        option_contracts=contracts(),
        option_quotes_current=quotes,
        option_quotes_prior={"CE1": None, "PE2": SimpleQuote("PE2", oi=90.0, ltp=29.0)},
    )
    by_key = {row.instrument_key: row for row in snapshot.chain.strikes}
    assert by_key["CE1"].premium == 50.0
    assert by_key["CE2"].premium is None and by_key["PE1"].oi is None
    assert by_key["PE2"].oi_change == 10.0
    assert snapshot.chain.coverage["with_premium"] == 2
