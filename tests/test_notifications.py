"""Telegram notification tests (Phase 11) against a MOCKED Telegram API:
message formatting/validation, the HTTP client, and the retry-safe
dispatcher including restart recovery. No network, no real credentials."""

from __future__ import annotations

import dataclasses
import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import requests

from data.operational_store import OperationalStore, OpportunityDraft, signal_id_for
from notifications.dispatcher import DispatchSettings, NotificationDispatcher
from notifications.message_formatter import (
    AlertView,
    OutcomeView,
    PlaceholderError,
    assert_message_safe,
    build_alert_view,
    format_alert,
    format_outcome,
)
from notifications.telegram_bot import SendResult, TelegramClient

ZONE = ZoneInfo("Asia/Kolkata")
TOKEN = "123456789:AAFakeTokenValue_abc-123"


def make_view(bundle, **overrides) -> AlertView:
    signal_id = signal_id_for(bundle.decision.idempotency_key)
    view = build_alert_view(
        signal_id, bundle.decision, bundle.regime_label, bundle.candidate,
        bundle.score, bundle.assessment, bundle.spot, trades_after=1,
    )
    return dataclasses.replace(view, **overrides) if overrides else view


# ---------------------------------------------------------------- formatting
def test_alert_contains_every_required_section_and_value(bundle):
    text = format_alert(make_view(bundle))
    signal_id = signal_id_for(bundle.decision.idempotency_key)
    for fragment in (
        "NIFTY SIGNAL ENGINE", "BUY NIFTY CE", f"Signal ID: {signal_id}",
        "Time: 2026-12-14 10:30:05 IST", "Regime: TRENDING_BULLISH",
        "Setup: Breakout + successful retest",
        "Signal quality: 81/100 (GOOD)", "Data confidence: 90%",
        "Score parts:", "Regime 10/10", "Participation unavailable",
        "NIFTY Spot: 26,000.00", "Contract: NIFTY 26000 CE 17 DEC 26",
        "Expiry: 2026-12-17", "Strike: 26,000", "Option LTP: 99.50",
        "Bid / Ask: 99.00 / 100.00", "Entry zone: 100.00 - 100.50",
        "Target (premium): 120.00", "Stop-Loss (premium): 90.00",
        "Invalidation (NIFTY): 25,980.00", "Exit logic: Exit if a completed 1m",
        "est. reward/risk", "WHY THIS SIGNAL", "- breakout candle closed",
        "Unavailable data:", "CAUTIONS", "Risk checks: PASSED",
        "Daily trade count: 1/2", "Manual execution only.",
        "Verify live price and liquidity before placing an order.",
        "not an order or a fill",
    ):
        assert fragment in text, fragment
    assert len(text) < 4096


def test_alert_is_mobile_friendly_plain_text(bundle):
    text = format_alert(make_view(bundle))
    assert max(len(line) for line in text.splitlines()) <= 175
    assert "*" not in text and "`" not in text and "<" not in text and ">" not in text
    assert text.count("\n\n") >= 5  # visually separated sections


def test_alert_never_claims_an_order_or_fill(bundle):
    text = format_alert(make_view(bundle)).lower()
    for phrase in ("order placed", "order was placed", "filled at", "executed at",
                   "position opened"):
        assert phrase not in text


def test_bid_ask_unavailable_is_rendered_as_a_word_not_a_blank(bundle):
    text = format_alert(make_view(bundle, bid=None, ask=None))
    assert "Bid / Ask: unavailable" in text


@pytest.mark.parametrize(
    "overrides",
    [
        dict(spot=None), dict(ltp=None), dict(target_premium=None),
        dict(stop_loss_premium=float("nan")), dict(entry_zone_low=float("inf")),
        dict(est_net_risk=None), dict(evidence=()), dict(exit_logic=" "),
        dict(signal_id=""), dict(regime=""), dict(trading_symbol=None),
        dict(decided_at=dt.datetime(2026, 12, 14, 10, 30)),  # naive timestamp
        dict(option_type="XX"), dict(spot=-5.0),
    ],
)
def test_missing_or_invalid_values_cannot_become_a_live_message(bundle, overrides):
    with pytest.raises(PlaceholderError):
        format_alert(make_view(bundle, **overrides))


@pytest.mark.parametrize(
    "text",
    [
        "Entry: <price>", "Target {target}", "Stop-Loss: None", "LTP nan",
        "Premium inf", "value null", "TODO fill in", "PLACEHOLDER symbol",
        "example value 100", "Your order was placed", "order has been filled",
        "executed at 99.5", "position opened", "", "   ", "x" * 4097,
    ],
)
def test_placeholder_and_claim_scanner_rejects_unsafe_text(text):
    with pytest.raises(PlaceholderError):
        assert_message_safe(text)


def test_scanner_accepts_the_required_footer_wording():
    assert_message_safe(
        "Manual execution only.\nVerify live price and liquidity before placing "
        "an order.\nThis is not a confirmed trade or profit."
    )


def outcome_view(status="TARGET_HIT", level=120.0, observed=121.5):
    return OutcomeView(
        opportunity_id="SIG-ABC123", status=status,
        trading_symbol="NIFTY 26000 CE 17 DEC 26", entry_reference=100.0,
        level=level, observed_premium=observed,
        outcome_at=dt.datetime(2026, 12, 14, 11, 2, 9, tzinfo=ZONE),
    )


def test_target_hit_message_follows_the_specified_template():
    lines = format_outcome(outcome_view()).splitlines()
    assert lines == [
        "NIFTY OPPORTUNITY UPDATE", "", "Status: TARGET HIT",
        "Opportunity ID: SIG-ABC123", "Contract: NIFTY 26000 CE 17 DEC 26", "",
        "Entry Reference: 100.00", "Target: 120.00",
        "Observed Premium: 121.50 (LTP)", "",
        "Time: 2026-12-14 11:02:09 IST", "", "Signal outcome: TARGET HIT",
        "Manual execution only. This is not a confirmed trade or profit.",
    ]


def test_stop_loss_message_follows_the_specified_template():
    lines = format_outcome(outcome_view("STOP_LOSS_HIT", 90.0, 89.0)).splitlines()
    assert lines[2] == "Status: STOP-LOSS HIT"
    assert "Stop-Loss: 90.00" in lines and "Observed Premium: 89.00 (LTP)" in lines
    assert lines[-2] == "Signal outcome: STOP-LOSS HIT"
    assert lines[-1] == "Manual execution only. This is not a confirmed trade or loss."


def test_outcome_messages_reject_bad_input():
    with pytest.raises(PlaceholderError):
        format_outcome(outcome_view("CLOSED_BY_TIME"))
    with pytest.raises(PlaceholderError):
        format_outcome(outcome_view(observed=None))
    with pytest.raises(PlaceholderError):
        format_outcome(dataclasses.replace(
            outcome_view(), outcome_at=dt.datetime(2026, 12, 14, 11, 0)))


# ------------------------------------------------------------ Telegram client
class FakeResponse:
    def __init__(self, status_code=200, body=None, raises_on_json=False):
        self.status_code = status_code
        self._body = body
        self._raises = raises_on_json

    def json(self):
        if self._raises:
            raise ValueError("not json")
        return self._body


def client_with(post):
    return TelegramClient(TOKEN, "987654", timeout=5.0, post=post)


def test_client_sends_plain_text_with_expected_payload():
    seen = {}

    def post(url, json, timeout):
        seen.update(url=url, json=json, timeout=timeout)
        return FakeResponse(200, {"ok": True, "result": {"message_id": 77}})

    result = client_with(post).send_message("hello")
    assert result.ok and result.message_id == 77
    assert seen["url"] == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert seen["json"] == {"chat_id": "987654", "text": "hello",
                            "disable_web_page_preview": True}
    assert "parse_mode" not in seen["json"] and seen["timeout"] == 5.0


def test_client_classifies_failures_without_leaking_the_token():
    cases = [
        (FakeResponse(429, {"ok": False, "description": "Too Many Requests",
                            "parameters": {"retry_after": 7}}), "retryable", 7.0),
        (FakeResponse(500, {"ok": False, "description": "oops"}), "retryable", None),
        (FakeResponse(502, None, raises_on_json=True), "retryable", None),
        (FakeResponse(401, {"ok": False, "description": "Unauthorized"}), "permanent", None),
        (FakeResponse(400, {"ok": False, "description": "chat not found"}), "permanent", None),
        (FakeResponse(200, {"ok": False}), "retryable", None),
    ]
    for response, kind, retry_after in cases:
        result = client_with(lambda url, json, timeout, r=response: r).send_message("x")
        assert result.ok is False
        assert result.permanent == (kind == "permanent")
        assert result.retryable == (kind == "retryable")
        assert result.retry_after_seconds == retry_after
        assert TOKEN not in (result.error or "")


def test_client_transport_errors_never_include_the_url_or_token():
    for exc, fragment in (
        (requests.exceptions.ReadTimeout(f"https://api.telegram.org/bot{TOKEN}/x"),
         "timed out"),
        (requests.exceptions.ConnectionError(f"bot{TOKEN}"), "connection error"),
        (requests.exceptions.InvalidURL(f"bot{TOKEN}"), "request failed"),
    ):
        def post(url, json, timeout, e=exc):
            raise e

        result = client_with(post).send_message("x")
        assert not result.ok and result.retryable and fragment in result.error
        assert "AAFake" not in result.error and "api.telegram.org" not in result.error


def test_client_validates_credentials_and_hides_them_in_repr():
    with pytest.raises(ValueError):
        TelegramClient("", "1")
    with pytest.raises(ValueError):
        TelegramClient("t", "")
    shown = repr(client_with(lambda *a, **k: None))
    assert TOKEN not in shown and "987654" not in shown


# ----------------------------------------------------------------- dispatcher
class ScriptedClient:
    def __init__(self, *results):
        self.results = list(results)
        self.sent: list[str] = []

    def send_message(self, text):
        self.sent.append(text)
        return self.results.pop(0) if self.results else SendResult(ok=True, message_id=1)


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += dt.timedelta(seconds=seconds)


def record(bundle, store, text=None):
    view = make_view(bundle)
    draft = OpportunityDraft("TRENDING_BULLISH", {"normalized_score": 88.9},
                             text or format_alert(view))
    outcome, signal_id = store.record_signal(bundle.decision, 2, draft)
    assert outcome.value == "RECORDED"
    return signal_id


def dispatcher(store, client, clock, **settings):
    params = dict(send_enabled=True, max_alert_age_seconds=600.0, max_attempts=4,
                  retry_base_seconds=5.0, retry_max_seconds=60.0)
    params.update(settings)
    return NotificationDispatcher(store, client, DispatchSettings(**params), clock)


def test_alert_is_delivered_exactly_once_and_never_resent(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    client = ScriptedClient()
    run = dispatcher(store, client, Clock(bundle.now))
    assert [r.action for r in run.run_once()] == ["DELIVERED"]
    assert run.run_once() == [] and run.run_once() == []
    assert len(client.sent) == 1 and client.sent[0].startswith("NIFTY SIGNAL ENGINE")
    row = store.get_notification(f"alert:{signal_id}")
    assert row["status"] == "DELIVERED" and row["attempt_count"] == 1
    assert row["delivered_at"] is not None


def test_failed_delivery_is_visible_backs_off_then_recovers(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    clock = Clock(bundle.now)
    client = ScriptedClient(SendResult(ok=False, error="connection error"))
    run = dispatcher(store, client, clock)
    assert run.run_once()[0].action == "FAILED"
    row = store.get_notification(f"alert:{signal_id}")
    assert row["status"] == "FAILED" and row["error_summary"] == "connection error"
    assert len(store.pending_notifications()) == 1  # visible and recoverable

    clock.advance(2)  # inside the 5s backoff
    assert run.run_once()[0].action == "NOT_DUE" and len(client.sent) == 1
    clock.advance(4)  # backoff elapsed
    assert run.run_once()[0].action == "DELIVERED" and len(client.sent) == 2
    assert client.sent[0] == client.sent[1]  # identical stored text resent
    assert store.get_notification(f"alert:{signal_id}")["attempt_count"] == 2
    clock.advance(3600)
    assert run.run_once() == [] and len(client.sent) == 2


def test_exponential_backoff_and_telegram_retry_after_are_respected(bundle):
    store = OperationalStore(":memory:")
    record(bundle, store)
    clock = Clock(bundle.now)
    client = ScriptedClient(
        SendResult(ok=False, retry_after_seconds=30.0, error="rate limited (HTTP 429)"),
        SendResult(ok=False, error="timeout"),
    )
    run = dispatcher(store, client, clock)
    run.run_once()
    clock.advance(10)  # beyond 5s base but inside retry_after=30
    assert run.run_once()[0].action == "NOT_DUE"
    clock.advance(21)
    assert run.run_once()[0].action == "FAILED"  # second failure
    clock.advance(6)   # attempt 2 backoff is 10s
    assert run.run_once()[0].action == "NOT_DUE"
    clock.advance(5)
    assert run.run_once()[0].action == "DELIVERED"


def test_permanent_error_abandons_without_retrying(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    client = ScriptedClient(SendResult(
        ok=False, retryable=False, permanent=True,
        error="permanent Telegram error HTTP 401: Unauthorized"))
    run = dispatcher(store, client, Clock(bundle.now))
    assert run.run_once()[0].action == "ABANDONED"
    row = store.get_notification(f"alert:{signal_id}")
    assert row["status"] == "ABANDONED" and "401" in row["error_summary"]
    assert run.run_once() == [] and len(client.sent) == 1


def test_attempts_are_capped_and_then_abandoned(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    clock = Clock(bundle.now)
    client = ScriptedClient(*[SendResult(ok=False, error="boom")] * 10)
    run = dispatcher(store, client, clock, max_attempts=2, retry_base_seconds=1.0,
                     retry_max_seconds=1.0)
    for _ in range(4):
        run.run_once()
        clock.advance(2)
    assert len(client.sent) == 2
    row = store.get_notification(f"alert:{signal_id}")
    assert row["status"] == "ABANDONED" and "attempts exhausted" in row["error_summary"]


def test_stale_entry_alert_is_abandoned_instead_of_sent_late(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    client = ScriptedClient()
    late = Clock(bundle.now + dt.timedelta(seconds=601))
    result = dispatcher(store, client, late).run_once()[0]
    assert result.action == "ABANDONED" and client.sent == []
    assert "was not sent late" in store.get_notification(f"alert:{signal_id}")["error_summary"]


def test_outcome_notifications_are_not_age_limited(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    store.record_notification_attempt(f"alert:{signal_id}", True, bundle.now)
    text = format_outcome(outcome_view())
    store.finalize_opportunity(
        signal_id, "TARGET_HIT", bundle.now + dt.timedelta(hours=3), 121.5, "hit", text)
    client = ScriptedClient()
    run = dispatcher(store, client, Clock(bundle.now + dt.timedelta(hours=5)))
    assert [r.action for r in run.run_once()] == ["DELIVERED"]
    assert client.sent == [text]


def test_status_is_rechecked_immediately_before_sending(bundle):
    """A row delivered between listing and sending must not be sent again."""
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)
    stale_snapshot = dict(store.pending_notifications()[0])  # taken while PENDING
    assert stale_snapshot["status"] == "PENDING"
    store.record_notification_attempt(f"alert:{signal_id}", True, bundle.now)  # raced
    client = ScriptedClient()
    run = dispatcher(store, client, Clock(bundle.now))
    result = run._process(stale_snapshot)
    assert result.action == "SKIPPED" and client.sent == []
    assert store.get_notification(f"alert:{signal_id}")["attempt_count"] == 1


def test_disabled_sending_keeps_messages_pending(bundle):
    store = OperationalStore(":memory:")
    record(bundle, store)
    client = ScriptedClient()
    run = dispatcher(store, client, Clock(bundle.now), send_enabled=False)
    assert run.run_once()[0].action == "DISABLED"
    assert client.sent == [] and len(store.pending_notifications()) == 1


def test_unsafe_stored_text_is_never_sent(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store, text="BUY NIFTY CE\nEntry: <price>\nTarget: None")
    client = ScriptedClient()
    result = dispatcher(store, client, Clock(bundle.now)).run_once()[0]
    assert result.action == "ABANDONED" and client.sent == []
    assert "unsafe message" in store.get_notification(f"alert:{signal_id}")["error_summary"]


def test_a_failing_row_does_not_block_other_notifications(bundle):
    store = OperationalStore(":memory:")
    signal_id = record(bundle, store)

    class Exploding(ScriptedClient):
        def send_message(self, text):
            raise RuntimeError("client bug")

    result = dispatcher(store, Exploding(), Clock(bundle.now)).run_once()
    assert result[0].action == "FAILED" and result[0].detail == "internal error"
    assert store.get_notification(f"alert:{signal_id}")["status"] == "PENDING"


def test_delivery_state_and_text_survive_a_restart_without_duplicates(bundle, tmp_path):
    path = str(tmp_path / "ops.sqlite3")
    first_store = OperationalStore(path)
    signal_id = record(bundle, first_store)
    first = ScriptedClient(SendResult(ok=False, error="network down"))
    dispatcher(first_store, first, Clock(bundle.now)).run_once()
    first_store.close()

    second_store = OperationalStore(path)
    pending = second_store.pending_notifications()
    assert len(pending) == 1 and pending[0]["status"] == "FAILED"
    second = ScriptedClient()
    run = dispatcher(second_store, second, Clock(bundle.now + dt.timedelta(seconds=30)))
    assert run.run_once()[0].action == "DELIVERED"
    assert second.sent == first.sent  # identical text recovered from the database
    second_store.close()

    third_store = OperationalStore(path)
    third = ScriptedClient()
    run = dispatcher(third_store, third, Clock(bundle.now + dt.timedelta(minutes=5)))
    assert run.run_once() == [] and third.sent == []
    assert third_store.get_notification(f"alert:{signal_id}")["status"] == "DELIVERED"
    third_store.close()


def test_dispatch_settings_validation():
    for bad in (dict(max_alert_age_seconds=0), dict(max_attempts=0),
                dict(retry_base_seconds=0), dict(retry_base_seconds=10, retry_max_seconds=5)):
        with pytest.raises(ValueError):
            DispatchSettings(**bad).validate()



def strategy_assessment_stub():
    from types import SimpleNamespace
    return SimpleNamespace(
        leg=SimpleNamespace(available=True, maturity="DEVELOPING", leg_move_atr=2.6,
                            leg_move_points=26.0, pace="STEADY"),
        room=SimpleNamespace(available=True, open_room=False, room_points=48.0,
                             level_price=26048.0, room_ratio=2.4),
        mtf=SimpleNamespace(alignment="PARTIAL", setup_class="CONTINUATION",
                            tf5=SimpleNamespace(trend="BULLISH"), tf15=SimpleNamespace(trend="NEUTRAL")),
    )


def test_alert_carries_leg_room_timeframes_expiry_and_entry_reference(bundle):
    import dataclasses as dc
    decision = dc.replace(bundle.decision, assessment=strategy_assessment_stub())
    candidate = dc.replace(bundle.candidate, expiry=dt.datetime(2026, 12, 14, 11, 15, tzinfo=ZONE))
    view = build_alert_view(
        signal_id_for(decision.idempotency_key), decision, bundle.regime_label, candidate,
        bundle.score, bundle.assessment, bundle.spot, trades_after=1,
    )
    text = format_alert(view)
    for fragment in (
        "Leg: DEVELOPING (2.6 ATR, 26 pts, steady)",
        "Room: 48 pts to 26,048 (ratio 2.4x the stop distance)",
        "Timeframes: 5m Bullish, 15m Neutral (partial, continuation)",
        "Entry reference (ask): 100.00",
        "Alert valid until: 11:15 (setup expiry)",
        "Data confidence: 90%",
    ):
        assert fragment in text, fragment
    assert len(text) < 4096 and "None" not in text


def test_alert_without_strategy_context_omits_those_lines_instead_of_inventing_them(bundle):
    text = format_alert(make_view(bundle))
    assert "Leg:" not in text and "Room:" not in text and "Timeframes:" not in text
