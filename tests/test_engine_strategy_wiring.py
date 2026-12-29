"""The real run() loop wired to M1-CONF (offline). M1-CONF is the only active strategy on
this branch: VX and the breakout/retest, seeding and scoring paths are not in the live loop."""
from __future__ import annotations

import datetime as dt
import logging
import pathlib
import subprocess
import sys
from zoneinfo import ZoneInfo

import main as app_main
from data.operational_store import OperationalStore
from m1_fixtures import events_for, fake_m1_signal, inject
from test_lifecycle import FakeUniverse, engine, run_until_sigterm  # noqa: F401  (fixtures)

ZONE = ZoneInfo("Asia/Kolkata")
ROOT = pathlib.Path(__file__).parent.parent
OLD_STRATEGY_MODULES = (
    "intelligence.directional_engine", "intelligence.opportunity_scoring",
    "intelligence.strategy_assessment", "intelligence.mtf_context",
    "intelligence.leg_maturity", "intelligence.market_structure",
    "intelligence.breakout", "intelligence.failed_breakout",
)
VX_MODULES = ("strategy.vx", "risk.vx_decision", "signals.vx_reporting", "notifications.vx_alert")


def test_live_loop_uses_m1_conf_only():
    source = (ROOT / "main.py").read_text()
    for module in OLD_STRATEGY_MODULES + VX_MODULES:
        assert f"from {module} import" not in source and f"import {module}" not in source, module
    for name in ("DirectionalSetupEngine", "score_opportunity", "assess_candidate",
                 "HigherTimeframeSeeds", "VXEngine", "decide_vx"):
        assert not hasattr(app_main, name), name
    assert "from strategy.m1_conf import" in source and "decide_m1" in source
    assert "M1Runner" in source


def test_importing_the_engine_never_loads_a_vx_module():
    """Transitive check in a clean interpreter: no VX code is even imported."""
    code = ("import sys, main; bad = [m for m in sys.modules if m in %r]; "
            "print(bad); raise SystemExit(1 if bad else 0)" % (VX_MODULES,))
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_no_strategy_switching_exists_anywhere():
    for path in ROOT.rglob("*.py"):
        if ".venv" in path.parts or "tests" in path.parts:  # tests name it only to assert absence
            continue
        text = path.read_text()
        assert "ACTIVE_STRATEGY" not in text, path


def test_confirmed_signal_is_logged_stored_and_never_alerted_without_a_contract(
    engine, telegram_outbox, monkeypatch, caplog
):
    monkeypatch.setattr(FakeUniverse, "expiry", dt.date.today() + dt.timedelta(days=7))
    signal = fake_m1_signal(dt.datetime.now(ZONE) - dt.timedelta(seconds=5))
    inject(monkeypatch, app_main, [signal])
    config = engine.make_config()
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=0.8)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert f"M1_SIGNAL_CONFIRMED {signal.signal_id} BULLISH" in text
    decisions = [r.getMessage() for r in caplog.records if r.getMessage().startswith("M1 decision")]
    assert decisions and "NO_TRADE" in decisions[0]
    assert not any("BUY NIFTY" in m for m in telegram_outbox)
    store = OperationalStore(config.database_path)
    try:
        row = store.get_m1_setup(signal.signal_id)
        assert row["status"] == "ARMED" and row["confirmation_start"] is not None  # awaiting decision
        assert row["stop_level"] == signal.stop_level and row["opportunity_id"] is None
        assert store.active_opportunity_id() is None
        assert store.m1_restart_state()["cooldowns"] == {}
    finally:
        store.close()


def test_signal_whose_validity_ends_is_rejected_and_does_not_consume_the_cooldown(
    engine, telegram_outbox, monkeypatch
):
    monkeypatch.setattr(FakeUniverse, "expiry", dt.date.today() + dt.timedelta(days=7))
    signal = fake_m1_signal(dt.datetime.now(ZONE) - dt.timedelta(seconds=400))  # validity 120s
    inject(monkeypatch, app_main, [signal])
    config = engine.make_config()
    run_until_sigterm(config, after_seconds=0.6)
    store = OperationalStore(config.database_path)
    try:
        row = store.get_m1_setup(signal.signal_id)
        assert row["status"] in {"VALIDATION_REJECTED", "RISK_BLOCKED"} and row["status_reason"]
        funnel = store.m1_funnel()
        assert funnel["confirmed"] == 1 and funnel["alerted"] == 0
        assert store.m1_restart_state()["cooldowns"] == {}       # P3: no alert, no cooldown
    finally:
        store.close()
    assert not any("BUY NIFTY" in m for m in telegram_outbox)


def test_restart_restores_armed_setups_and_resolves_undecided_signals(engine, monkeypatch, caplog):
    config = engine.make_config()
    now = dt.datetime.now(ZONE)
    store = OperationalStore(config.database_path)
    undecided = fake_m1_signal(now - dt.timedelta(minutes=30), signal_id="M1-OLD-UP")
    armed = fake_m1_signal(now - dt.timedelta(minutes=2), direction="BEARISH", signal_id="M1-ARMED-DN")
    store.apply_m1_events(events_for(undecided), undecided.confirmation.start, now)
    store.apply_m1_events(events_for(armed)[:1], armed.setup.candle.start, now)
    store.close()
    inject(monkeypatch, app_main, [])
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=0.5)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "M1 state restored: armed=['BEARISH']" in text and "pending_decisions=1" in text
    store = OperationalStore(config.database_path)
    try:
        old = store.get_m1_setup("M1-OLD-UP")
        assert old["status"] == "VALIDATION_REJECTED"         # restored, then its validity ended
        assert store.get_m1_setup("M1-ARMED-DN")["status"] == "ARMED"   # still armed, not reset
    finally:
        store.close()


def test_poll_is_held_while_a_signal_awaits_its_decision(engine, monkeypatch):
    monkeypatch.setattr(FakeUniverse, "expiry", dt.date.today() + dt.timedelta(days=7))
    signal = fake_m1_signal(dt.datetime.now(ZONE) - dt.timedelta(seconds=5))
    holds = inject(monkeypatch, app_main, [signal])
    run_until_sigterm(engine.make_config(), after_seconds=0.5)
    assert holds[0] is False and len(holds) > 2 and all(holds[1:])   # pending for its validity
