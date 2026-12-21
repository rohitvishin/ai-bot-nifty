"""Strategy-context layer: seeding, structure, room, timeframes, leg, breakout."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from broker.upstox_client import UpstoxApiError
from data import history
from data.candle_builder import Candle
from intelligence import breakout_quality as bq
from intelligence import leg_maturity as lm
from intelligence import market_structure as ms
from intelligence import mtf_context as mtf
from intelligence.strategy_assessment import (
    assess_candidate,
    build_market_context,
)
from intelligence.strategy_settings import StrategySettings

ZONE = ZoneInfo("Asia/Kolkata")
S = StrategySettings()
KEY = "NSE_INDEX|Nifty 50"


def at(day: int, hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, hour, minute, second, tzinfo=ZONE)


def candle(start, o, h, l, c, minutes=1) -> Candle:
    return Candle(KEY, f"{minutes}m", start, o, h, l, c, None, True, minutes, minutes)


def session(day, closes, minutes=5, start=(9, 15), spread=4.0):
    """One session of candles walking through `closes` (open = previous close)."""
    out, previous = [], closes[0]
    begin = at(day, *start)
    for i, close in enumerate(closes):
        high = max(previous, close) + spread / 2
        low = min(previous, close) - spread / 2
        out.append(candle(begin + dt.timedelta(minutes=i * minutes), previous, high, low, close, minutes))
        previous = close
    return out


# ------------------------------------------------------------------ history
def row(ts, o, h, l, c, v=0):
    return [ts, o, h, l, c, v, 0]


def parse(rows, interval=5, now=at(21, 11, 0)):
    return history.parse_candle_rows(rows, KEY, interval, "Asia/Kolkata", "09:15", "15:30", now)


def test_parse_drops_forming_malformed_and_out_of_session_rows():
    rows = [
        row("2026-12-21T10:55:00+05:30", 100, 102, 99, 101),   # complete (ends 11:00)
        row("2026-12-21T11:00:00+05:30", 101, 103, 100, 102),  # forming at 11:00:00? ends 11:05 -> dropped
        row("2026-12-18T09:15:00+05:30", 100, 99, 98, 100),    # high below open: inconsistent
        row("2026-12-18T08:00:00+05:30", 100, 101, 99, 100),   # outside the session
        row("2026-12-18T09:17:00+05:30", 100, 101, 99, 100),   # off the 5m grid
        ["bad", 1, 2, 3, 4],
        row("2026-12-18T15:25:00+05:30", 100, 101, 99, 100),   # last candle of the day
    ]
    candles, skipped = parse(rows)
    assert [c.start.strftime("%d %H:%M") for c in candles] == ["18 15:25", "21 10:55"]
    assert skipped == 4
    assert all(c.complete and c.timeframe == "5m" for c in candles)


def test_parse_orders_oldest_first_and_deduplicates():
    rows = [
        row("2026-12-18T09:20:00+05:30", 1, 2, 1, 2),
        row("2026-12-18T09:15:00+05:30", 1, 2, 1, 2),
        row("2026-12-18T09:15:00+05:30", 1, 3, 1, 3),
    ]
    candles, _ = parse(rows)
    assert [c.start.minute for c in candles] == [15, 20]
    assert candles[0].high == 3  # the later duplicate wins


class SeedClient:
    def __init__(self, hist=None, intraday=None, hist_error=None, intraday_error=None):
        self.hist, self.intraday = hist or [], intraday or []
        self.hist_error, self.intraday_error = hist_error, intraday_error
        self.calls = []

    def get_historical_candles(self, key, interval, to_date, from_date):
        self.calls.append(("hist", key, interval, to_date, from_date))
        if self.hist_error:
            raise self.hist_error
        return self.hist

    def get_intraday_candles(self, key, interval):
        self.calls.append(("intraday", key, interval))
        if self.intraday_error:
            raise self.intraday_error
        return self.intraday


def fetch(client, now=at(21, 9, 0)):
    return history.fetch_seed_candles(client, KEY, 15, now, "Asia/Kolkata", "09:15", "15:30")


def test_fetch_seed_requests_previous_sessions_up_to_yesterday():
    client = SeedClient(hist=[row("2026-12-18T09:15:00+05:30", 1, 2, 1, 2)])
    result = fetch(client)
    assert result.ok and result.sessions == 1
    assert client.calls[0] == ("hist", KEY, 15, "2026-12-20", "2026-12-11")


def test_fetch_seed_tolerates_missing_intraday_but_reports_history_failure():
    ok = fetch(SeedClient(hist=[row("2026-12-18T09:15:00+05:30", 1, 2, 1, 2)],
                          intraday_error=UpstoxApiError(400, None, "no data")))
    assert ok.ok and "intraday" in ok.detail
    failed = fetch(SeedClient(hist_error=UpstoxApiError(500, None, "boom")))
    assert not failed.ok and failed.candles == () and "unavailable" in failed.detail
    empty = fetch(SeedClient())
    assert not empty.ok


# ---------------------------------------------------------------- structure
def test_swings_are_found_per_session_and_never_pair_across_days():
    day1 = session(18, [100, 101, 102, 101, 100, 99], spread=0.0)
    day2 = session(21, [105, 104, 103, 104, 105, 106], spread=0.0)
    highs, lows = ms.fractal_swings(day1 + day2, 2)
    assert [p for p, _ in highs] == [102]   # day-1 peak
    assert [p for p, _ in lows] == [103]    # day-2 trough, not mixed with day 1


def test_clustering_merges_nearby_levels_and_sums_scores():
    zones = ms.cluster_levels(
        [(100.0, 2.0, "15m_swing"), (101.0, 3.0, "prev_high"), (130.0, 1.0, "5m_swing")], 3.0
    )
    assert len(zones) == 2
    assert zones[0].score == 5.0 and zones[0].price == pytest.approx(100.6)
    assert set(zones[0].sources) == {"15m_swing", "prev_high"}
    assert zones[1].score == 1.0


def snapshot_with(levels):
    return ms.StructureSnapshot(True, "test", tuple(ms.Level(p, s, ("test",)) for p, s in levels))


def test_ce_room_uses_next_meaningful_level_above_and_ignores_weak_ones():
    snap = snapshot_with([(25550, 3.0), (25640, 1.0), (25660, 3.0), (25700, 4.0)])
    room = ms.assess_room("CE", 25600.0, 25590.0, snap, S)
    assert room.available and not room.open_room
    assert room.level_price == 25660 and room.room_points == 60.0
    assert room.room_ratio == pytest.approx(6.0)


def test_pe_room_uses_next_level_below():
    snap = snapshot_with([(25550, 3.0), (25590, 2.0), (25700, 4.0)])
    room = ms.assess_room("PE", 25600.0, 25610.0, snap, S)
    assert room.level_price == 25590 and room.room_ratio == pytest.approx(1.0)


def test_room_is_open_when_no_meaningful_level_lies_ahead():
    room = ms.assess_room("CE", 25600.0, 25590.0, snapshot_with([(25500, 3.0)]), S)
    assert room.available and room.open_room and room.room_ratio is None


def test_room_unavailable_without_structure_spot_or_stop():
    not_ready = ms.StructureSnapshot(False, "no candles")
    assert not ms.assess_room("CE", 25600.0, 25590.0, not_ready, S).available
    snap = snapshot_with([])
    assert not ms.assess_room("CE", None, 25590.0, snap, S).available
    assert not ms.assess_room("CE", 25600.0, 25600.0, snap, S).available


def test_underlying_move_for_premium_gain_uses_gamma_only_when_supplied():
    move, basis = ms.underlying_move_for_premium_gain(20.0, 0.5)
    assert (move, basis) == (40.0, "delta")
    move_g, basis_g = ms.underlying_move_for_premium_gain(20.0, 0.5, gamma=0.01)
    assert basis_g == "delta+gamma" and 0 < move_g < 40.0
    # check: delta*x + 0.5*gamma*x^2 == gain
    assert 0.5 * move_g + 0.5 * 0.01 * move_g ** 2 == pytest.approx(20.0)
    assert ms.underlying_move_for_premium_gain(20.0, 0.0) == (None, "unavailable")


def test_structure_snapshot_builds_previous_session_gap_and_opening_range():
    prev_closes = [25600 + (i % 6) * 10 for i in range(75)]   # 75 x 5m = one session
    prev = session(18, prev_closes)
    today_closes = [25650 + i * 2 for i in range(12)]          # 09:15-10:10
    today = session(21, today_closes)
    snap = ms.build_structure_snapshot(
        prev + today, [], [], at(21, 10, 15), 12.0, S
    )
    assert snap.ready
    assert snap.previous_close == prev[-1].close
    assert snap.previous_high == max(c.high for c in prev)
    assert snap.open_price == today[0].open
    assert snap.gap_points == pytest.approx(today[0].open - prev[-1].close, abs=0.01)
    assert snap.opening_range_high == max(c.high for c in today[:3])
    assert snap.session_high == max(c.high for c in today)


def test_structure_not_ready_without_atr_or_candles():
    assert not ms.build_structure_snapshot([], [], [], at(21, 10, 0), None, S).ready
    assert not ms.build_structure_snapshot([], [], [], at(21, 10, 0), 10.0, S).ready


# --------------------------------------------------------- higher timeframes
def trending(direction, count=70, step=3.0, interval=5):
    base = 25000.0
    closes = [base + direction * step * i for i in range(count)]
    # spread the series over several sessions, newest session ending just before 10:30 on the 21st
    per_day = 75 if interval == 5 else 25
    days = [14, 15, 16, 17, 18, 19, 21]
    out = []
    remaining = count
    for day in reversed(days):
        take = min(per_day, remaining) if day != 21 else min(15 if interval == 5 else 4, remaining)
        if take <= 0:
            continue
        chunk = closes[remaining - take: remaining]
        out = session(day, chunk, minutes=interval) + out
        remaining -= take
    return out


def test_timeframe_not_ready_with_too_few_or_stale_candles():
    few = mtf.evaluate_timeframe("15m", trending(1, 20, interval=15), 15, at(21, 10, 30), S)
    assert not few.ready and few.trend == mtf.TREND_INSUFFICIENT
    stale = trending(1, 70)
    result = mtf.evaluate_timeframe("5m", stale, 5, at(21, 14, 0), S)
    assert not result.ready and "old" in result.reason


def test_timeframe_trend_is_bullish_in_an_uptrend_and_bearish_in_a_downtrend():
    up = mtf.evaluate_timeframe("5m", trending(1), 5, at(21, 10, 30), S)
    down = mtf.evaluate_timeframe("5m", trending(-1), 5, at(21, 10, 30), S)
    assert up.ready and up.trend == mtf.TREND_BULLISH
    assert down.ready and down.trend == mtf.TREND_BEARISH


def tf(trend, ready=True):
    return mtf.TimeframeContext("x", ready, trend if ready else mtf.TREND_INSUFFICIENT, "t")


@pytest.mark.parametrize(
    "t5, t15, expected",
    [
        ("BULLISH", "BULLISH", mtf.ALIGN_STRONG),
        ("BULLISH", "NEUTRAL", mtf.ALIGN_PARTIAL),
        ("NEUTRAL", "BULLISH", mtf.ALIGN_PARTIAL),
        ("BEARISH", "BULLISH", mtf.ALIGN_PARTIAL),   # pullback inside the larger trend
        ("NEUTRAL", "NEUTRAL", mtf.ALIGN_NEUTRAL),
        ("BULLISH", "BEARISH", mtf.ALIGN_COUNTER),
        ("BEARISH", "NEUTRAL", mtf.ALIGN_COUNTER),
        ("BEARISH", "BEARISH", mtf.ALIGN_COUNTER),
    ],
)
def test_ce_alignment_policy(t5, t15, expected):
    result = mtf.assess_alignment("CE", tf(t5), tf(t15), "BREAKOUT_RETEST", S)
    assert result.alignment == expected


def test_pe_alignment_mirrors_ce():
    assert mtf.assess_alignment("PE", tf("BEARISH"), tf("BEARISH"), "BREAKOUT_RETEST", S).alignment == mtf.ALIGN_STRONG


def test_counter_regime_is_a_reversal_allowed_only_for_failed_breakout_setups():
    breakout = mtf.assess_alignment("CE", tf("BEARISH"), tf("BEARISH"), "BREAKOUT_RETEST", S)
    assert breakout.setup_class == mtf.CLASS_REVERSAL and not breakout.permitted
    rejection = mtf.assess_alignment("CE", tf("BEARISH"), tf("BEARISH"), "FAILED_BREAKOUT_REJECTION", S)
    assert rejection.setup_class == mtf.CLASS_REVERSAL and rejection.permitted
    relaxed = StrategySettings(mtf_allow_counter_continuation=True)
    assert mtf.assess_alignment("CE", tf("BEARISH"), tf("BEARISH"), "BREAKOUT_RETEST", relaxed).permitted


def test_unready_timeframe_gives_insufficient_data_not_neutral():
    result = mtf.assess_alignment("CE", tf("BULLISH"), tf("BULLISH", ready=False), "BREAKOUT_RETEST", S)
    assert result.alignment == mtf.ALIGN_INSUFFICIENT and not result.permitted


def test_seeded_candles_merge_with_live_and_live_wins():
    seed = session(18, [100, 101, 102])
    live = [candle(seed[1].start, 1, 2, 0.5, 9, 5)]
    merged = mtf.merge_series(seed, live)
    assert len(merged) == 3 and merged[1].close == 9
    seeds = mtf.HigherTimeframeSeeds()
    seeds.seed("5m", seed, "ok")
    assert len(seeds.merged("5m", [])) == 3 and seeds.merged("15m", []) == []


def test_seeded_history_makes_higher_timeframes_ready_at_the_open():
    seeds = mtf.HigherTimeframeSeeds()
    seeds.seed("5m", trending(1, 70), "ok")
    seeds.seed("15m", trending(1, 70, interval=15), "ok")
    ctx = build_market_context(seeds, [], [], [], 12.0, at(21, 9, 20), S)
    assert ctx.tf5.ready and ctx.tf15.ready
    empty = build_market_context(mtf.HigherTimeframeSeeds(), [], [], [], 12.0, at(21, 9, 20), S)
    assert not empty.tf5.ready and not empty.tf15.ready and not empty.structure.ready


# ---------------------------------------------------------------- leg maturity
def leg_candles(start_price, closes, day=21, start=(10, 0)):
    return session(day, closes, minutes=1, start=start, spread=1.0)


def bullish_leg(total_move, count=30, wobble=0.0):
    base = 25500.0
    return leg_candles(base, [base + total_move * (i + 1) / count for i in range(count)], start=(10, 0))


ATR = 10.0
NOW = at(21, 10, 31)


def assess(candles, spot, **kw):
    kw.setdefault("room", None)
    return lm.assess_leg(
        "BULLISH", candles, [], spot, ATR, kw.pop("ema20", spot - 5.0), NOW,
        dt.time(9, 15), S, **kw,
    )


def reversal_head():
    """Opening dip then a rally so find_leg_start locates the turn."""
    dip = leg_candles(0, [25520 - i for i in range(10)], start=(9, 50))
    return dip


def leg_with(total_move):
    dip = leg_candles(0, [25520 - i * 2 for i in range(10)], start=(9, 50))   # ends 25502
    rally = leg_candles(0, [25502 + total_move * (i + 1) / 30 for i in range(30)], start=(10, 0))
    return dip + rally, 25502.0 + total_move


def test_small_leg_is_fresh():
    candles, spot = leg_with(15.0)
    result = assess(candles, spot)
    assert result.available and result.maturity == lm.FRESH and not result.reject
    assert result.leg_move_atr == pytest.approx(1.5, abs=0.2)


def test_leg_size_alone_never_rejects_a_continuation():
    candles, spot = leg_with(70.0)   # 7 ATR
    room = ms.RoomAssessment(True, "x", room_ratio=4.0, room_points=40.0)
    result = assess(candles, spot, room=room)
    assert result.available and result.leg_move_atr >= 6.0
    assert result.maturity == lm.MATURE and not result.reject


def test_exhausted_requires_evidence_and_then_rejects():
    candles, spot = leg_with(70.0)
    short = ms.RoomAssessment(True, "x", room_ratio=0.4, room_points=4.0)
    result = assess(candles, spot, room=short)
    assert result.maturity == lm.EXHAUSTED and result.reject
    assert "room ratio" in result.reject_reason
    broken = assess(candles, spot, structure_invalid=True)
    assert broken.maturity == lm.EXHAUSTED and broken.reject


def test_ample_room_and_strong_alignment_step_maturity_down():
    candles, spot = leg_with(50.0)   # 5 ATR -> MATURE base (2), stretch from ema20 adds
    strong = SimpleNamespace(alignment="STRONG")
    ample = ms.RoomAssessment(True, "x", room_ratio=5.0, room_points=50.0)
    plain = assess(candles, spot, room=ample, ema20=spot - 30.0)
    helped = assess(candles, spot, room=ample, ema20=spot - 30.0, mtf=strong)
    assert helped.points == plain.points - 1


def test_exhaustion_signs_detect_wick_and_reversal():
    candles, spot = leg_with(40.0)
    last = candles[-1]
    wicked = candles[:-1] + [candle(last.start, last.open, last.close + 12.0, last.open - 0.5, last.close - 0.5)]
    signs, flag = lm.exhaustion_signs(wicked, "BULLISH", ATR)
    assert any("rejection wick" in s for s in signs)
    falling = candles[:-3] + session(21, [spot - 4, spot - 9, spot - 14], minutes=1, start=(10, 28))
    signs, flag = lm.exhaustion_signs(falling, "BULLISH", ATR)
    assert flag and any("reversal" in s for s in signs)


def test_leg_unavailable_without_atr_or_leg_start():
    assert not lm.assess_leg("BULLISH", [], [], 25500.0, None, None, NOW, dt.time(9, 15), S).available
    result = lm.assess_leg("BULLISH", [], [], 25500.0, ATR, None, NOW, dt.time(9, 15), S)
    assert not result.available and "leg start" in result.reason


# ------------------------------------------------------------ breakout quality
def candidate(direction="BULLISH", setup="BREAKOUT_RETEST", reference=25600.0, breakout_at=None, retest=25599.0):
    return SimpleNamespace(
        candidate_id="c1", direction=direction, setup_type=setup,
        reference_level=reference, entry_trigger=reference + 2, invalidation_level=reference - 8,
        breakout_at=breakout_at or at(21, 10, 20), retest_price=retest,
        exit_logic="exit",
    )


def closes_after(breakout_at, closes, body=8.0):
    out = [candle(breakout_at, 25601.0 - body, 25610.0, 25588.0, 25601.0)]
    for i, close in enumerate(closes, start=1):
        out.append(candle(breakout_at + dt.timedelta(minutes=i), close, close + 1, close - 1, close))
    return out


def test_clean_breakout_is_scored_high():
    cand = candidate()
    candles = closes_after(cand.breakout_at, [25606.0, 25603.0, 25608.0])
    result = bq.assess_breakout(cand, candles, 25608.0, ATR, at(21, 10, 25), S)
    assert result.classification == bq.CLEAN and result.quality > 0.7 and not result.reject


def test_weak_breakout_candle_is_penalised_not_rejected():
    cand = candidate()
    candles = closes_after(cand.breakout_at, [25606.0], body=1.0)
    result = bq.assess_breakout(cand, candles, 25606.0, ATR, at(21, 10, 23), S)
    assert result.classification == bq.WEAK and result.quality == pytest.approx(0.4) and not result.reject


def test_reclaimed_level_is_rejected_and_immediate_when_within_three_candles():
    cand = candidate()
    candles = closes_after(cand.breakout_at, [25603.0, 25596.0])
    result = bq.assess_breakout(cand, candles, 25597.0, ATR, at(21, 10, 23), S)
    assert result.reclaimed and result.reject and result.classification == bq.IMMEDIATE
    late = closes_after(cand.breakout_at, [25606.0] * 4 + [25595.0])
    assert bq.assess_breakout(cand, late, 25596.0, ATR, at(21, 10, 26), S).classification == bq.FAILED


def test_spot_back_through_the_level_also_rejects():
    cand = candidate()
    candles = closes_after(cand.breakout_at, [25606.0])
    assert bq.assess_breakout(cand, candles, 25597.0, ATR, at(21, 10, 22), S).reject


def test_late_continuation_by_time_or_extension():
    cand = candidate()
    candles = closes_after(cand.breakout_at, [25606.0] * 3)
    by_time = bq.assess_breakout(cand, candles, 25608.0, ATR, at(21, 10, 50), S)
    assert by_time.classification == bq.LATE and not by_time.reject
    by_extension = bq.assess_breakout(cand, candles, 25625.0, ATR, at(21, 10, 24), S)
    assert by_extension.classification == bq.LATE


def test_failed_breakout_rejection_is_classified_as_a_reversal():
    cand = candidate("BULLISH", "FAILED_BREAKOUT_REJECTION", retest=25590.0)
    candles = closes_after(cand.breakout_at, [25606.0])
    result = bq.assess_breakout(cand, candles, 25606.0, ATR, at(21, 10, 23), S)
    assert result.classification == bq.REVERSAL and result.quality > 0.5


def test_bearish_logic_mirrors_bullish():
    cand = candidate("BEARISH", reference=25600.0, retest=25601.0)
    candles = [candle(cand.breakout_at, 25610.0, 25612.0, 25590.0, 25592.0),
               candle(cand.breakout_at + dt.timedelta(minutes=1), 25592.0, 25606.0, 25591.0, 25604.0)]
    assert bq.assess_breakout(cand, candles, 25604.0, ATR, at(21, 10, 23), S).reclaimed


# ------------------------------------------------------------------- assembly
def full_setup():
    seeds = mtf.HigherTimeframeSeeds()
    seeds.seed("5m", trending(1, 70), "ok")
    seeds.seed("15m", trending(1, 70, interval=15), "ok")
    return seeds


def test_assessment_marks_missing_critical_inputs_instead_of_assuming_neutral():
    ctx = build_market_context(mtf.HigherTimeframeSeeds(), [], [], [], 12.0, NOW, S)
    cand = candidate()
    result = assess_candidate(
        "CE", cand, ctx, 25608.0, 12.0, 25600.0,
        closes_after(cand.breakout_at, [25606.0]), [], NOW, dt.time(9, 15), S,
    )
    assert set(result.critical_missing) >= {"market_structure", "higher_timeframes", "leg"}
    assert not result.eligible_inputs


def test_assessment_collects_hard_rejects_and_flat_persistence_fields():
    seeds = full_setup()
    ctx = build_market_context(seeds, [], [], [], 12.0, NOW, S)
    cand = candidate(reference=25600.0)
    candles = closes_after(cand.breakout_at, [25603.0, 25596.0])
    result = assess_candidate(
        "CE", cand, ctx, 25597.0, 12.0, 25590.0, candles, [], NOW, dt.time(9, 15), S
    )
    assert any("reclaimed" in r for r in result.hard_rejects)
    fields = result.persistence_fields()
    assert fields["mtf_alignment"] in {"STRONG", "PARTIAL", "NEUTRAL", "COUNTER_REGIME", "INSUFFICIENT_DATA"}
    assert "room_ratio" in fields and "leg_maturity" in fields
    assert "breakout_class" in result.log_line() or "breakout=" in result.log_line()


# ------------------------------------------------------ official session close
POST_CLOSE_ROWS = [
    row("2026-12-18T15:25:00+05:30", 25800.0, 25812.0, 25790.0, 25808.1),
    row("2026-12-18T15:30:00+05:30", 25808.05, 25808.05, 25808.05, 25808.05),
    row("2026-12-18T15:35:00+05:30", 25808.05, 25808.05, 25728.55, 25728.55),
]


def test_post_close_prints_are_not_candles_and_are_not_counted_as_malformed():
    candles, skipped = parse(POST_CLOSE_ROWS)
    assert [c.start.strftime("%H:%M") for c in candles] == ["15:25"] and skipped == 0


def test_official_close_comes_from_the_latest_post_close_print():
    closes = history.extract_session_closes(POST_CLOSE_ROWS, "Asia/Kolkata", "15:30")
    assert closes == {dt.date(2026, 12, 18): 25728.55}
    assert history.extract_session_closes([row("2026-12-18T15:25:00+05:30", 1, 2, 1, 2)],
                                          "Asia/Kolkata", "15:30") == {}


def test_fetch_seed_returns_session_closes():
    client = SeedClient(hist=POST_CLOSE_ROWS)
    result = history.fetch_seed_candles(client, KEY, 5, at(21, 9, 0), "Asia/Kolkata", "09:15", "15:30")
    assert result.ok and result.session_closes == {dt.date(2026, 12, 18): 25728.55}


def test_previous_close_and_gap_use_the_official_close_when_known():
    prev = session(18, [25800 + (i % 6) for i in range(75)])
    today = session(21, [25700 + i for i in range(6)])
    candles = prev + today
    last_candle_close = prev[-1].close
    plain = ms.build_structure_snapshot(candles, [], [], at(21, 9, 50), 12.0, S)
    assert plain.previous_close == last_candle_close
    official = ms.build_structure_snapshot(
        candles, [], [], at(21, 9, 50), 12.0, S, session_closes={dt.date(2026, 12, 18): 25728.55})
    assert official.previous_close == 25728.55
    assert official.gap_points == pytest.approx(today[0].open - 25728.55, abs=0.01)


def test_seeds_carry_official_closes_into_the_market_context():
    seeds = mtf.HigherTimeframeSeeds()
    prev = session(18, [25800 + (i % 6) for i in range(75)])
    seeds.seed("5m", prev, "ok", {dt.date(2026, 12, 18): 25728.55})
    ctx = build_market_context(seeds, [], [], [], 12.0, at(21, 9, 20), S)
    assert ctx.structure.previous_close == 25728.55
