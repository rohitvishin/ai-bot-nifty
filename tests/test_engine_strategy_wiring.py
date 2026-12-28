"""The real run() loop wired to VX (offline). Replaces the old strategy-context wiring tests:
the breakout/retest candidate, seeding and scoring paths no longer exist in the live loop."""
from __future__ import annotations
import datetime as dt
import logging
import pathlib
from zoneinfo import ZoneInfo
import main as app_main
from data.operational_store import OperationalStore
from test_lifecycle import FakeUniverse, engine, run_until_sigterm  # noqa: F401  (fixtures)
from vx_fixtures import fake_signal

ZONE = ZoneInfo("Asia/Kolkata")
ROOT = pathlib.Path(__file__).parent.parent
OLD_STRATEGY_MODULES = (
    "intelligence.directional_engine", "intelligence.opportunity_scoring",
    "intelligence.strategy_assessment", "intelligence.mtf_context",
    "intelligence.leg_maturity", "intelligence.market_structure",
    "intelligence.breakout", "intelligence.failed_breakout", "data.history",
)


def inject(monkeypatch, signal):
    monkeypatch.setattr(app_main.VXEngine, "update", lambda self, candles: [signal])


def test_live_loop_no_longer_references_any_old_strategy_module():
    source = (ROOT / "main.py").read_text()
    for module in OLD_STRATEGY_MODULES:
        assert f"from {module} import" not in source and f"import {module}" not in source, module
    for name in ("DirectionalSetupEngine", "score_opportunity", "assess_candidate", "HigherTimeframeSeeds", "fetch_seed_candles"):
        assert not hasattr(app_main, name), name
    assert "from strategy.vx import" in source and "decide_vx" in source


def test_detected_vx_signal_is_logged_stored_and_never_alerted_without_a_contract(
    engine, telegram_outbox, monkeypatch, caplog
):
    monkeypatch.setattr(FakeUniverse, "expiry", dt.date.today() + dt.timedelta(days=7))
    signal = fake_signal(dt.datetime.now(ZONE) - dt.timedelta(seconds=5))
    inject(monkeypatch, signal)
    config = engine.make_config()
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=0.8)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert f"VX_SIGNAL_DETECTED {signal.signal_id} CONTINUE BULLISH" in text
    decisions = [r.getMessage() for r in caplog.records if r.getMessage().startswith("VX decision")]
    assert decisions and "NO_TRADE" in decisions[0]            # no valid contract / gate: no alert
    assert not any(m.startswith("NIFTY SIGNAL ENGINE") and "BUY NIFTY" in m for m in telegram_outbox)
    store = OperationalStore(config.database_path)
    try:
        row = store.get_vx_signal(signal.signal_id)
        assert row is not None and row["module"] == "CONTINUE" and row["direction"] == "BULLISH"
        assert row["expansion_high"] == signal.expansion.high and row["confirmation_close"] == signal.confirmation.close
        assert row["disposition"] == "DETECTED" and row["opportunity_id"] is None   # still inside its validity window
        assert store.active_opportunity_id() is None
    finally:
        store.close()


def test_expired_vx_signal_is_finalised_with_the_reason_it_never_alerted(engine, telegram_outbox, monkeypatch):
    monkeypatch.setattr(FakeUniverse, "expiry", dt.date.today() + dt.timedelta(days=7))
    signal = fake_signal(dt.datetime.now(ZONE) - dt.timedelta(seconds=400))   # validity is 120s
    inject(monkeypatch, signal)
    config = engine.make_config()
    run_until_sigterm(config, after_seconds=0.6)
    store = OperationalStore(config.database_path)
    try:
        row = store.get_vx_signal(signal.signal_id)
        assert row["disposition"] in {"EXPIRED", "VALIDATION_REJECTED", "RISK_BLOCKED"}
        assert row["disposition"] != "DETECTED" and row["disposition_reason"]
        funnel = store.vx_funnel()
        assert funnel["detected"] == 1 and funnel["alerted"] == 0
    finally:
        store.close()
    assert not any("BUY NIFTY" in m for m in telegram_outbox)


def test_setups_left_detected_by_a_crashed_run_are_expired_at_startup(engine, monkeypatch):
    config = engine.make_config()
    store = OperationalStore(config.database_path)
    old = fake_signal(dt.datetime.now(ZONE) - dt.timedelta(minutes=30), signal_id="VX-OLD-1")
    store.record_vx_signal(old, dt.datetime.now(ZONE) - dt.timedelta(minutes=30))
    store.close()
    monkeypatch.setattr(app_main.VXEngine, "update", lambda self, candles: [])
    run_until_sigterm(config, after_seconds=0.4)
    store = OperationalStore(config.database_path)
    try:
        row = store.get_vx_signal("VX-OLD-1")
        assert row["disposition"] == "EXPIRED" and "restarted" in row["disposition_reason"]
    finally:
        store.close()
