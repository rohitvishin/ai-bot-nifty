"""The real run() loop with the strategy-context layer wired in (offline)."""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

import main as app_main
from data.history import SeedResult
from intelligence.setup_schema import SetupCandidate
from test_lifecycle import FakeUniverse, engine, run_until_sigterm  # noqa: F401  (fixtures)


def candidate():
    now = dt.datetime.now(ZoneInfo("Asia/Kolkata"))
    return SetupCandidate(
        candidate_id="wired-1", direction="BULLISH", setup_type="BREAKOUT_RETEST",
        detected_at=now, reference_level=25990.0, entry_trigger=26000.0,
        invalidation_level=25980.0, exit_logic="Exit if a completed 1m candle closes below 25990.",
        evidence=("breakout",), expiry=now + dt.timedelta(minutes=30),
        breakout_at=now - dt.timedelta(minutes=6), retest_price=25989.0,
    )


def test_loop_assesses_candidates_and_never_signals_without_critical_data(
    engine, telegram_outbox, monkeypatch, caplog
):
    calls = []

    def fake_seed(client, key, interval, now, tz, open_, close, lookback):
        calls.append(interval)
        return SeedResult(f"{interval}m", (), 0, 0, False, "no usable candles returned")

    monkeypatch.setattr(app_main, "fetch_seed_candles", fake_seed)
    monkeypatch.setattr(FakeUniverse, "expiry", dt.date.today() + dt.timedelta(days=7))
    monkeypatch.setattr(
        app_main.DirectionalSetupEngine, "evaluate", lambda self, *a, **k: [candidate()]
    )
    config = engine.make_config()
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=0.8)
    assert sorted(set(calls)) == [5, 15]                   # both timeframes are seeded at start
    reviews = [r.getMessage() for r in caplog.records if "Candidate review" in r.getMessage()]
    assert reviews, "the candidate should be reviewed and logged"
    line = reviews[0]
    assert "CE setup=BREAKOUT_RETEST" in line and "mtf=[INSUFFICIENT_DATA" in line
    assert "critical_missing=" in line and "decision=" in line
    # the review says WHY there is no contract instead of just reporting missing data
    assert "contract=NONE" in line and "selection=[" in line
    # No signal and no opportunity: critical inputs are missing.
    assert not any(m.startswith("NIFTY SIGNAL ENGINE\n\nBUY") for m in telegram_outbox)


def test_seeding_can_be_switched_off(engine, monkeypatch):
    monkeypatch.setattr(
        app_main, "fetch_seed_candles",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not seed")),
    )
    config = engine.make_config(HISTORY_SEED_ENABLED="false")
    run_until_sigterm(config, after_seconds=0.4)
