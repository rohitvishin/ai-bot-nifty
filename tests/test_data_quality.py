"""Data-quality monitor and signal gate tests (Phase 3)."""

from __future__ import annotations

import pytest

from data.data_quality import (
    DataQualityMonitor,
    DataQualityResult,
    DataQualityState,
    InstrumentInputs,
    data_gate,
)


def monitor(**overrides) -> DataQualityMonitor:
    params = dict(warmup_minutes=5, gap_window_minutes=15, stale_after_seconds=15)
    params.update(overrides)
    return DataQualityMonitor(**params)


def inputs(**overrides) -> InstrumentInputs:
    params = dict(
        quote_present=True,
        ltp_valid=True,
        last_update_age_seconds=2.0,
        completed_1m_candles=10,
        recent_gap_minutes=0,
    )
    params.update(overrides)
    return InstrumentInputs(**params)


def test_monitor_rejects_nonpositive_thresholds():
    with pytest.raises(ValueError):
        DataQualityMonitor(warmup_minutes=-1, gap_window_minutes=15, stale_after_seconds=15)
    with pytest.raises(ValueError):
        DataQualityMonitor(warmup_minutes=5, gap_window_minutes=0, stale_after_seconds=15)


def test_missing_quote_is_invalid():
    result = monitor().evaluate("IDX", inputs(quote_present=False))
    assert result.state is DataQualityState.INVALID
    assert any("no quote" in reason for reason in result.reasons)


def test_unusable_price_is_invalid():
    result = monitor().evaluate("IDX", inputs(ltp_valid=False))
    assert result.state is DataQualityState.INVALID


def test_stale_wins_over_gap_and_history():
    m = monitor()
    stale_age = inputs(
        last_update_age_seconds=30.0,
        completed_1m_candles=1,
        recent_gap_minutes=3,
    )
    result = m.evaluate("IDX", stale_age)
    assert result.state is DataQualityState.STALE


def test_unknown_age_is_stale():
    result = monitor().evaluate("IDX", inputs(last_update_age_seconds=None))
    assert result.state is DataQualityState.STALE


def test_gap_detected_after_freshness_passes():
    result = monitor().evaluate("IDX", inputs(recent_gap_minutes=2))
    assert result.state is DataQualityState.GAP_DETECTED
    assert any("missing candle minute" in r for r in result.reasons)


def test_insufficient_history_below_warmup():
    result = monitor().evaluate("IDX", inputs(completed_1m_candles=4))
    assert result.state is DataQualityState.INSUFFICIENT_HISTORY


def test_healthy_when_all_conditions_met():
    result = monitor().evaluate("IDX", inputs())
    assert result.state is DataQualityState.HEALTHY
    assert result.instrument_key == "IDX"


def test_evaluation_is_deterministic():
    m = monitor()
    snapshot = inputs(recent_gap_minutes=1)
    first = m.evaluate("IDX", snapshot)
    second = m.evaluate("IDX", snapshot)
    assert first == second
    assert isinstance(first, DataQualityResult)


def test_gate_blocks_on_any_non_healthy_instrument():
    m = monitor()
    healthy = m.evaluate("IDX", inputs())
    stale = m.evaluate("OPT", inputs(last_update_age_seconds=99.0))
    gap = m.evaluate("OPT2", inputs(recent_gap_minutes=1))
    allowed, blocking = data_gate({"IDX": healthy, "OPT": stale, "OPT2": gap})
    assert allowed is False
    assert set(blocking) == {"OPT", "OPT2"}
    assert blocking["OPT"][0] == "STALE"
    assert blocking["OPT2"][0] == "GAP_DETECTED"


def test_gate_allows_only_when_every_required_instrument_is_healthy():
    m = monitor()
    results = {
        key: m.evaluate(key, inputs())
        for key in ("IDX", "OPT_A", "OPT_B")
    }
    allowed, blocking = data_gate(results)
    assert allowed is True
    assert blocking == {}
