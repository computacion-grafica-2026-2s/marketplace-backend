"""``EmailSender`` over the Resend HTTP API (``POST /emails``).

Used where outbound SMTP is blocked (Railway Free, Trial and Hobby plans): the message goes out over HTTPS
with an API key. Docs: https://resend.com/docs/api-reference/emails/send-email

Failure classification (the result's ``retryable`` flag), mirroring the SMTP and Brevo senders:

* retryable: timeouts, connection and TLS errors, HTTP 429 (rate limit or quota) and HTTP 5xx;
* permanent: every other HTTP 4xx (invalid parameter, unverified domain, a recipient other than the account
  owner while only the ``resend.dev`` test domain is available, bad or missing API key...), and a
  recipient address that is not a plausible single address (no request is made then).

``SendResult.error`` is a short fixed-shape text (``HTTP 403 validation_error``, ``timeout``...). When the
response body carries an error ``name`` it is added only if it is one of the fixed names in ``ERROR_NAMES``.
The response ``message``, the recipient, the message body and the API key never go into the result or into a
log line. The key is only sent in the ``Authorization`` request header.

A 429 ``daily_quota_exceeded`` (free plan: 100 emails a day) is retried like any 429, so the job backoff
may span the reset at 00:00 UTC. When the job attempts run out, the quotation fails with
``EMAIL_DELIVERY_FAILED``.
"""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

from app.infrastructure.email.base import EmailMessage, SendResult, accepted_result, failed_result
from app.infrastructure.email.smtp import is_plausible_address

logger = logging.getLogger("app.email.resend")

DEFAULT_BASE_URL = "https://api.resend.com"
SEND_PATH = "/emails"

# Error names documented by Resend (https://resend.com/docs/api-reference/errors). Only these fixed
# strings are copied from a response body into ``SendResult.error``.
ERROR_NAMES = frozenset(
    {
        "validation_error",
        "missing_api_key",
        "invalid_api_key",
        "restricted_api_key",
        "invalid_from_address",
        "invalid_access",
        "invalid_parameter",
        "invalid_attachment",
        "missing_required_field",
        "not_found",
        "daily_quota_exceeded",
        "monthly_quota_exceeded",
        "rate_limit_exceeded",
        "application_error",
        "service_unavailable",
    }
)


def classify_status(status_code: int, error_name: str | None = None) -> SendResult:
    retryable = status_code == 429 or 500 <= status_code <= 599
    text = f"HTTP {status_code}"
    if error_name in ERROR_NAMES:
        text = f"{text} {error_name}"
    return failed_result(text, retryable=retryable)


def classify_exception(exc: BaseException) -> SendResult:
    """Map an exception raised while calling the API to a safe ``SendResult`` (never the exception text)."""
    if isinstance(exc, httpx.TimeoutException):
        return failed_result("timeout", retryable=True)
    if isinstance(exc, httpx.TransportError):  # connect errors, TLS errors, protocol errors
        return failed_result("connection error", retryable=True)
    return failed_result(f"unexpected error {type(exc).__name__}", retryable=True)


class ResendEmailSender:
    def __init__(
        self,
        *,
        api_key: str,
        from_address: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._from = from_address
        self._url = base_url.rstrip("/") + SEND_PATH
        self._timeout = timeout_seconds
        self._transport = transport  # tests inject httpx.MockTransport

    def __repr__(self) -> str:  # no credentials, ever
        return f"ResendEmailSender(url={self._url!r})"

    def payload(self, message: EmailMessage) -> dict[str, Any]:
        body: dict[str, Any] = {
            "from": self._from,  # "Display name <address>" or a bare address, both accepted by Resend
            "to": [message.to],
            "subject": message.subject,
            "html": message.html_body,
            "text": message.text_body,
        }
        if message.attachments:
            body["attachments"] = [
                {"filename": a.filename, "content": base64.b64encode(a.content).decode("ascii")}
                for a in message.attachments
            ]
        if message.headers:
            body["headers"] = dict(message.headers)
        return body

    def send(self, message: EmailMessage) -> SendResult:
        if not is_plausible_address(message.to):
            return failed_result("invalid recipient address", retryable=False)
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(self._url, json=self.payload(message), headers=headers)
        except Exception as exc:
            result = classify_exception(exc)
            logger.warning(
                "resend send failed",
                extra={"error_class": type(exc).__name__, "retryable": result.retryable},
            )
            return result
        if not response.is_success:
            result = classify_status(response.status_code, _error_name(response))
            logger.warning(
                "resend send rejected",
                extra={"status_code": response.status_code, "retryable": result.retryable},
            )
            return result
        return accepted_result(_message_id(response))


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _error_name(response: httpx.Response) -> str | None:
    data = _json_object(response)
    name = None if data is None else data.get("name")
    return name if isinstance(name, str) else None


def _message_id(response: httpx.Response) -> str | None:
    data = _json_object(response)
    value = None if data is None else data.get("id")
    return value if isinstance(value, str) else None


__all__ = ["DEFAULT_BASE_URL", "ResendEmailSender", "classify_exception", "classify_status"]
