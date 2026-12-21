"""Upstox REST API client wrapper.

Endpoints verified against current official Upstox API documentation
(reviewed 2026-12-13; sources mirrored from upstox.com/developer/
api-documentation):

- GET /v2/user/profile            authentication/account check
- GET /v2/instruments/search      instrument search with filters and paging
- GET /v2/option/contract         option contracts for an underlying/expiry
- GET /v3/market-quote/ltp        last-traded-price quotes
- GET /v3/historical-candle/...   previous-session and intraday index candles

Behaviour rules implemented here:
- Access tokens are used in the Authorization header only; they never appear
  in exception messages or logs.
- Bounded exponential backoff retries for rate limits (429/UDAPI10005) and
  transient server faults (5xx); no retry loop can run unbounded.
- Invalid/expired credentials (401/403, UDAPI100016, UDAPI100050) fail fast
  as UpstoxAuthError.
- All HTTP/transport failures surface as typed exceptions; callers never see
  raw crashes.
"""

from __future__ import annotations

import re
import time
import typing
from urllib.parse import quote

import requests

API_BASE_URL = "https://api.upstox.com"

AUTH_ERROR_CODES = {"UDAPI100016", "UDAPI100050", "UDAPI100067"}
STATIC_IP_ERROR_CODES = {"UDAPI1221"}

# Status 0 = the request never completed (network error); retried like a 5xx.
RETRYABLE_STATUS_CODES = {0, 429, 500, 502, 503, 504}

Requester = typing.Callable[[str, str, typing.Optional[dict]], typing.Tuple[int, typing.Any]]


class UpstoxAuthError(Exception):
    """Access token is missing, invalid, expired or lacks permissions."""


class UpstoxRateLimitError(Exception):
    """Rate limit exhausted after bounded retries."""


class UpstoxApiError(Exception):
    """Non-retryable API failure with status and application error code."""

    def __init__(self, status_code: int, error_code: typing.Optional[str], message: str):
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(
            f"Upstox API failure (status={status_code}, code={error_code}): {message}"
        )


def _candle_rows(data: typing.Any) -> list[list]:
    """Validate a candle payload: {"candles": [[ts, o, h, l, c, volume, oi], ...]}."""
    rows = data.get("candles") if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, list) or len(row) < 5 for row in rows
    ):
        raise UpstoxApiError(200, None, "candle payload was malformed")
    return typing.cast(list[list], rows)


def _extract_error(body: typing.Any) -> tuple[typing.Optional[str], str]:
    """Best-effort extraction of Upstox application error metadata."""
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            first = errors[0]
            code = first.get("errorCode")
            message = first.get("message") or first.get("description") or "unknown error"
            return str(code) if code is not None else None, str(message)
        if body.get("message"):
            return None, str(body["message"])
    return None, "unexpected or malformed response payload"


class _RequestsTransport:
    """Default HTTP transport backed by requests with a bearer session."""

    def __init__(self, access_token: str, timeout: float):
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {access_token}",
            }
        )
        self._timeout = timeout

    def __call__(
        self, method: str, url: str, params: typing.Optional[dict]
    ) -> tuple[int, typing.Any]:
        try:
            response = self._session.get(url, params=params, timeout=self._timeout)
        except requests.exceptions.RequestException as exc:
            # Network failures become a status-0 result so callers retry or
            # raise a typed error. Only the exception class is reported: its
            # text can contain request details.
            return 0, {
                "status": "error",
                "message": f"network error ({type(exc).__name__})",
            }
        try:
            body = response.json()
        except ValueError:
            body = {"status": "error", "message": "non-JSON response"}
        return response.status_code, body


class UpstoxClient:
    """Thin, typed wrapper around the Upstox REST endpoints we use.

    The transport is injectable so tests can exercise authentication,
    rate-limit and malformed-response behaviour without network access.
    """

    def __init__(
        self,
        access_token: str,
        requester: typing.Optional[Requester] = None,
        timeout: float = 10.0,
        max_attempts: int = 3,
        backoff_base_seconds: float = 0.5,
        sleep: typing.Callable[[float], None] = time.sleep,
    ):
        if not access_token:
            raise UpstoxAuthError("Upstox access token is empty")
        self._requester = requester or _RequestsTransport(access_token, timeout)
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        self._sleep = sleep

    # ------------------------------------------------------------------
    # Low-level request pipeline
    # ------------------------------------------------------------------
    def _request(
        self, path: str, params: typing.Optional[dict], version: str = "v2"
    ) -> typing.Any:
        url = f"{API_BASE_URL}/{version}{path}"
        last_status: int | None = None
        last_body: typing.Any = None

        for attempt in range(1, self._max_attempts + 1):
            status, body = self._requester("GET", url, params)
            last_status, last_body = status, body

            if status in (401, 403):
                code, message = _extract_error(body)
                if code in STATIC_IP_ERROR_CODES or (
                    isinstance(body, dict) and "static IP" in str(body)
                ):
                    raise UpstoxAuthError(
                        "Upstox rejected the request because this machine's public IP "
                        "is not registered on the Upstox app (UDAPI1221). Add the "
                        "current public IP as the app's primary/secondary static IP "
                        "in the Upstox developer dashboard, then regenerate the "
                        "access token (IP changes invalidate existing tokens)."
                    )
                raise UpstoxAuthError(
                    f"Upstox rejected the access token (status={status}, "
                    f"code={code}): {message}. Renew the token and update .env."
                )
            if isinstance(body, dict):
                codes = {code for code in _error_codes(body)}
                if codes & AUTH_ERROR_CODES:
                    code, message = _extract_error(body)
                    raise UpstoxAuthError(
                        f"Upstox rejected the access token (code={code}): {message}. "
                        "Renew the token and update .env."
                    )

            if 200 <= status < 300:
                if isinstance(body, dict) and "data" in body:
                    return body["data"]
                return body

            if status in RETRYABLE_STATUS_CODES and attempt < self._max_attempts:
                self._sleep(self._backoff_base * (2 ** (attempt - 1)))
                continue

            code, message = _extract_error(body)
            if status == 429:
                raise UpstoxRateLimitError(
                    f"Upstox rate limit exceeded after {attempt} attempts: {message}"
                )
            raise UpstoxApiError(status, code, message)

        code, message = _extract_error(last_body)
        raise UpstoxApiError(last_status or 0, code, message)

    # ------------------------------------------------------------------
    # Endpoint wrappers
    # ------------------------------------------------------------------
    def get_profile(self) -> dict:
        """Return account profile data; used as the authentication check."""
        data = self._request("/user/profile", None)
        if not isinstance(data, dict):
            raise UpstoxApiError(200, None, "profile payload was not an object")
        return data

    def search_instruments(
        self,
        query: str,
        exchanges: str | None = None,
        segments: str | None = None,
        instrument_types: str | None = None,
        expiry: str | None = None,
        atm_offset: int | None = None,
        page_number: int = 1,
        records: int = 30,
    ) -> list[dict]:
        """One page of instrument-search results (max 30 records/page)."""
        params: dict[str, typing.Any] = {
            "query": query,
            "page_number": page_number,
            "records": records,
        }
        for key, value in (
            ("exchanges", exchanges),
            ("segments", segments),
            ("instrument_types", instrument_types),
            ("expiry", expiry),
        ):
            if value is not None:
                params[key] = value
        if atm_offset is not None:
            params["atm_offset"] = atm_offset
        data = self._request("/instruments/search", params)
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise UpstoxApiError(200, None, "instrument search payload was malformed")
        return typing.cast(list[dict], data)

    def iter_search(self, query: str, **filters: typing.Any) -> typing.Iterator[dict]:
        """Yield search rows across pages until a short page is returned."""
        records = 30
        page = 1
        while True:
            rows = self.search_instruments(query=query, records=records, page_number=page, **filters)
            yield from rows
            if len(rows) < records:
                return
            page += 1

    def get_option_contracts(
        self, underlying_key: str, expiry_date: str | None = None
    ) -> list[dict]:
        """Option contracts (CE/PE) for an underlying, optionally per expiry."""
        params: dict[str, typing.Any] = {"instrument_key": underlying_key}
        if expiry_date is not None:
            params["expiry_date"] = expiry_date
        data = self._request("/option/contract", params)
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise UpstoxApiError(200, None, "option contract payload was malformed")
        return typing.cast(list[dict], data)

    def get_exchange_status(self, exchange: str) -> dict:
        """Market status for an exchange code such as NFO or NSE."""
        if not re.fullmatch(r"[A-Z_]{2,12}", exchange or ""):
            raise ValueError(f"invalid exchange code {exchange!r}")
        data = self._request(f"/market/status/{exchange}", None)
        if not isinstance(data, dict) or not isinstance(data.get("status"), str):
            raise UpstoxApiError(200, None, "exchange status payload was malformed")
        return data

    def get_ltp(self, instrument_keys: list[str]) -> dict:
        """Last-traded-price quotes keyed by instrument key."""
        if not instrument_keys:
            return {}
        params = {"instrument_key": ",".join(instrument_keys)}
        data = self._request("/market-quote/ltp", params, version="v3")
        if not isinstance(data, dict):
            raise UpstoxApiError(200, None, "LTP quote payload was malformed")
        return data

    def get_historical_candles(
        self,
        instrument_key: str,
        interval_minutes: int,
        to_date: str,
        from_date: str,
    ) -> list[list]:
        """Completed-session candles (v3 historical API), newest first.

        Dates are YYYY-MM-DD, `to_date` inclusive. For intervals up to 15
        minutes Upstox allows at most one month per request.
        """
        path = (
            f"/historical-candle/{quote(instrument_key, safe='')}"
            f"/minutes/{int(interval_minutes)}/{to_date}/{from_date}"
        )
        return _candle_rows(self._request(path, None, version="v3"))

    def get_intraday_candles(
        self, instrument_key: str, interval_minutes: int
    ) -> list[list]:
        """Candles for the current trading day (v3 intraday API), newest first."""
        path = (
            f"/historical-candle/intraday/{quote(instrument_key, safe='')}"
            f"/minutes/{int(interval_minutes)}"
        )
        return _candle_rows(self._request(path, None, version="v3"))

    def authorize_market_data_feed(self) -> str:
        """Return a single-use authorized WebSocket URL for the v3 feed."""
        data = self._request("/feed/market-data-feed/authorize", None, version="v3")
        if not isinstance(data, dict):
            raise UpstoxApiError(
                200, None, "feed authorize payload was not an object"
            )
        uri = data.get("authorized_redirect_uri")
        if not isinstance(uri, str) or not uri.startswith("wss://"):
            raise UpstoxApiError(
                200, None, "feed authorize payload missing authorized_redirect_uri"
            )
        return uri


def _error_codes(body: dict) -> typing.Iterator[str]:
    errors = body.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and item.get("errorCode") is not None:
                yield str(item["errorCode"])
