"""December 28, 2026 regression on REAL Upstox candles: the production VX module must reproduce the
frozen research replay (8 signals, 2 blocked by the position lock, 6 executed, 3 targets, 3 stops, +98.2 points).

Underlying-point simulation only. Option premium history (bid/ask, Greeks) does not exist for historical
candles, so nothing here says anything about option-premium performance."""
from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from scripts import vx_replay

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "nifty_2026-12-28_1m.json"
DAY = dt.date(2026, 12, 28)

# (confirmation-candle close time, direction, module) as produced by the frozen research run
EXPECTED_SIGNALS = [
    ("10:19", "BULLISH", "CONTINUE"), ("10:53", "BEARISH", "REJECT"), ("11:45", "BULLISH", "REJECT"),
    ("11:58", "BEARISH", "CONTINUE"), ("12:07", "BULLISH", "REJECT"), ("12:14", "BULLISH", "REJECT"),
    ("13:08", "BEARISH", "REJECT"), ("14:44", "BULLISH", "CONTINUE"),
]
# research trades: (entry time, entry, stop, target, exit time, exit, reason, net points)
EXPECTED_TRADES = [
    ("10:19", 25287.2, 25244.6, 25372.5, "11:22", 25372.5, "TARGET", 84.8),
    ("11:45", 25327.7, 25318.0, 25347.2, "11:58", 25318.0, "STOP", -10.2),
    ("12:07", 25303.7, 25277.7, 25355.6, "12:12", 25277.7, "STOP", -26.5),
    ("12:14", 25246.8, 25229.9, 25280.7, "12:18", 25280.7, "TARGET", 33.4),
    ("13:08", 25323.2, 25337.8, 25294.2, "13:23", 25294.2, "TARGET", 28.6),
    ("14:44", 25339.6, 25328.4, 25362.1, "14:50", 25328.4, "STOP", -11.7),
]


@pytest.fixture(scope="module")
def replay():
    return vx_replay.run(FIXTURE, DAY)


def test_the_eight_research_signals_are_detected_at_the_same_times(replay):
    trades, _ = replay
    got = [(t.signal.signal_time.strftime("%H:%M"), t.signal.direction, t.signal.module) for t in trades]
    assert got == EXPECTED_SIGNALS


def test_summary_matches_the_frozen_research_numbers(replay):
    _, summary = replay
    assert summary["signals_detected"] == 8
    assert summary["blocked_by_lock"] == 2 and summary["skipped_by_clamp"] == 0
    assert summary["executed"] == 6 and summary["targets"] == 3 and summary["stops"] == 3 and summary["eod"] == 0
    assert (summary["winners"], summary["losers"]) == (3, 3)
    assert summary["net_points"] == pytest.approx(98.2, abs=0.1)
    assert summary["profit_factor"] == pytest.approx(3.03, abs=0.01)
    assert summary["avg_r"] == pytest.approx(0.47, abs=0.01)


def test_each_executed_trade_matches_the_research_entry_stop_target_and_exit(replay):
    trades, _ = replay
    executed = [t for t in trades if t.status == "EXECUTED"]
    assert len(executed) == len(EXPECTED_TRADES)
    for trade, (entry_time, entry, stop, target, exit_time, exit_price, reason, net) in zip(executed, EXPECTED_TRADES):
        assert trade.entry_time.strftime("%H:%M") == entry_time
        assert trade.entry == pytest.approx(entry, abs=0.06) and trade.stop == pytest.approx(stop, abs=0.06)
        assert trade.target == pytest.approx(target, abs=0.06)
        assert trade.exit_time.strftime("%H:%M") == exit_time and trade.exit_reason == reason
        assert trade.exit_price == pytest.approx(exit_price, abs=0.06) and trade.net_points == pytest.approx(net, abs=0.06)


def test_the_two_blocked_signals_are_not_counted_as_executed_pnl(replay):
    trades, summary = replay
    blocked = [t for t in trades if t.status == "BLOCKED_LOCK"]
    assert [t.signal.signal_time.strftime("%H:%M") for t in blocked] == ["10:53", "11:58"]
    assert all(t.net_points is None and t.entry is None for t in blocked)
    assert summary["net_points"] == pytest.approx(sum(t.net_points for t in trades if t.status == "EXECUTED"), abs=0.06)


def test_live_style_incremental_detection_equals_batch_detection():
    candles = vx_replay.load_candles(FIXTURE)
    live = vx_replay.replay_incrementally(candles)
    from strategy.vx import detect_signals
    assert [s.signal_id for s in live] == [s.signal_id for s in detect_signals(candles)]
    assert len([s for s in live if s.signal_time.date() == DAY]) == 8


def test_the_fixture_is_real_two_session_data():
    candles = vx_replay.load_candles(FIXTURE)
    days = sorted({c.start.date() for c in candles})
    assert days == [dt.date(2026, 12, 24), DAY] and len(candles) == 750
    assert all(c.low <= min(c.open, c.close) and c.high >= max(c.open, c.close) for c in candles)
