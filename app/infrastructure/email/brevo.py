"""``EmailSender`` over the Brevo transactional email HTTP API (``POST /v3/smtp/email``).

Used where outbound SMTP is blocked or unwanted (for example on PaaS hosts): the message goes out over
HTTPS with an API key. Docs: https://developers.brevo.com/reference/sendtransacemail

Failure classification (the result's ``retryable`` flag), mirroring the SMTP sender:

* retryable: timeouts, connection and TLS errors, HTTP 429 (rate limit) and HTTP 5xx;
* permanent: every other HTTP 4xx (invalid parameter, rejected sender, bad or missing API key...), and a
  recipient address that is not a plausible single address (no request is made then).

``SendResult.error`` is a short fixed-shape text (``HTTP 401``, ``timeout``, ``connection error``...). The
response body, the recipient, the message body and the API key never go into it or into a log line. The key
is only sent in the ``api-key`` request header.
"""

from __future__ import annotations

import base64
import logging
from email.utils import parseaddr
from typing import Any

import httpx

from app.infrastructure.email.base import EmailMessage, SendResult, accepted_result, failed_result
from app.infrastructure.email.smtp import is_plausible_address

logger = logging.getLogger("app.email.brevo")

DEFAULT_BASE_URL = "https://api.brevo.com/v3"
SEND_PATH = "/smtp/email"
# Brevo caps a display name at 70 characters.
MAX_NAME_LENGTH = 70


def classify_status(status_code: int) -> SendResult:
    retryable = status_code == 429 or 500 <= status_code <= 599
    return failed_result(f"HTTP {status_code}", retryable=retryable)


def classify_exception(exc: BaseException) -> SendResult:
    """Map an exception raised while calling the API to a safe ``SendResult`` (never the exception text)."""
    if isinstance(exc, httpx.TimeoutException):
        return failed_result("timeout", retryable=True)
    if isinstance(exc, httpx.TransportError):  # connect errors, TLS errors, protocol errors
        return failed_result("connection error", retryable=True)
    return failed_result(f"unexpected error {type(exc).__name__}", retryable=True)


def _sender(from_address: str) -> dict[str, str]:
    name, address = parseaddr(from_address)
    sender = {"email": address or from_address}
    if name:
        sender["name"] = name[:MAX_NAME_LENGTH]
    return sender


class BrevoEmailSender:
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
        return f"BrevoEmailSender(url={self._url!r})"

    def payload(self, message: EmailMessage) -> dict[str, Any]:
        body: dict[str, Any] = {
            "sender": _sender(self._from),
            "to": [{"email": message.to}],
            "subject": message.subject,
            "htmlContent": message.html_body,
            "textContent": message.text_body,
        }
        if message.attachments:
            body["attachment"] = [
                {"name": a.filename, "content": base64.b64encode(a.content).decode("ascii")}
                for a in message.attachments
            ]
        if message.headers:
            body["headers"] = dict(message.headers)
        return body

    def send(self, message: EmailMessage) -> SendResult:
        if not is_plausible_address(message.to):
            return failed_result("invalid recipient address", retryable=False)
        headers = {"api-key": self._api_key, "accept": "application/json"}
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(self._url, json=self.payload(message), headers=headers)
        except Exception as exc:
            result = classify_exception(exc)
            logger.warning(
                "brevo send failed",
                extra={"error_class": type(exc).__name__, "retryable": result.retryable},
            )
            return result
        if not response.is_success:
            result = classify_status(response.status_code)
            logger.warning(
                "brevo send rejected",
                extra={"status_code": response.status_code, "retryable": result.retryable},
            )
            return result
        return accepted_result(_message_id(response))


def _message_id(response: httpx.Response) -> str | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if isinstance(data, dict):
        value = data.get("messageId")
        if isinstance(value, str):
            return value
        ids = data.get("messageIds")
        if isinstance(ids, list) and ids and isinstance(ids[0], str):
            return ids[0]
    return None


__all__ = ["DEFAULT_BASE_URL", "BrevoEmailSender", "classify_exception", "classify_status"]
