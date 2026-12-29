"""End to end through the REAL run() loop (offline): M1-CONF signal -> contract -> premium plan ->
stored opportunity -> Telegram alert (setup ALERTED + cooldown started in the same transaction) ->
monitoring -> outcome message. Only the network edges are faked, and the confirmed signal is injected
at the M1Runner boundary because the loop's candle builder cannot be fed historical minutes."""
from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import main as app_main
from data.operational_store import OperationalStore
from test_lifecycle import FakeUniverse, engine, run_until_sigterm  # noqa: F401  (fixtures)
from m1_fixtures import fake_m1_signal, inject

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
    inject(monkeypatch, app_main, signals)
    return quotes, observers


def option_tick(observers, ltp, bid):
    ts = int((dt.datetime.now(ZONE) - dt.timedelta(seconds=1)).timestamp() * 1000)
    for callback in observers:
        callback(OPTION, {"ltp": ltp, "bid_price": bid, "exchange_ts_ms": ts})


def test_an_m1_signal_becomes_one_alert_then_the_lock_blocks_the_next_and_a_target_ends_it(
    engine, telegram_outbox, monkeypatch, caplog
):
    now = dt.datetime.now(ZONE)
    first = fake_m1_signal(now - dt.timedelta(seconds=5), direction="BULLISH",
                           stop_level=SPOT - 25.0, close=SPOT, signal_id="M1-E2E-1")
    # a bearish signal arrives a moment later, while the first opportunity is ACTIVE
    second = fake_m1_signal(now - dt.timedelta(seconds=4), direction="BEARISH",
                            stop_level=SPOT + 30.0, close=SPOT, signal_id="M1-E2E-2")
    quotes, observers = wire(engine, monkeypatch, {1: [first], 8: [second]})
    config = engine.make_config(**ALL_DAY)
    script = [(2.5, lambda: option_tick(observers, ltp=135.0, bid=130.0))]
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=5.0, script=script)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "M1_SIGNAL_CONFIRMED M1-E2E-1 BULLISH" in text
    assert "recorded ACTIVE" in text and "manual execution only" in text
    alerts = [m for m in telegram_outbox if m.startswith("NIFTY SIGNAL ENGINE - M1-CONF")]
    assert len(alerts) == 1, "exactly one alert; the second signal was blocked by the one-active-opportunity lock"
    alert = alerts[0]
    for expected in ("BUY NIFTY CE", "M1-CONF stretch reversal", "Signal ID: ", "NIFTY 26000 CE", "Entry premium (ask): 100.50", "Target (premium):",
                     "Stop-Loss (premium):", "Underlying invalidation (NIFTY): 25,975.00", "Alert valid until:", "Manual execution only."):
        assert expected in alert, expected
    store = OperationalStore(config.database_path)
    try:
        rows = store._conn.execute("SELECT opportunity_id, strategy, setup_type, status, exit_reason, observed_premium, "
                                   "entry_reference, target_price, stop_loss_price FROM opportunities").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["strategy"] == "M1-CONF" and row["setup_type"] == "M1_CONF"
        assert row["entry_reference"] == 100.5
        assert row["stop_loss_price"] == 100.5 - 12.5 and row["target_price"] == 100.5 + 25.0     # premium 2R from delta x 25 points
        assert row["status"] == "TARGET_HIT" and row["exit_reason"] == "TARGET_PREMIUM" and row["observed_premium"] == 130.0
        outcome = [m for m in telegram_outbox if m.startswith("NIFTY OPPORTUNITY UPDATE")]
        assert len(outcome) == 1 and "TARGET HIT" in outcome[0] and "Manual execution only" in outcome[0]
        first_row, second_row = store.get_m1_setup("M1-E2E-1"), store.get_m1_setup("M1-E2E-2")
        assert first_row["status"] == "ALERTED" and first_row["opportunity_id"] == row["opportunity_id"]
        assert second_row["status"] == "SKIPPED_ACTIVE" and "ACTIVE" in second_row["status_reason"]
        # P3: only the alerted signal started a cooldown, in its own direction.
        assert store.m1_restart_state()["cooldowns"] == {"BULLISH": first.confirmation.start.isoformat()}
        funnel = store.m1_funnel()
        assert funnel["confirmed"] == 2 and funnel["alerted"] == 1 and funnel["skipped_active"] == 1
        assert funnel["opportunity_outcomes"] == {"TARGET_HIT": 1}
    finally:
        store.close()


def test_no_alert_when_the_premium_plan_cannot_be_built(engine, telegram_outbox, monkeypatch, caplog):
    now = dt.datetime.now(ZONE)
    signal = fake_m1_signal(now - dt.timedelta(seconds=5), stop_level=SPOT - 25.0, close=SPOT, signal_id="M1-NODELTA")
    quotes, observers = wire(engine, monkeypatch, [signal])
    quotes[OPTION].greeks = None                                   # the feed supplies no Greeks at all
    config = engine.make_config(**ALL_DAY)
    with caplog.at_level(logging.INFO, logger="nifty-signal-engine"):
        run_until_sigterm(config, after_seconds=1.5)
    assert not any(m.startswith("NIFTY SIGNAL ENGINE - M1-CONF") for m in telegram_outbox)
    store = OperationalStore(config.database_path)
    try:
        assert store.active_opportunity_id() is None
        row = store.get_m1_setup("M1-NODELTA")
        assert row["status"] == "ARMED" and row["confirmation_start"]   # undecided: still inside its validity
        assert store.m1_funnel()["alerted"] == 0 and store.m1_restart_state()["cooldowns"] == {}
    finally:
        store.close()
    reasons = "\n".join(r.getMessage() for r in caplog.records if r.getMessage().startswith("M1 decision"))
    assert "NO_TRADE" in reasons and ("no reliable delta" in reasons or "no option contract passed evaluation" in reasons)
