"""End to end through the REAL run() loop (offline): VX signal -> contract -> premium plan -> stored
opportunity -> Telegram alert -> monitoring -> outcome message. Only the network edges are faked, and the
VX signal itself is injected because the loop's candle builder cannot be fed historical minutes."""
from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import main as app_main
from data.operational_store import OperationalStore
from test_lifecycle import FakeUniverse, engine, run_until_sigterm  # noqa: F401  (fixtures)
from vx_fixtures import fake_signal

ZONE = ZoneInfo("Asia/Kolkata")
INDEX = "NSE_INDEX|Nifty 50"
OPTION = "NSE_FO|52814"
SPOT = 26000.0
ALL_DAY = dict(MARKET_OPEN="00:01", MARKET_CLOSE="23:59", RISK_LAST_ENTRY_TIME="23:58",
               OPPORTUNITY_CLOSE_TIME="23:58", OPTION_MIN_MINUTES_TO_CLOSE="0", MAX_DAILY_TRADES="5")


class Universe(FakeUniverse):
    expiry = dt.date.today() + dt.timedelta(days=7)
    monitoring_instrument_keys = [OPTION]
    monitored_contracts = (SimpleNamespace(
        instrument_key=OPTION, trading_symbol="NIFTY 26000 CE", option_type="CE", strike=26000.0,
        expiry=expiry, lot_size=65, name="NIFTY"),)


def wire(engine, monkeypatch, signals):
    """Fresh quotes for the index and the contract; the market open; the data gate satisfied."""
    option = SimpleNamespace(
        instrument_key=OPTION, ltp=100.0, bid_price=99.5, ask_price=100.5, bid_qty=500, ask_qty=500,
        volume_today=60000, oi=120000.0, greeks={"delta": 0.5, "gamma": 0.001, "theta": -8.0, "vega": 4.0},
        iv=0.14, exchange_ts_ms=None)
    quotes = {INDEX: SimpleNamespace(instrument_key=INDEX, ltp=SPOT), OPTION: option}
    observers = []
    engine.feed.quote = lambda key: quotes.get(key)
    engine.feed.quote_age_seconds = lambda key: 1.0 if key in quotes else None
    engine.feed.attach_observer = lambda callback: observers.append(callback)
    engine.market["status"] = "NORMAL_OPEN"
    monkeypatch.setattr(app_main.instruments, "discover_universe", lambda **kw: Universe())
    monkeypatch.setattr(app_main, "data_gate", lambda results: (True, {}))
    queue = list(signals)
    monkeypatch.setattr(app_main.VXEngine, "update", lambda self, candles: [queue.pop(0)] if queue else [])
    return quotes, observers


def option_tick(observers, ltp, bid):
    ts = int((dt.datetime.now(ZONE) - dt.timedelta(seconds=1)).timestamp() * 1000)
    for callback in observers:
        callback(OPTION, {"ltp": ltp, "bid_price": bid, "exchange_ts_ms": ts})


def test_a_vx_signal_becomes_one_alert_then_the_lock_blocks_the_next_and_a_target_ends_it(
    engine, telegram_outbox, monkeypatch, caplog
):
    now = dt.datetime.now(ZONE)
    first = fake_signal(now - dt.timedelta(seconds=5), module="REJECT", direction="BULLISH",
                        stop_level=SPOT - 25.0, close=SPOT, signal_id="VX-E2E-1")
    second = fake_signal(now - dt.timedelta(seconds=4), module="CONTINUE", direction="BULLISH",
                         stop_level=SPOT - 30.0, close=SPOT, signal_id="VX-E2E-2")
    quotes, observers = wire(engine, monkeypatch, [first, second])
    # the second signal arrives a moment after the first, while the first opportunity is ACTIVE
    delayed = {"n": 0}
    def update(self, candles):
        delayed["n"] += 1
        if delayed["n"] == 1:
            return [first]
        if delayed["n"] == 8:
            return [second]
        return []
    monkeypatch.setattr(app_main.VXEngine, "update", update)
    config = engine.make_config(**ALL_DAY)
    script = [(2.5, lambda: option_tick(observers, ltp=135.0, bid=130.0))]
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=5.0, script=script)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "VX_SIGNAL_DETECTED VX-E2E-1 REJECT BULLISH" in text
    assert "recorded ACTIVE" in text and "manual execution only" in text
    alerts = [m for m in telegram_outbox if m.startswith("NIFTY SIGNAL ENGINE - VX")]
    assert len(alerts) == 1, "exactly one alert; the second signal was blocked by the one-active-opportunity lock"
    alert = alerts[0]
    for expected in ("BUY NIFTY CE", "REJECT", "NIFTY 26000 CE", "Entry premium (ask): 100.50", "Target (premium):",
                     "Stop-Loss (premium):", "Underlying invalidation (NIFTY): 25,975.00", "Alert valid until:", "Manual execution only."):
        assert expected in alert, expected
    store = OperationalStore(config.database_path)
    try:
        rows = store._conn.execute("SELECT opportunity_id, strategy, setup_type, status, exit_reason, observed_premium, "
                                   "entry_reference, target_price, stop_loss_price FROM opportunities").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["strategy"] == "VX" and row["setup_type"] == "VX_REJECT"
        assert row["entry_reference"] == 100.5
        assert row["stop_loss_price"] == 100.5 - 12.5 and row["target_price"] == 100.5 + 25.0     # premium 2R from delta x 25 points
        assert row["status"] == "TARGET_HIT" and row["exit_reason"] == "TARGET_PREMIUM" and row["observed_premium"] == 130.0
        outcome = [m for m in telegram_outbox if m.startswith("NIFTY OPPORTUNITY UPDATE")]
        assert len(outcome) == 1 and "TARGET HIT" in outcome[0] and "Manual execution only" in outcome[0]
        first_row, second_row = store.get_vx_signal("VX-E2E-1"), store.get_vx_signal("VX-E2E-2")
        assert first_row["disposition"] == "ALERTED" and first_row["opportunity_id"] == row["opportunity_id"]
        assert second_row["disposition"] == "SKIPPED_ACTIVE" and "ACTIVE" in second_row["disposition_reason"]
        funnel = store.vx_funnel()
        assert funnel["detected"] == 2 and funnel["alerted"] == 1 and funnel["skipped_active"] == 1
        assert funnel["opportunity_outcomes"] == {"TARGET_HIT": 1} and funnel["alerts_sent"] == 1
    finally:
        store.close()


def test_no_alert_when_the_premium_plan_cannot_be_built(engine, telegram_outbox, monkeypatch, caplog):
    now = dt.datetime.now(ZONE)
    signal = fake_signal(now - dt.timedelta(seconds=5), stop_level=SPOT - 25.0, close=SPOT, signal_id="VX-NODELTA")
    quotes, observers = wire(engine, monkeypatch, [signal])
    quotes[OPTION].greeks = None                                   # the feed supplies no Greeks at all
    config = engine.make_config(**ALL_DAY)
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=1.5)
    assert not any(m.startswith("NIFTY SIGNAL ENGINE - VX") for m in telegram_outbox)
    store = OperationalStore(config.database_path)
    try:
        assert store.active_opportunity_id() is None
        assert store.get_vx_signal("VX-NODELTA")["disposition"] == "DETECTED"      # still inside its validity window
        assert store.vx_funnel()["alerted"] == 0
    finally:
        store.close()
    reasons = "\n".join(r.getMessage() for r in caplog.records if r.getMessage().startswith("VX decision"))
    assert "NO_TRADE" in reasons and ("no reliable delta" in reasons or "no option contract passed evaluation" in reasons)
def _normalise(text):
    """Strip clock times, dates and ids so two runs of the same scenario can be compared."""
    import re
    text = re.sub(r"\d{4}-\d{2}-\d{2}", "<date>", text)
    text = re.sub(r"\d{1,2}:\d{2}(:\d{2})?( ?[AP]M)?", "<time>", text)
    return re.sub(r"SIG-[0-9A-F]+", "SIG-<id>", text)
def _run_continue_scenario(engine, monkeypatch, telegram_outbox, caplog, shadow_mode):
    """One CONTINUE signal through the real run() loop to a premium target. Returns the observable state."""
    import pathlib
    shadow_patch = monkeypatch.context()
    patcher = shadow_patch.__enter__()
    if shadow_mode == "compute_raises":
        def boom(*args, **kwargs):
            raise RuntimeError("shadow compute exploded")
        patcher.setattr(app_main.vx_shadow, "compute_shadow_labels", boom)
    elif shadow_mode == "record_raises":
        def boom(self, labels, computed_at):
            from data.operational_store import StoreError
            raise StoreError("shadow write exploded")
        patcher.setattr(OperationalStore, "record_vx_shadow_labels", boom)
    now = dt.datetime.now(ZONE)
    signal = fake_signal(now - dt.timedelta(seconds=5), module="CONTINUE", direction="BULLISH",
                         stop_level=SPOT - 30.0, close=SPOT, signal_id="VX-ISO-1")
    quotes, observers = wire(engine, monkeypatch, [signal])
    delivered = {"n": 0}
    def update(self, candles):
        delivered["n"] += 1
        return [signal] if delivered["n"] == 1 else []
    monkeypatch.setattr(app_main.VXEngine, "update", update)
    config = engine.make_config(**ALL_DAY)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        try:
            run_until_sigterm(config, after_seconds=5.0,
                              script=[(2.5, lambda: option_tick(observers, ltp=142.0, bid=140.0))])
        finally:
            shadow_patch.__exit__(None, None, None)
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    store = OperationalStore(config.database_path)
    try:
        opp = dict(store._conn.execute(
            "SELECT strategy, setup_type, direction, status, exit_reason, observed_premium, entry_reference, "
            "target_price, stop_loss_price, trading_symbol, strike FROM opportunities").fetchone())
        vx = store.get_vx_signal("VX-ISO-1")
        state = {
            "opportunity": opp,
            "disposition": vx["disposition"],
            "disposition_reason": vx["disposition_reason"],
            "has_opportunity_link": vx["opportunity_id"] is not None,
            "funnel": store.vx_funnel(),
            "notifications": [tuple(r) for r in store._conn.execute(
                "SELECT channel, status FROM notification_events ORDER BY id").fetchall()],
            "alerts": [_normalise(m) for m in telegram_outbox if m.startswith("NIFTY SIGNAL ENGINE - VX")],
            "outcome_msgs": [_normalise(m) for m in telegram_outbox if m.startswith("NIFTY OPPORTUNITY UPDATE")],
            "shadow_rows": store._conn.execute("SELECT COUNT(*) FROM vx_shadow_labels").fetchone()[0],
            "log": log_text,
        }
    finally:
        store.close()
    # leave the database files behind for the next run of this test
    for path in pathlib.Path(engine.db_path).parent.glob("ops.sqlite3*"):
        path.rename(path.with_name(f"{shadow_mode}-{path.name}"))
    telegram_outbox.clear()
    return state
def test_shadow_label_failures_cannot_change_recording_disposition_opportunity_or_alert(
    engine, telegram_outbox, monkeypatch, caplog
):
    baseline = _run_continue_scenario(engine, monkeypatch, telegram_outbox, caplog, "normal")
    assert baseline["shadow_rows"] == 1 and "VX_SHADOW VX-ISO-1" in baseline["log"]
    assert baseline["disposition"] == "ALERTED" and len(baseline["alerts"]) == 1
    assert baseline["opportunity"]["status"] == "TARGET_HIT"
    compared = ("opportunity", "disposition", "disposition_reason", "has_opportunity_link",
                "funnel", "notifications", "alerts", "outcome_msgs")
    for mode, expected_warning in (("compute_raises", "shadow compute exploded"),
                                   ("record_raises", "shadow write exploded")):
        failed = _run_continue_scenario(engine, monkeypatch, telegram_outbox, caplog, mode)
        assert failed["shadow_rows"] == 0, mode
        assert f"VX_SHADOW failed for VX-ISO-1" in failed["log"] and expected_warning in failed["log"], mode
        for key in compared:
            assert failed[key] == baseline[key], (mode, key)
