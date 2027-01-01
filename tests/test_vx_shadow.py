"""Log-only VX shadow labels: definitions, storage and isolation."""
from __future__ import annotations
import datetime as dt
import sqlite3

import pytest

from data.operational_store import OperationalStore
from signals import vx_shadow
from strategy.vx import CandleView
from vx_fixtures import ZONE, candle, fake_signal, flat_series, session_start

DAY = dt.date(2026, 12, 14)


def series_ending_at(signal, count, base=25000.0, last_close=None):
    """`count` flat candles whose last one is the confirmation candle R."""
    start = signal.confirmation.start - dt.timedelta(minutes=count - 1)
    candles = flat_series(start, count, base=base)
    r = signal.confirmation
    candles[-1] = candle(r.start, r.open, r.high, r.low, r.close if last_close is None else last_close)
    return candles


def signal_at(direction="BULLISH", module="CONTINUE", close=25050.0, atr=10.0):
    return fake_signal(session_start(DAY, 11, 0), module=module, direction=direction, close=close, atr=atr)


def test_reject_module_gets_no_labels():
    sig = signal_at(module="REJECT")
    assert vx_shadow.compute_shadow_labels(series_ending_at(sig, 200), sig, DAY) is None


def test_ema50_conflict_bullish_below_ema_and_not_above():
    below = signal_at(close=24960.0)  # EMA of the flat 25000 series sits above R.close
    labels = vx_shadow.compute_shadow_labels(series_ending_at(below, 200), below, DAY)
    assert labels["ema50_conflict"] == 1 and labels["ema50_gap_atr"] < 0
    above = signal_at(close=25060.0)
    labels = vx_shadow.compute_shadow_labels(series_ending_at(above, 200), above, DAY)
    assert labels["ema50_conflict"] == 0 and labels["ema50_gap_atr"] > 0


def test_ema50_conflict_is_mirrored_for_bearish():
    sig = signal_at(direction="BEARISH", close=25060.0)  # above EMA = wrong side for a bear
    labels = vx_shadow.compute_shadow_labels(series_ending_at(sig, 200), sig, DAY)
    assert labels["ema50_conflict"] == 1 and labels["ema50_gap_atr"] < 0


def test_ema50_matches_direct_formula():
    sig = signal_at(close=25030.0)
    candles = series_ending_at(sig, 120)
    alpha, value = 2 / 51, candles[0].close
    for c in candles[1:]:
        value = alpha * c.close + (1 - alpha) * value
    labels = vx_shadow.compute_shadow_labels(candles, sig, DAY)
    assert labels["ema50_gap_atr"] == pytest.approx((sig.confirmation.close - value) / sig.atr, abs=1e-4)


def test_gap_exactly_zero_counts_as_conflict():
    sig = signal_at(close=25000.0)
    start = sig.confirmation.start - dt.timedelta(minutes=199)
    candles = [candle(start + dt.timedelta(minutes=i), 25000, 25000, 25000, 25000) for i in range(200)]
    labels = vx_shadow.compute_shadow_labels(candles, sig, DAY)
    assert labels["ema50_gap_atr"] == 0 and labels["ema50_conflict"] == 1


def test_short_history_stores_null_not_a_guess():
    sig = signal_at()
    labels = vx_shadow.compute_shadow_labels(series_ending_at(sig, 30), sig, DAY)
    assert labels["ema50_gap_atr"] is None and labels["ema50_conflict"] is None
    assert "INSUFFICIENT_HISTORY" in labels["note"]
    assert labels["history_len"] == 30


def test_unconverged_ema_is_noted():
    sig = signal_at()
    labels = vx_shadow.compute_shadow_labels(series_ending_at(sig, 80), sig, DAY)
    assert labels["ema50_conflict"] in (0, 1) and "EMA50_NOT_CONVERGED" in labels["note"]


def test_candles_after_r_are_ignored():
    sig = signal_at(close=24960.0)
    candles = series_ending_at(sig, 200)
    extra = candle(candles[-1].start + dt.timedelta(minutes=1), 26000, 26001, 25999, 26000)
    assert (vx_shadow.compute_shadow_labels(candles + [extra], sig, DAY)
            == vx_shadow.compute_shadow_labels(candles, sig, DAY))


def test_farside_bullish_boundary():
    # X midpoint = (close-5 + close-40)/2 = close - 22.5; R.low = close - 8 -> (14.5)/ATR
    sig = signal_at(close=25050.0, atr=10.0)
    assert vx_shadow.compute_shadow_labels(series_ending_at(sig, 200), sig, DAY)["farside_weak_bull"] == 0
    weak_atr = 14.5 / 0.3  # ATR so that far side = exactly 0.3 -> not weak (strict <)
    edge = signal_at(close=25050.0, atr=weak_atr)
    labels = vx_shadow.compute_shadow_labels(series_ending_at(edge, 200), edge, DAY)
    assert labels["farside_atr"] == pytest.approx(0.3, abs=1e-3)
    wider = signal_at(close=25050.0, atr=weak_atr + 1.0)
    assert vx_shadow.compute_shadow_labels(series_ending_at(wider, 200), wider, DAY)["farside_weak_bull"] == 1


def test_farside_flag_is_bullish_only_but_value_is_always_stored():
    sig = signal_at(direction="BEARISH", atr=100.0)
    labels = vx_shadow.compute_shadow_labels(series_ending_at(sig, 200), sig, DAY)
    assert labels["farside_weak_bull"] is None and labels["farside_atr"] is not None


def test_expiry_flags():
    sig = signal_at()
    candles = series_ending_at(sig, 200)
    assert vx_shadow.compute_shadow_labels(candles, sig, DAY)["expiry_day"] == 1
    assert vx_shadow.compute_shadow_labels(candles, sig, DAY + dt.timedelta(days=1))["expiry_day"] == 0
    unknown = vx_shadow.compute_shadow_labels(candles, sig, None)
    assert unknown["expiry_day"] is None and "EXPIRY_UNKNOWN" in unknown["note"]
    tuesday = dt.date(2026, 12, 15)
    tsig = fake_signal(session_start(tuesday, 11, 0))
    assert vx_shadow.compute_shadow_labels(series_ending_at(tsig, 200), tsig, DAY)["expiry_day_inferred"] == 1
    assert vx_shadow.compute_shadow_labels(candles, sig, DAY)["expiry_day_inferred"] == 0  # Monday


def test_store_roundtrip_is_idempotent_and_table_is_known():
    store = OperationalStore(":memory:")
    try:
        assert store.schema_version() == 7
        assert "vx_shadow_labels" in store.table_names()
        sig = signal_at()
        labels = vx_shadow.compute_shadow_labels(series_ending_at(sig, 200), sig, DAY)
        now = dt.datetime(2026, 12, 14, 11, 0, tzinfo=ZONE)
        assert store.record_vx_shadow_labels(labels, now) is True
        assert store.record_vx_shadow_labels(labels, now) is False
        store.record_vx_signal(sig, now)
    finally:
        store.close()


def test_store_ignores_out_of_range_flag():
    store = OperationalStore(":memory:")
    try:
        sig = signal_at()
        labels = vx_shadow.compute_shadow_labels(series_ending_at(sig, 200), sig, DAY)
        labels["ema50_conflict"] = 2
        # INSERT OR IGNORE: a CHECK violation stores nothing and never raises into the VX loop
        assert store.record_vx_shadow_labels(labels, dt.datetime(2026, 12, 14, 11, 0, tzinfo=ZONE)) is False
        assert store.row_counts()["vx_shadow_labels"] == 0
    finally:
        store.close()


def test_upgrade_from_v6_adds_table_and_keeps_rows(tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    store = OperationalStore(path)
    sig = signal_at()
    store.record_vx_signal(sig, dt.datetime(2026, 12, 14, 11, 0, tzinfo=ZONE))
    store.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE vx_shadow_labels")
    raw.execute("PRAGMA user_version = 6")
    raw.commit()
    raw.close()
    migrated = OperationalStore(path)
    try:
        assert migrated.schema_version() == 7
        assert "vx_shadow_labels" in migrated.table_names()
        assert migrated.row_counts()["vx_signals"] == 1
        assert (tmp_path / "ops.sqlite3.bak-v6").exists()
    finally:
        migrated.close()


def test_labels_module_imports_nothing_that_can_decide():
    source = open(vx_shadow.__file__).read()
    for forbidden in ("risk.", "vx_decision", "operational_store", "notifications", "broker"):
        assert forbidden not in source
