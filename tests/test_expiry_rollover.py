"""Regression: the engine kept an expired option expiry (23 Dec 2026 incident).

The engine was (re)started at 22:10 on 22 Dec, after that day's 15:30 expiry.
Discovery compared dates only, so it kept the 22 Dec expiry, never rebuilt the
universe, and on 23 Dec every contract it considered was rejected as expired.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import pathlib
import threading
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from broker import instruments
from broker.instruments import (
    IndexInstrument,
    InstrumentDataError,
    build_option_universe,
    resolve_active_expiry,
    tradable_expiries,
)
from broker.universe_manager import UniverseManager
from broker.websocket_client import build_unsubscription_message
from config import load_config
from data.collector import MarketDataCollector
from options.contract_selector import select_contract
from options.expiry import expiry_is_tradable, parse_clock
from options.option_evaluator import (
    ContractQuoteView,
    OptionSettings,
    evaluate_contract,
    option_settings_from_config,
)
from risk.risk_manager import RiskInputs, decide
from signals.signal_manager import InMemorySignalState
from test_instruments import FakeApi, contract_row
from test_risk import Candidate, Score, assessment, selection, settings as risk_settings

ZONE = ZoneInfo("Asia/Kolkata")
CLOSE = dt.time(15, 30)
INDEX = IndexInstrument("NSE_INDEX|Nifty 50", "NIFTY 50", "Nifty 50", "NSE_INDEX")
D = dt.date


def at(day: dt.date, hh: int = 10, mm: int = 0, ss: int = 0) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=ZONE)


def rows_for(expiries, strikes=range(25200, 25750, 50), sides=("CE", "PE"), lot=65):
    out = []
    for expiry in expiries:
        for strike in strikes:
            for side in sides:
                out.append(contract_row(
                    float(strike), side, expiry=expiry.isoformat(), lot=lot,
                    key=f"NSE_FO|{expiry.isoformat()}-{strike}-{side}"))
    return out


def build(expiries, now, ltp=25450.0, sides=("CE", "PE"), **kw):
    api = FakeApi(contract_rows=rows_for(expiries, sides=sides))
    return build_option_universe(api, INDEX, ltp, now.date(), 10, now=now, session_close=CLOSE, **kw)


# ----------------------------------------------------------- tradability rule
def test_an_expiry_is_tradable_until_the_session_close_on_its_date():
    expiry = D(2026, 12, 22)
    assert expiry_is_tradable(expiry, at(D(2026, 12, 21), 23, 0), CLOSE)
    assert expiry_is_tradable(expiry, at(expiry, 9, 15), CLOSE)
    assert expiry_is_tradable(expiry, at(expiry, 15, 29, 59), CLOSE)
    assert not expiry_is_tradable(expiry, at(expiry, 15, 30), CLOSE)
    assert not expiry_is_tradable(expiry, at(expiry, 22, 10), CLOSE)       # the incident
    assert not expiry_is_tradable(expiry, at(D(2026, 12, 23), 9, 15), CLOSE)
    assert not expiry_is_tradable(None, at(expiry), CLOSE)                  # missing is never tradable


def test_the_session_close_is_configurable():
    expiry = D(2026, 12, 22)
    assert not expiry_is_tradable(expiry, at(expiry, 15, 10), parse_clock("15:00"))
    assert expiry_is_tradable(expiry, at(expiry, 15, 10), parse_clock("15:30"))
    assert parse_clock(dt.time(9, 15)) == dt.time(9, 15)


# ------------------------------------------------------ the production incident
def test_discovery_after_the_expiry_close_picks_the_next_expiry_not_the_expired_one():
    expiries = [D(2026, 12, 22), D(2026, 12, 29)]
    stale_style = resolve_active_expiry(expiries, D(2026, 12, 22))          # date-only, as before
    assert stale_style == D(2026, 12, 22)                                    # why the bug happened
    fixed = resolve_active_expiry(expiries, D(2026, 12, 22), now=at(D(2026, 12, 22), 22, 10))
    assert fixed == D(2026, 12, 29)
    universe = build(expiries, at(D(2026, 12, 22), 22, 10))
    assert universe.expiry == D(2026, 12, 29)
    assert universe.available_expiries == (D(2026, 12, 29),)
    assert all(c.expiry == D(2026, 12, 29) for c in universe.monitored_contracts)


@pytest.mark.parametrize("now, expected", [
    (at(D(2026, 12, 21), 23, 0), D(2026, 12, 22)),          # night before expiry
    (at(D(2026, 12, 22), 9, 0), D(2026, 12, 22)),           # pre-open on expiry day
    (at(D(2026, 12, 22), 15, 29, 59), D(2026, 12, 22)),     # last second of the expiring session
    (at(D(2026, 12, 22), 15, 30), D(2026, 12, 29)),         # expired the moment the session closes
    (at(D(2026, 12, 22), 22, 10), D(2026, 12, 29)),         # evening after expiry
    (at(D(2026, 12, 23), 9, 15), D(2026, 12, 29)),          # next morning
    (at(D(2026, 12, 29), 10, 0), D(2026, 12, 29)),          # the next expiry day itself
])
def test_expiry_day_transitions(now, expected):
    assert build([D(2026, 12, 22), D(2026, 12, 29), D(2027, 1, 5)], now).expiry == expected


@pytest.mark.parametrize("master, now, expected", [
    # exchange holiday moves the Thursday expiry to Wednesday
    ([D(2026, 12, 30), D(2027, 1, 7)], at(D(2026, 12, 29), 10), D(2026, 12, 30)),
    ([D(2026, 12, 30), D(2027, 1, 7)], at(D(2026, 12, 30), 16), D(2027, 1, 7)),
    # a Saturday special-session expiry is simply another date in the master
    ([D(2026, 12, 24), D(2026, 12, 26), D(2027, 1, 5)], at(D(2026, 12, 25), 8), D(2026, 12, 26)),
    # engine started on a market holiday (no session, no trading): nearest FUTURE date wins
    ([D(2026, 12, 24), D(2026, 12, 31)], at(D(2026, 12, 25), 11), D(2026, 12, 31)),
    # long gap after the last weekly expiry
    ([D(2026, 12, 22), D(2027, 2, 2)], at(D(2026, 12, 23), 10), D(2027, 2, 2)),
])
def test_holiday_shifted_and_irregular_calendars_follow_the_master_not_weekdays(master, now, expected):
    assert resolve_active_expiry(master, now.date(), now=now) == expected
    assert build(master, now).expiry == expected


def test_no_weekday_or_hardcoded_date_logic_in_expiry_selection():
    root = pathlib.Path(__file__).parent.parent
    for relative in ("broker/instruments.py", "broker/universe_manager.py", "options/expiry.py"):
        source = (root / relative).read_text()
        for banned in ("weekday()", "isoweekday", "calendar.", "timedelta(days=7", "2026-12"):
            assert banned not in source, (relative, banned)


def test_when_every_expiry_has_passed_discovery_fails_loudly():
    with pytest.raises(InstrumentDataError, match="expired"):
        build([D(2026, 12, 22)], at(D(2026, 12, 22), 22, 10))
    with pytest.raises(InstrumentDataError, match="expired"):
        resolve_active_expiry([], D(2026, 12, 22), now=at(D(2026, 12, 22)))


# ------------------------------------------------ CE and PE share one valid expiry
def test_an_expiry_without_both_sides_is_skipped_and_the_reason_is_recorded():
    now = at(D(2026, 12, 21), 20, 0)
    near, far = D(2026, 12, 22), D(2026, 12, 29)
    api = FakeApi(contract_rows=rows_for([near], sides=("CE",)) + rows_for([far]))
    universe = build_option_universe(api, INDEX, 25450.0, now.date(), 10, now=now, session_close=CLOSE)
    assert universe.expiry == far
    assert {c.option_type for c in universe.monitored_contracts} == {"CE", "PE"}
    assert {c.expiry for c in universe.monitored_contracts} == {far}
    assert universe.skipped_expiries == ((near, "missing PE contracts"),)
    assert universe.summary()["skipped_expiries"] == {"2026-12-22": "missing PE contracts"}


def test_no_expiry_with_both_sides_is_an_error_not_a_guess():
    now = at(D(2026, 12, 21), 20, 0)
    api = FakeApi(contract_rows=rows_for([D(2026, 12, 22)], sides=("CE",)) + rows_for([D(2026, 12, 29)], sides=("PE",)))
    with pytest.raises(InstrumentDataError, match="both CE and PE"):
        build_option_universe(api, INDEX, 25450.0, now.date(), 10, now=now, session_close=CLOSE)


def test_inconsistent_lot_sizes_still_fail_instead_of_silently_using_another_expiry():
    now = at(D(2026, 12, 21), 20, 0)
    rows = rows_for([D(2026, 12, 22)], lot=65)
    rows[3]["lot_size"] = 75
    api = FakeApi(contract_rows=rows + rows_for([D(2026, 12, 29)]))
    with pytest.raises(InstrumentDataError, match="inconsistent lot sizes"):
        build_option_universe(api, INDEX, 25450.0, now.date(), 10, now=now, session_close=CLOSE)


def test_selection_for_ce_and_pe_uses_only_the_active_expiry():
    now = at(D(2026, 12, 23), 10, 0, 5)
    universe = build([D(2026, 12, 22), D(2026, 12, 29)], now)
    cfg = option_settings_from_config(load_config(env={
        "UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}))
    views = {c.instrument_key: ContractQuoteView(
        c.instrument_key, ltp=40.0, bid_price=39.9, ask_price=40.1, bid_qty=650, ask_qty=650,
        volume_today=100000, oi=500000.0,
        greeks={"delta": 0.5 if c.option_type == "CE" else -0.5, "gamma": 0.004, "theta": -3.0, "vega": 4.0, "rho": 0.1},
        iv=0.14, age_seconds=1.0, prior_ltp=39.0) for c in universe.monitored_contracts}
    for direction, side in (("BULLISH", "CE"), ("BEARISH", "PE")):
        candidate = SimpleNamespace(candidate_id="c", direction=direction, is_expired_as_of=lambda n: False)
        chosen = select_contract(candidate, universe.monitored_contracts, 25450.0, 50.0, universe.expiry,
                                 views, now, cfg)
        assert chosen.selected is not None and chosen.selected.option_type == side
        assert chosen.selected.expiry == D(2026, 12, 29)


# --------------------------------------------- invalid and untradable rows rejected
def test_invalid_untradable_and_expired_rows_never_reach_the_universe():
    now = at(D(2026, 12, 23), 10, 0)
    expiry = D(2026, 12, 29)
    rows = rows_for([D(2026, 12, 22), expiry])
    good = len([r for r in rows if r["expiry"] == expiry.isoformat() and abs(float(r["strike_price"]) - 25450) <= 500])
    bad = [
        {**rows[-1], "segment": "BSE_FO", "instrument_key": "BSE_FO|1"},            # wrong segment
        {**rows[-1], "instrument_key": ""},                                         # no key
        {**rows[-1], "lot_size": 0, "instrument_key": "NSE_FO|zero"},               # zero lot
        {**rows[-1], "strike_price": -5, "instrument_key": "NSE_FO|neg"},           # bad strike
        {**rows[-1], "expiry": "not-a-date", "instrument_key": "NSE_FO|date"},      # bad date
        {**rows[-1], "instrument_type": "FUT", "instrument_key": "NSE_FO|fut"},     # not an option
    ]
    api = FakeApi(contract_rows=rows + bad)
    universe = build_option_universe(api, INDEX, 25450.0, now.date(), 10, now=now, session_close=CLOSE)
    assert universe.malformed_rows_skipped >= len(bad)
    assert len(universe.monitored_contracts) == good
    assert {c.expiry for c in universe.monitored_contracts} == {expiry}
    assert all(c.instrument_key.startswith("NSE_FO|2026-12-29") for c in universe.monitored_contracts)


# ----------------------------------- selection and risk reject an expired expiry
def option_views(keys):
    return {k: ContractQuoteView(
        k, ltp=40.0, bid_price=39.9, ask_price=40.1, bid_qty=650, ask_qty=650, volume_today=100000,
        oi=500000.0, greeks={"delta": -0.5, "gamma": 0.004, "theta": -3.0, "vega": 4.0, "rho": 0.1},
        iv=0.14, age_seconds=1.0, prior_ltp=39.0) for k in keys}


def test_the_stale_universe_cannot_select_anything_and_says_why():
    """The incident: the universe still held the 22 Dec expiry on 23 Dec."""
    stale = build([D(2026, 12, 22), D(2026, 12, 29)], at(D(2026, 12, 22), 10, 0))
    assert stale.expiry == D(2026, 12, 22)
    now = at(D(2026, 12, 23), 10, 0, 5)
    assert not stale.is_tradable(now)
    cfg = option_settings_from_config(load_config(env={
        "UPSTOX_ACCESS_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}))
    candidate = SimpleNamespace(candidate_id="c", direction="BEARISH", is_expired_as_of=lambda n: False)
    chosen = select_contract(candidate, stale.monitored_contracts, 25450.0, 50.0, stale.expiry,
                             option_views(c.instrument_key for c in stale.monitored_contracts), now, cfg)
    assert chosen.selected is None and chosen.considered == ()
    assert "not tradable" in chosen.reasons[0] and "rebuilt" in chosen.reasons[0]


def test_an_expired_contract_never_passes_evaluation_even_if_selected_directly():
    contract = SimpleNamespace(
        instrument_key="K", trading_symbol="NIFTY 25450 PE 22 DEC 26", expiry=D(2026, 12, 22),
        strike=25450.0, option_type="PE", lot_size=65)
    view = option_views(["K"])["K"]
    settings = OptionSettings()
    before = evaluate_contract(contract, view, at(D(2026, 12, 23), 10), settings)
    assert not before.passed and any("expired on 2026-12-22" in r for r in before.fail_reasons)
    after_close = evaluate_contract(contract, view, at(D(2026, 12, 22), 15, 31), settings)
    assert not after_close.passed and any("stopped trading" in r for r in after_close.fail_reasons)
    during = evaluate_contract(contract, view, at(D(2026, 12, 22), 10), settings)
    assert not any("expired" in r or "stopped trading" in r for r in during.fail_reasons)


def risk_inputs(**overrides):
    params = dict(
        exchange_now=at(D(2026, 12, 14), 10, 30), data_gate_allowed=True, data_gate_blocking={},
        segment_statuses={"NSE_FO": "NORMAL_OPEN"}, spot_ltp=26000.0,
        candidates=[Candidate("c-1", "BULLISH")], scores={"CE": Score(), "PE": Score()},
        selections={"CE": selection("CE", assessment("CE"))}, active_expiry=D(2026, 12, 17),
    )
    params.update(overrides)
    return RiskInputs(**params)


def test_risk_refuses_a_signal_on_an_expiry_that_stopped_trading():
    live = decide(risk_inputs(), InMemorySignalState(), risk_settings())
    assert live.state == "BUY_CE" and live.gates["expiry_tradable"] is True
    stale = decide(risk_inputs(active_expiry=D(2026, 12, 13)), InMemorySignalState(), risk_settings())
    assert stale.state == "NO_TRADE" and stale.gates["expiry_tradable"] is False
    assert "no longer tradable" in " ".join(stale.veto_reasons)
    same_day_after_close = decide(
        risk_inputs(exchange_now=at(D(2026, 12, 17), 15, 31), active_expiry=D(2026, 12, 17)),
        InMemorySignalState(), risk_settings())
    assert same_day_after_close.state == "NO_TRADE"


def test_risk_refuses_ce_and_pe_selections_on_different_expiries():
    other = assessment("PE", expiry=D(2026, 12, 24), strike=25950.0)
    decision = decide(
        risk_inputs(selections={"CE": selection("CE", assessment("CE")), "PE": selection("PE", other)}),
        InMemorySignalState(), risk_settings())
    assert decision.state == "NO_TRADE" and decision.gates["ce_pe_same_expiry"] is False
    assert "different expiries" in " ".join(decision.veto_reasons)


# ------------------------------------------------------------ universe refresh
def make_manager(initial_now, later_universes, fail_times=0):
    state = {"calls": 0, "built": []}
    universe = build([D(2026, 12, 22), D(2026, 12, 29), D(2027, 1, 5)], initial_now)

    def discover(now):
        state["calls"] += 1
        if state["calls"] <= fail_times:
            raise InstrumentDataError("master unavailable")
        built = build(later_universes, now)
        state["built"].append(built)
        return built

    return UniverseManager(universe, discover, retry_seconds=60.0), state


def test_no_rebuild_while_the_active_expiry_is_still_the_nearest_tradable_one():
    manager, state = make_manager(at(D(2026, 12, 22), 9, 0), [D(2026, 12, 22), D(2026, 12, 29)])
    for hh, mm in ((9, 30), (12, 0), (15, 29)):
        assert manager.maintain(at(D(2026, 12, 22), hh, mm)) is None
    assert state["calls"] == 0 and manager.universe.expiry == D(2026, 12, 22)


def test_universe_is_rebuilt_when_the_expiring_session_closes():
    manager, state = make_manager(at(D(2026, 12, 22), 9, 0), [D(2026, 12, 22), D(2026, 12, 29), D(2027, 1, 5)])
    assert manager.due(at(D(2026, 12, 22), 15, 30)) is not None
    refresh = manager.maintain(at(D(2026, 12, 22), 15, 31))
    assert refresh is not None and refresh.expiry_changed
    assert refresh.old.expiry == D(2026, 12, 22) and refresh.new.expiry == D(2026, 12, 29)
    assert manager.universe.expiry == D(2026, 12, 29) and manager.is_tradable(at(D(2026, 12, 23), 10))
    assert "no longer tradable" in refresh.reason
    assert refresh.removed_keys and refresh.added_keys           # a different contract set
    assert set(refresh.added_keys).isdisjoint(refresh.removed_keys)
    assert manager.maintain(at(D(2026, 12, 23), 10)) is None and state["calls"] == 1   # stable afterwards


def test_a_failed_rebuild_suspends_trading_and_retries_after_the_back_off():
    manager, state = make_manager(at(D(2026, 12, 22), 9, 0), [D(2026, 12, 29)], fail_times=2)
    t0 = at(D(2026, 12, 23), 9, 15, 0)
    assert manager.maintain(t0) is None and state["calls"] == 1
    assert not manager.is_tradable(t0) and manager.failures == 1 and "master unavailable" in manager.last_error
    assert manager.maintain(t0 + dt.timedelta(seconds=30)) is None and state["calls"] == 1   # backing off
    assert manager.maintain(t0 + dt.timedelta(seconds=61)) is None and state["calls"] == 2   # second failure
    assert manager.maintain(t0 + dt.timedelta(seconds=90)) is None and state["calls"] == 2
    refresh = manager.maintain(t0 + dt.timedelta(seconds=125))
    assert refresh is not None and refresh.new.expiry == D(2026, 12, 29)
    assert manager.failures == 0 and manager.last_error is None
    assert manager.is_tradable(t0 + dt.timedelta(seconds=125))


def test_exhausted_known_expiries_trigger_a_master_reread():
    manager, state = make_manager(at(D(2026, 12, 21), 20, 0), [D(2027, 1, 5)])
    manager._universe = build([D(2026, 12, 22)], at(D(2026, 12, 21), 20, 0))     # knows only 22 Dec
    assert manager.due(at(D(2026, 12, 22), 10)) is None
    assert manager.due(at(D(2026, 12, 22), 16)) is not None
    refresh = manager.maintain(at(D(2026, 12, 22), 16))
    assert refresh.new.expiry == D(2027, 1, 5)


# ---------------------------------------------------- WebSocket resubscription
class LiveSocket:
    """A connected socket that stays quiet and records every outbound message."""

    def __init__(self, sink):
        self.sink = sink

    async def connect(self):
        return None

    async def send(self, payload):
        self.sink.append(json.loads(payload.decode()))

    async def recv(self):
        await asyncio.sleep(3600)

    async def close(self):
        return None


def make_collector(sink, keys=("IDX", "OLD1", "OLD2")):
    return MarketDataCollector(
        instrument_keys=list(keys), mode="full", authorize=lambda: "wss://x",
        socket_factory=lambda url: LiveSocket(sink), recv_timeout_seconds=0.05,
        reconnect_base_seconds=0.0, reconnect_max_attempts=1, chunk_size=2,
        clock=lambda: at(D(2026, 12, 23), 10), guid_factory=iter(f"g{i}" for i in range(100)).__next__,
    )


async def with_running_collector(collector, action, settle=0.4):
    stop = threading.Event()
    task = asyncio.create_task(collector.run_async(stop))
    for _ in range(200):
        if collector.connection_state() == "CONNECTED":
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    action()
    await asyncio.sleep(settle)
    stop.set()
    await asyncio.wait_for(task, 5)


def test_unsubscribe_message_shape():
    decoded = json.loads(build_unsubscription_message("g1", ["A", "B"]).decode())
    assert decoded == {"guid": "g1", "method": "unsub", "data": {"instrumentKeys": ["A", "B"]}}
    with pytest.raises(ValueError):
        build_unsubscription_message("g", [])


def test_changing_keys_while_connected_sends_unsub_then_sub_and_drops_old_quotes():
    sent: list[dict] = []
    collector = make_collector(sent)
    outcome = {}

    def change():
        collector.apply_frame_fields({"OLD1": {"ltp": 10.0, "exchange_ts_ms": 1}}, at(D(2026, 12, 23), 10))
        assert collector.quote("OLD1") is not None
        outcome["delta"] = collector.update_instrument_keys(["IDX", "OLD2", "NEW1", "NEW2", "NEW3"])

    asyncio.run(with_running_collector(collector, change))
    initial = [m for m in sent if m["method"] == "sub"][:2]
    assert [m["data"]["instrumentKeys"] for m in initial] == [["IDX", "OLD1"], ["OLD2"]]   # chunked
    assert outcome["delta"] == (["NEW1", "NEW2", "NEW3"], ["OLD1"])
    after = sent[2:]
    assert [m["method"] for m in after] == ["unsub", "sub", "sub"]
    assert after[0]["data"]["instrumentKeys"] == ["OLD1"]
    assert [m["data"]["instrumentKeys"] for m in after[1:]] == [["NEW1", "NEW2"], ["NEW3"]]
    assert all(m["data"].get("mode", "full") == "full" for m in after[1:])
    assert collector.quote("OLD1") is None                                    # removed key dropped
    assert collector.instrument_keys() == ["IDX", "OLD2", "NEW1", "NEW2", "NEW3"]
    assert collector.health_snapshot()["expected_subscriptions"] == 5


def test_no_message_is_sent_when_the_key_set_is_unchanged():
    sent: list[dict] = []
    collector = make_collector(sent)
    asyncio.run(with_running_collector(collector, lambda: collector.update_instrument_keys(["OLD2", "IDX", "OLD1"])))
    assert [m["method"] for m in sent] == ["sub", "sub"]                       # only the initial subscribe


def test_a_reconnect_after_a_change_subscribes_to_the_full_new_set_once():
    sent: list[dict] = []
    collector = make_collector(sent, keys=("IDX", "OLD1"))
    collector.update_instrument_keys(["IDX", "NEW1"])        # before any connection: nothing queued
    asyncio.run(with_running_collector(collector, lambda: None))
    methods = [(m["method"], m["data"]["instrumentKeys"]) for m in sent]
    assert methods == [("sub", ["IDX", "NEW1"])]


def test_keys_changed_while_paused_are_used_by_the_next_connection():
    sent: list[dict] = []
    collector = make_collector(sent)
    collector._set_state(collector._state.__class__.PAUSED)
    collector.update_instrument_keys(["IDX", "NEXT"])
    assert sent == [] and collector._pending_subscribe == [] and collector._pending_unsubscribe == []
    assert collector.instrument_keys() == ["IDX", "NEXT"]


def test_updating_to_no_keys_is_rejected():
    with pytest.raises(ValueError):
        make_collector([]).update_instrument_keys([])
