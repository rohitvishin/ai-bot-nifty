"""Upstox client wrapper tests (Phase 1). All API responses are mocked."""

from __future__ import annotations

import pytest

from broker.upstox_client import (
    UpstoxApiError,
    UpstoxAuthError,
    UpstoxRateLimitError,
    UpstoxClient,
)

TOKEN = "test-access-token-value"
PROFILE_BODY = {
    "status": "success",
    "data": {"user_id": "U123", "broker": "UPSTOX", "is_active": True},
}


def make_client(responder, max_attempts=3, backoff=0.0):
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client = UpstoxClient(
        access_token=TOKEN,
        requester=responder,
        max_attempts=max_attempts,
        backoff_base_seconds=backoff,
        sleep=fake_sleep,
    )
    return client, sleeps


def test_empty_token_is_rejected_immediately():
    with pytest.raises(UpstoxAuthError):
        UpstoxClient(access_token="")


def test_profile_success_returns_data_object():
    client, _ = make_client(lambda method, url, params: (200, PROFILE_BODY))
    assert client.get_profile()["broker"] == "UPSTOX"


def test_http_401_raises_auth_error_without_leaking_token():
    body = {"status": "error", "errors": [{"errorCode": "UDAPI100016", "message": "bad creds"}]}

    def responder(method, url, params):
        assert TOKEN not in url
        return 401, body

    client, _ = make_client(responder)
    with pytest.raises(UpstoxAuthError) as excinfo:
        client.get_profile()
    assert TOKEN not in str(excinfo.value)


def test_application_auth_error_code_maps_to_auth_error():
    body = {
        "status": "success",
        "data": {},
        "errors": [{"errorCode": "UDAPI100050", "message": "token invalid"}],
    }
    client, _ = make_client(lambda method, url, params: (200, body))
    with pytest.raises(UpstoxAuthError):
        client.get_profile()


def test_rate_limit_retries_with_backoff_then_succeeds():
    calls: list[int] = []

    def responder(method, url, params):
        calls.append(1)
        if len(calls) < 3:
            return 429, {"errors": [{"errorCode": "UDAPI10005", "message": "slow down"}]}
        return 200, PROFILE_BODY

    client, sleeps = make_client(responder, backoff=0.5)
    assert client.get_profile()["broker"] == "UPSTOX"
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


def test_rate_limit_exhausted_raises_rate_limit_error():
    calls: list[int] = []

    def responder(method, url, params):
        calls.append(1)
        return 429, {"errors": [{"errorCode": "UDAPI10005", "message": "slow down"}]}

    client, _ = make_client(responder, max_attempts=2, backoff=0.0)
    with pytest.raises(UpstoxRateLimitError):
        client.get_profile()
    assert len(calls) == 2


def test_transient_500_retries_then_succeeds():
    calls: list[int] = []

    def responder(method, url, params):
        calls.append(1)
        if len(calls) == 1:
            return 500, {"message": "server error"}
        return 200, PROFILE_BODY

    client, _ = make_client(responder)
    assert client.get_profile()["is_active"] is True


def test_permanent_400_raises_api_error_with_code():
    body = {"errors": [{"errorCode": "UDAPI100036", "message": "bad params"}]}
    client, _ = make_client(lambda method, url, params: (400, body))
    with pytest.raises(UpstoxApiError) as excinfo:
        client.search_instruments(query="NIFTY")
    assert excinfo.value.error_code == "UDAPI100036"


def test_malformed_search_payload_raises_api_error():
    client, _ = make_client(lambda method, url, params: (200, {"status": "success", "data": {"not": "a list"}}))
    with pytest.raises(UpstoxApiError):
        client.search_instruments(query="NIFTY")


def test_non_json_body_is_handled_as_api_error():
    client, _ = make_client(lambda method, url, params: (502, {"status": "error", "message": "bad gateway"}))
    with pytest.raises(UpstoxApiError):
        client.get_option_contracts("NSE_INDEX|Nifty 50")


def test_search_sends_expected_filters_and_paginates():
    seen: list[tuple[str, dict | None]] = []

    def responder(method, url, params):
        seen.append((url, params))
        page = params["page_number"]
        if page == 1:
            return 200, {"data": [{"name": f"row{i}"} for i in range(30)]}
        return 200, {"data": [{"name": "last"}]}

    client, _ = make_client(responder)
    rows = list(client.iter_search(query="NIFTY", exchanges="NSE", segments="INDEX"))
    assert len(rows) == 31
    search_calls = [params for url, params in seen if url.endswith("/instruments/search")]
    assert len(search_calls) == 2
    assert search_calls[0]["exchanges"] == "NSE"
    assert search_calls[0]["segments"] == "INDEX"
    assert search_calls[0]["records"] == 30


def test_option_contracts_request_and_response():
    seen: list[tuple[str, dict | None]] = []

    def responder(method, url, params):
        seen.append((url, params))
        return 200, {"data": [{"instrument_type": "CE"}]}

    client, _ = make_client(responder)
    rows = client.get_option_contracts("NSE_INDEX|Nifty 50", expiry_date="2026-12-17")
    assert rows[0]["instrument_type"] == "CE"
    url, params = seen[0]
    assert url.endswith("/v2/option/contract")
    assert params == {
        "instrument_key": "NSE_INDEX|Nifty 50",
        "expiry_date": "2026-12-17",
    }


def test_ltp_uses_v3_endpoint_and_joins_keys():
    seen: list[tuple[str, dict | None]] = []

    def responder(method, url, params):
        seen.append((url, params))
        return 200, {"data": {"NSE_INDEX|Nifty 50": {"last_price": 24000.0}}}

    client, _ = make_client(responder)
    quotes = client.get_ltp(["NSE_INDEX|Nifty 50", "NSE_FO:X"])
    assert quotes["NSE_INDEX|Nifty 50"]["last_price"] == 24000.0
    url, params = seen[0]
    assert url.endswith("/v3/market-quote/ltp")
    assert params["instrument_key"] == "NSE_INDEX|Nifty 50,NSE_FO:X"


def test_ltp_with_no_keys_skips_the_call():
    client, calls = make_client(lambda method, url, params: (_ for _ in ()).throw(AssertionError("must not call")))
    assert client.get_ltp([]) == {}
    assert calls == []


def test_static_ip_restriction_reports_precise_remediation():
    body = {"errors": [{"errorCode": "UDAPI1221", "message": "static IP configured required"}]}
    client, _ = make_client(lambda method, url, params: (401, body))
    with pytest.raises(UpstoxAuthError) as excinfo:
        client.get_profile()
    assert "static IP" in str(excinfo.value)
    assert "UDAPI1221" in str(excinfo.value)


def test_authorize_market_data_feed_returns_uri():
    seen: list[str] = []

    def responder(method, url, params):
        seen.append(url)
        return 200, {"data": {"authorized_redirect_uri": "wss://feed.example/abc?code=x"}}

    client, _ = make_client(responder)
    uri = client.authorize_market_data_feed()
    assert uri == "wss://feed.example/abc?code=x"
    assert seen[0].endswith("/v3/feed/market-data-feed/authorize")


def test_authorize_market_data_feed_rejects_missing_uri():
    client, _ = make_client(lambda method, url, params: (200, {"data": {}}))
    with pytest.raises(UpstoxApiError, match="authorized_redirect_uri"):
        client.authorize_market_data_feed()


# ------------------------------------------------------------- candle history
CANDLE_BODY = {"status": "success", "data": {"candles": [
    ["2026-12-18T15:25:00+05:30", 100.0, 101.0, 99.0, 100.5, 0, 0],
    ["2026-12-18T15:10:00+05:30", 99.0, 100.0, 98.5, 100.0, 0, 0],
]}}


def test_historical_candles_use_the_v3_path_with_an_encoded_instrument_key():
    seen = {}

    def responder(method, url, params):
        seen["url"] = url
        return 200, CANDLE_BODY

    client, _ = make_client(responder)
    rows = client.get_historical_candles("NSE_INDEX|Nifty 50", 15, "2026-12-20", "2026-12-11")
    assert seen["url"] == (
        "https://api.upstox.com/v3/historical-candle/NSE_INDEX%7CNifty%2050"
        "/minutes/15/2026-12-20/2026-12-11"
    )
    assert len(rows) == 2 and rows[0][4] == 100.5


def test_intraday_candles_use_the_v3_intraday_path():
    seen = {}

    def responder(method, url, params):
        seen["url"] = url
        return 200, CANDLE_BODY

    client, _ = make_client(responder)
    client.get_intraday_candles("NSE_INDEX|Nifty 50", 5)
    assert seen["url"] == (
        "https://api.upstox.com/v3/historical-candle/intraday/NSE_INDEX%7CNifty%2050/minutes/5"
    )


@pytest.mark.parametrize("body", [
    {"status": "success", "data": {}},
    {"status": "success", "data": {"candles": "nope"}},
    {"status": "success", "data": {"candles": [[1, 2]]}},
])
def test_malformed_candle_payloads_raise_a_typed_error(body):
    client, _ = make_client(lambda method, url, params: (200, body))
    with pytest.raises(UpstoxApiError, match="malformed"):
        client.get_historical_candles("NSE_INDEX|Nifty 50", 5, "2026-12-20", "2026-12-11")


def test_candle_requests_fail_fast_on_an_expired_token():
    body = {"status": "error", "errors": [{"errorCode": "UDAPI100050", "message": "Invalid token"}]}
    client, _ = make_client(lambda method, url, params: (401, body))
    with pytest.raises(UpstoxAuthError):
        client.get_intraday_candles("NSE_INDEX|Nifty 50", 5)
