"""Telegram Bot API client (Phase 11) - transport only.

Sends plain-text messages with `sendMessage`. The HTTP call is injectable so
tests use a mocked Telegram API and never touch the network.

Safety rules:
- The bot token appears only inside the request URL. Error results never
  include exception text (which can contain that URL); they carry short,
  fixed descriptions plus Telegram's own `description` field.
- Telegram has no idempotency keys, so exactly-once delivery is impossible at
  this layer. Duplicate prevention is enforced by the dispatcher through the
  persisted delivery status (a DELIVERED row is never sent again).
  RESIDUAL RISK: if the process dies, or a read timeout occurs, after
  Telegram accepted a message but before the delivery was recorded, the same
  message may be sent once more. Every message carries its signal /
  opportunity ID so such a rare duplicate is recognisable.
- 429 responses are retryable and honour `retry_after`; 400/401/403/404 are
  permanent configuration errors (bad token, chat or request) and are not
  retried.
"""

from __future__ import annotations

import dataclasses
import typing

import requests

API_BASE = "https://api.telegram.org"
PERMANENT_STATUS_CODES = {400, 401, 403, 404}


@dataclasses.dataclass(frozen=True)
class SendResult:
    ok: bool
    message_id: int | None = None
    retryable: bool = True
    permanent: bool = False
    retry_after_seconds: float | None = None
    error: str | None = None


class TelegramClient:
    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout: float = 10.0,
        post: typing.Callable[..., typing.Any] | None = None,
    ):
        if not bot_token or not chat_id:
            raise ValueError("Telegram bot token and chat id are required")
        self._token = bot_token
        self._chat_id = chat_id
        self._timeout = timeout
        self._post = post or requests.post

    def __repr__(self) -> str:  # never expose the token or chat id
        return "TelegramClient(token=<redacted>, chat_id=<redacted>)"

    def send_message(self, text: str) -> SendResult:
        url = f"{API_BASE}/bot{self._token}/sendMessage"
        payload = {
            "chat_id": self._chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        try:
            response = self._post(url, json=payload, timeout=self._timeout)
        except requests.exceptions.Timeout:
            return SendResult(
                ok=False, retryable=True,
                error="request timed out (delivery unconfirmed)",
            )
        except requests.exceptions.ConnectionError:
            return SendResult(ok=False, retryable=True, error="connection error")
        except requests.exceptions.RequestException as exc:
            return SendResult(
                ok=False, retryable=True,
                error=f"request failed ({type(exc).__name__})",
            )

        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        status = int(getattr(response, "status_code", 0))
        description = str(body.get("description") or "").strip()

        if status == 200 and body.get("ok") is True:
            result = body.get("result") or {}
            message_id = result.get("message_id") if isinstance(result, dict) else None
            return SendResult(ok=True, message_id=message_id)
        if status == 429:
            parameters = body.get("parameters") or {}
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            return SendResult(
                ok=False, retryable=True,
                retry_after_seconds=float(retry_after) if retry_after else None,
                error=f"rate limited (HTTP 429){': ' + description if description else ''}",
            )
        if status in PERMANENT_STATUS_CODES:
            return SendResult(
                ok=False, retryable=False, permanent=True,
                error=f"permanent Telegram error HTTP {status}: "
                      f"{description or 'no description'}",
            )
        return SendResult(
            ok=False, retryable=True,
            error=f"Telegram error HTTP {status}"
                  f"{': ' + description if description else ''}",
        )
