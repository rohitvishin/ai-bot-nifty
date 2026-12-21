"""Shared fixtures: a real BUY_CE decision produced by the actual risk
manager, so notification/opportunity tests exercise genuine objects."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from intelligence.opportunity_scoring import ComponentScore, OpportunityScore
from options.contract_selector import ContractSelection
from options.option_evaluator import ContractAssessment
from risk.risk_manager import RiskInputs, RiskSettings, decide
from signals.signal_manager import InMemorySignalState

ZONE = ZoneInfo("Asia/Kolkata")
NOW = dt.datetime(2026, 12, 14, 10, 30, 5, tzinfo=ZONE)
EXPIRY = dt.date(2026, 12, 17)


@dataclass(frozen=True)
class StubCandidate:
    candidate_id: str = "cand-1"
    direction: str = "BULLISH"
    setup_type: str = "BREAKOUT_RETEST"
    reference_level: float = 25990.0
    entry_trigger: float = 26000.0
    invalidation_level: float = 25980.0
    exit_logic: str = "Exit if a completed 1m candle closes below 25990."
    evidence: tuple = (
        "breakout candle closed 26012.00 above reference 25990.00",
        "retest candle held the reference zone and closed above it",
        "latest completed close 26001.00 holds above the broken level",
    )
    expiry: object = None

    def is_expired_as_of(self, now) -> bool:
        return self.expiry is not None and now > self.expiry


def make_score() -> OpportunityScore:
    components = {
        "market_structure_regime": ComponentScore(10.0, 10.0, True, "d"),
        "breakout_retest_quality": ComponentScore(13.0, 15.0, True, "d"),
        "momentum": ComponentScore(8.0, 10.0, True, "d"),
        "leg_maturity": ComponentScore(15.0, 15.0, True, "d"),
        "remaining_room": ComponentScore(12.0, 15.0, True, "d"),
        "timeframe_alignment": ComponentScore(10.0, 10.0, True, "d"),
        "option_contract_quality": ComponentScore(8.0, 10.0, True, "d"),
        "participation_oi_volume": ComponentScore(0.0, 10.0, False, "d", 0.0),
        "volatility_suitability": ComponentScore(5.0, 5.0, True, "d"),
    }
    return OpportunityScore(
        direction="CE", raw_score=81.0, normalized_score=81.0, band="GOOD",
        coverage_percent=90.0, available_weight=90.0, component_scores=components,
        unavailable_components=["participation_oi_volume"], explanations=[],
        scoring_version="2.0", coverage_sufficient=True, alert_eligible_by_score=True,
    )


def make_assessment() -> ContractAssessment:
    return ContractAssessment(
        instrument_key="NSE_FO|52814", trading_symbol="NIFTY 26000 CE 17 DEC 26",
        option_type="CE", strike=26000.0, expiry=EXPIRY, lot_size=65, passed=True,
        cautions=("expires in 3 days: moderate time decay",),
        unavailable=("open_interest",), quality=0.8,
        metrics={"ask": 100.0, "bid": 99.0, "ltp": 99.5, "delta": 0.5},
    )


@pytest.fixture(autouse=True)
def telegram_outbox(monkeypatch):
    """Guarantee tests never reach the real Telegram API.

    `main.TelegramClient` is replaced by a recorder (messages land in the
    returned list) and `requests.post` is blocked outright. Tests of the real
    client inject their own mocked `post`, so they are unaffected.
    """
    import requests

    import main as app_main
    from notifications.telegram_bot import SendResult

    sent: list[str] = []

    class RecordingTelegramClient:
        def __init__(self, bot_token, chat_id, timeout=10.0, post=None):
            pass

        def send_message(self, text):
            sent.append(text)
            return SendResult(ok=True, message_id=len(sent))

    def blocked_post(*args, **kwargs):
        raise AssertionError("tests must not make real HTTP requests")

    monkeypatch.setattr(app_main, "TelegramClient", RecordingTelegramClient)
    monkeypatch.setattr(requests, "post", blocked_post)
    return sent


@pytest.fixture()
def bundle():
    candidate = StubCandidate()
    score = make_score()
    assessment = make_assessment()
    selection = ContractSelection("cand-1", "BULLISH", "CE", assessment, (assessment,), ("ok",))
    decision = decide(
        RiskInputs(
            exchange_now=NOW, data_gate_allowed=True, data_gate_blocking={},
            segment_statuses={"NSE_FO": "NORMAL_OPEN"}, spot_ltp=26000.0,
            candidates=[candidate], scores={"CE": score},
            selections={"CE": selection}, active_expiry=EXPIRY,
        ),
        InMemorySignalState(),
        RiskSettings(max_daily_trades=2),
    )
    assert decision.state == "BUY_CE"
    return SimpleNamespace(
        decision=decision, candidate=candidate, score=score,
        assessment=assessment, selection=selection, regime_label="TRENDING_BULLISH",
        spot=26000.0, now=NOW,
    )
