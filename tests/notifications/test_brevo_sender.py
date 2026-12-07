"""BrevoEmailSender against an in-process fake of the Brevo API (httpx.MockTransport)."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.infrastructure.email.base import Attachment, EmailMessage
from app.infrastructure.email.brevo import BrevoEmailSender, classify_status
from app.infrastructure.email.smtp import SmtpEmailSender
from app.workers.email_worker import build_sender

API_KEY = "xkeysib-test-key-never-in-logs"
RECIPIENT = "customer@example.com"


class FakeBrevo:
    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond or (lambda _r: httpx.Response(201, json={"messageId": "<abc@smtp-relay>"}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    def body(self, index: int = 0) -> dict[str, Any]:
        data = json.loads(self.requests[index].content)
        assert isinstance(data, dict)
        return data


def sender_with(api: FakeBrevo | Callable[[httpx.Request], httpx.Response]) -> BrevoEmailSender:
    return BrevoEmailSender(
        api_key=API_KEY,
        from_address="Marketplace <quotes@example.test>",
        base_url="https://api.brevo.test/v3/",
        timeout_seconds=5,
        transport=httpx.MockTransport(api),
    )


def message(**overrides: Any) -> EmailMessage:
    values: dict[str, Any] = {
        "to": RECIPIENT,
        "subject": "Tu cotización abcd1234",
        "text_body": "plain text body",
        "html_body": "<p>html body</p>",
        "attachments": (Attachment("quotation.pdf", b"%PDF-1.4 fake", "application/pdf"),),
    }
    values.update(overrides)
    return EmailMessage(**values)


def test_a_message_is_posted_with_both_bodies_the_attachment_and_the_key_header() -> None:
    api = FakeBrevo()
    result = sender_with(api).send(message(headers={"X-Quotation": "abcd1234"}))

    assert result.accepted
    assert result.provider_message_id == "<abc@smtp-relay>"
    request = api.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.brevo.test/v3/smtp/email"
    assert request.headers["api-key"] == API_KEY
    body = api.body()
    assert body["sender"] == {"email": "quotes@example.test", "name": "Marketplace"}
    assert body["to"] == [{"email": RECIPIENT}]
    assert body["subject"] == "Tu cotización abcd1234"
    assert body["htmlContent"] == "<p>html body</p>"
    assert body["textContent"] == "plain text body"
    assert body["attachment"] == [
        {"name": "quotation.pdf", "content": base64.b64encode(b"%PDF-1.4 fake").decode()}
    ]
    assert body["headers"] == {"X-Quotation": "abcd1234"}


def test_a_message_without_attachments_sends_no_attachment_key() -> None:
    api = FakeBrevo()
    assert sender_with(api).send(message(attachments=())).accepted
    assert "attachment" not in api.body()
    assert "headers" not in api.body()


def test_a_bare_from_address_has_no_display_name() -> None:
    api = FakeBrevo()
    sender = BrevoEmailSender(
        api_key=API_KEY, from_address="quotes@example.test", transport=httpx.MockTransport(api)
    )
    assert sender.send(message()).accepted
    assert api.body()["sender"] == {"email": "quotes@example.test"}
    assert str(api.requests[0].url) == "https://api.brevo.com/v3/smtp/email"


def test_message_ids_list_is_used_when_message_id_is_absent() -> None:
    api = FakeBrevo(lambda _r: httpx.Response(201, json={"messageIds": ["<one@x>", "<two@x>"]}))
    assert sender_with(api).send(message()).provider_message_id == "<one@x>"


def test_an_accepted_response_without_json_still_counts_as_accepted() -> None:
    api = FakeBrevo(lambda _r: httpx.Response(202, content=b""))
    result = sender_with(api).send(message())
    assert result.accepted
    assert result.provider_message_id is None


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(400, False), (401, False), (403, False), (404, False), (429, True), (500, True), (503, True)],
)
def test_http_errors_are_classified(status: int, retryable: bool) -> None:
    api = FakeBrevo(lambda _r: httpx.Response(status, json={"code": "x", "message": f"secret {RECIPIENT}"}))
    result = sender_with(api).send(message())
    assert not result.accepted
    assert result.retryable is retryable
    assert result.error == f"HTTP {status}"
    assert classify_status(status).retryable is retryable


def test_a_timeout_is_retryable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    result = sender_with(boom).send(message())
    assert (result.accepted, result.retryable, result.error) == (False, True, "timeout")


def test_a_connection_error_is_retryable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name resolution failed", request=request)

    result = sender_with(boom).send(message())
    assert (result.accepted, result.retryable, result.error) == (False, True, "connection error")


@pytest.mark.parametrize("address", ["", "no-at-sign", "a@b, c@d", "x <y@z>", "a@b\r\nBcc: c@d"])
def test_an_implausible_recipient_fails_permanently_without_a_request(address: str) -> None:
    api = FakeBrevo()
    result = sender_with(api).send(message(to=address))
    assert (result.accepted, result.retryable) == (False, False)
    assert api.requests == []


def test_the_api_key_never_appears_in_results_logs_or_repr(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    api = FakeBrevo(lambda _r: httpx.Response(401, json={"message": f"Key not found {API_KEY}"}))
    sender = sender_with(api)
    result = sender.send(message())
    assert API_KEY not in repr(sender)
    assert API_KEY not in (result.error or "")
    for record in caplog.records:
        assert API_KEY not in record.getMessage()
        assert RECIPIENT not in record.getMessage()
        assert API_KEY not in json.dumps(record.__dict__, default=str)


def test_build_sender_follows_email_provider(settings: Settings) -> None:
    assert isinstance(build_sender(settings), SmtpEmailSender)
    brevo = settings.model_copy(update={"EMAIL_PROVIDER": "brevo", "EMAIL_API_KEY": SecretStr(API_KEY)})
    built = build_sender(brevo)
    assert isinstance(built, BrevoEmailSender)
    assert API_KEY not in repr(built)
