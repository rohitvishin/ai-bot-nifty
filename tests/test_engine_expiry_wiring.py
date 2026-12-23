"""The real run() loop keeps the option universe on a tradable expiry (offline)."""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

import main as app_main
from broker.instruments import IndexInstrument, InstrumentDataError, build_option_universe
from intelligence.setup_schema import SetupCandidate
from test_instruments import FakeApi
from test_lifecycle import engine, run_until_sigterm  # noqa: F401  (fixtures)
from test_expiry_rollover import rows_for

ZONE = ZoneInfo("Asia/Kolkata")
INDEX = IndexInstrument("NSE_INDEX|Nifty 50", "NIFTY 50", "Nifty 50", "NSE_INDEX")


def universe_with(expiry: dt.date, known=None, now=None):
    """A real OptionUniverse whose expiry (and known expiries) we control."""
    expiries = known or [expiry]
    api = FakeApi(contract_rows=rows_for(expiries))
    now = now or dt.datetime.combine(expiry - dt.timedelta(days=1), dt.time(10, 0), tzinfo=ZONE)
    return build_option_universe(api, INDEX, 25450.0, now.date(), 4, expiry=expiry, now=now)


def stale_and_fresh():
    today = dt.datetime.now(ZONE).date()
    stale = universe_with(today - dt.timedelta(days=1), now=dt.datetime.now(ZONE) - dt.timedelta(days=2))
    fresh = universe_with(today + dt.timedelta(days=6), now=dt.datetime.now(ZONE))
    return stale, fresh


def candidate():
    now = dt.datetime.now(ZONE)
    return SetupCandidate(
        candidate_id="exp-1", direction="BEARISH", setup_type="BREAKOUT_RETEST", detected_at=now,
        reference_level=25450.0, entry_trigger=25440.0, invalidation_level=25460.0,
        exit_logic="Exit if a completed 1m candle closes above 25450.", evidence=("breakdown",),
        expiry=now + dt.timedelta(minutes=30), breakout_at=now - dt.timedelta(minutes=6),
        retest_price=25451.0,
    )


def patch_engine(monkeypatch, engine, discoveries, with_candidate=False):
    calls = []

    def discover(**kw):
        calls.append(kw)
        result = discoveries[min(len(calls) - 1, len(discoveries) - 1)]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(app_main.instruments, "discover_universe", discover)
    monkeypatch.setattr(app_main, "fetch_seed_candles", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no seeds")))
    if with_candidate:
        monkeypatch.setattr(app_main.DirectionalSetupEngine, "evaluate", lambda self, *a, **k: [candidate()])
    return calls


def test_a_stale_universe_is_rebuilt_in_the_live_loop_and_subscriptions_follow(
    engine, telegram_outbox, monkeypatch, caplog
):
    stale, fresh = stale_and_fresh()
    calls = patch_engine(monkeypatch, engine, [stale, fresh])
    with caplog.at_level(logging.INFO):
        run_until_sigterm(engine.make_config(), after_seconds=0.8)
    assert len(calls) == 2                                            # startup + one rebuild only
    assert all(kw["now"] is not None and kw["session_close"] == dt.time(15, 30) for kw in calls)
    assert engine.feed.updates, "subscriptions must be updated after the rebuild"
    keys = engine.feed.updates[-1]
    assert keys[0] == "NSE_INDEX|Nifty 50"
    assert set(keys[1:]) == set(fresh.monitoring_instrument_keys)
    assert not set(keys) & set(stale.monitoring_instrument_keys)      # no expired contract stays subscribed
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Option universe rebuilt" in text and "no longer tradable" in text
    assert f"expiry {stale.expiry.isoformat()} -> {fresh.expiry.isoformat()}" in text
    assert "Subscriptions updated after universe rebuild" in text
    assert "Expiry selection at startup:" in text and "available_expiries=" in text
    assert "Expiry status:" in text and f"universe_expiry={fresh.expiry.isoformat()}" in text


def test_selection_stays_suspended_while_the_rebuild_keeps_failing(
    engine, telegram_outbox, monkeypatch, caplog
):
    stale, _ = stale_and_fresh()
    calls = patch_engine(
        monkeypatch, engine, [stale, InstrumentDataError("master unavailable")], with_candidate=True)
    with caplog.at_level(logging.INFO):
        run_until_sigterm(engine.make_config(), after_seconds=1.0)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert len(calls) == 2                                            # no hammering: back-off applies
    assert "Universe rebuild FAILED" in text and "master unavailable" in text
    assert "Option selection SUSPENDED" in text
    assert engine.feed.updates == []                                   # nothing resubscribed
    reviews = [r.getMessage() for r in caplog.records if "Candidate review" in r.getMessage()]
    assert reviews and all("contract=NONE" in line for line in reviews)
    assert not any(m.startswith("NIFTY SIGNAL ENGINE\n\nBUY") for m in telegram_outbox)


def test_a_healthy_universe_is_never_rebuilt(engine, telegram_outbox, monkeypatch):
    today = dt.datetime.now(ZONE).date()
    healthy = universe_with(today + dt.timedelta(days=3), now=dt.datetime.now(ZONE))
    calls = patch_engine(monkeypatch, engine, [healthy])
    run_until_sigterm(engine.make_config(), after_seconds=0.6)
    assert len(calls) == 1 and engine.feed.updates == []
