"""ResendEmailSender against an in-process fake of the Resend API (httpx.MockTransport)."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr

from app.core.config import Settings
from app.infrastructure.email.base import Attachment, EmailMessage
from app.infrastructure.email.resend import ResendEmailSender, classify_status
from app.workers.email_worker import build_sender

API_KEY = "re_test_key_never_in_logs"
RECIPIENT = "customer@example.com"


class FakeResend:
    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond or (lambda _r: httpx.Response(200, json={"id": "49a3999c-0ce1-4ea6"}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    def body(self, index: int = 0) -> dict[str, Any]:
        data = json.loads(self.requests[index].content)
        assert isinstance(data, dict)
        return data


def sender_with(api: FakeResend | Callable[[httpx.Request], httpx.Response]) -> ResendEmailSender:
    return ResendEmailSender(
        api_key=API_KEY,
        from_address="Cotizaciones <quotes@example.test>",
        base_url="https://api.resend.test/",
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


def test_a_message_is_posted_with_both_bodies_the_attachment_and_the_bearer_key() -> None:
    api = FakeResend()
    result = sender_with(api).send(message(headers={"X-Quotation": "abcd1234"}))
    assert result.accepted
    assert result.provider_message_id == "49a3999c-0ce1-4ea6"
    request = api.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.resend.test/emails"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    body = api.body()
    assert body["from"] == "Cotizaciones <quotes@example.test>"
    assert body["to"] == [RECIPIENT]
    assert body["subject"] == "Tu cotización abcd1234"
    assert body["html"] == "<p>html body</p>"
    assert body["text"] == "plain text body"
    assert body["attachments"] == [
        {"filename": "quotation.pdf", "content": base64.b64encode(b"%PDF-1.4 fake").decode()}
    ]
    assert body["headers"] == {"X-Quotation": "abcd1234"}


def test_a_message_without_attachments_or_headers_sends_neither_key() -> None:
    api = FakeResend()
    assert sender_with(api).send(message(attachments=())).accepted
    assert "attachments" not in api.body()
    assert "headers" not in api.body()


def test_the_default_base_url_is_the_resend_api() -> None:
    api = FakeResend()
    sender = ResendEmailSender(
        api_key=API_KEY, from_address="quotes@example.test", transport=httpx.MockTransport(api)
    )
    assert sender.send(message()).accepted
    assert api.body()["from"] == "quotes@example.test"
    assert str(api.requests[0].url) == "https://api.resend.com/emails"


def test_an_accepted_response_without_json_still_counts_as_accepted() -> None:
    api = FakeResend(lambda _r: httpx.Response(200, content=b""))
    result = sender_with(api).send(message())
    assert result.accepted
    assert result.provider_message_id is None


@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (422, False),
        (429, True),
        (500, True),
        (503, True),
    ],
)
def test_http_errors_are_classified(status: int, retryable: bool) -> None:
    api = FakeResend(lambda _r: httpx.Response(status, json={"name": "x", "message": f"secret {RECIPIENT}"}))
    result = sender_with(api).send(message())
    assert not result.accepted
    assert result.retryable is retryable
    assert result.error == f"HTTP {status}"  # an unknown error name is not copied
    assert classify_status(status).retryable is retryable


def test_a_documented_error_name_is_added_but_the_message_never_is() -> None:
    api = FakeResend(
        lambda _r: httpx.Response(
            403, json={"statusCode": 403, "name": "validation_error", "message": f"only to {RECIPIENT}"}
        )
    )
    result = sender_with(api).send(message())
    assert (result.accepted, result.retryable) == (False, False)
    assert result.error == "HTTP 403 validation_error"
    assert RECIPIENT not in (result.error or "")


def test_the_daily_quota_is_retryable_and_says_so() -> None:
    api = FakeResend(
        lambda _r: httpx.Response(429, json={"name": "daily_quota_exceeded", "message": "slow down"})
    )
    result = sender_with(api).send(message())
    assert (result.accepted, result.retryable) == (False, True)
    assert result.error == "HTTP 429 daily_quota_exceeded"


def test_a_non_json_error_body_gives_only_the_status() -> None:
    api = FakeResend(lambda _r: httpx.Response(502, content=b"<html>Bad gateway</html>"))
    result = sender_with(api).send(message())
    assert (result.accepted, result.retryable, result.error) == (False, True, "HTTP 502")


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
    api = FakeResend()
    result = sender_with(api).send(message(to=address))
    assert (result.accepted, result.retryable) == (False, False)
    assert api.requests == []


def test_the_api_key_never_appears_in_results_logs_or_repr(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    api = FakeResend(
        lambda _r: httpx.Response(401, json={"name": "invalid_api_key", "message": f"bad {API_KEY}"})
    )
    sender = sender_with(api)
    result = sender.send(message())
    assert API_KEY not in repr(sender)
    assert API_KEY not in (result.error or "")
    for record in caplog.records:
        assert API_KEY not in record.getMessage()
        assert RECIPIENT not in record.getMessage()
        assert API_KEY not in json.dumps(record.__dict__, default=str)


def test_build_sender_builds_a_resend_sender_with_the_default_or_a_custom_url(settings: Settings) -> None:
    resend = settings.model_copy(update={"EMAIL_PROVIDER": "resend", "EMAIL_API_KEY": SecretStr(API_KEY)})
    built = build_sender(resend)
    assert isinstance(built, ResendEmailSender)
    assert repr(built) == "ResendEmailSender(url='https://api.resend.com/emails')"
    assert API_KEY not in repr(built)


def test_build_sender_uses_a_custom_api_base_url_and_keeps_each_provider_default(
    settings: Settings,
) -> None:
    custom = settings.model_copy(
        update={
            "EMAIL_PROVIDER": "resend",
            "EMAIL_API_KEY": SecretStr(API_KEY),
            "EMAIL_API_BASE_URL": AnyHttpUrl("https://resend.proxy.test/"),
        }
    )
    assert repr(build_sender(custom)) == "ResendEmailSender(url='https://resend.proxy.test/emails')"
    brevo = custom.model_copy(update={"EMAIL_PROVIDER": "brevo", "EMAIL_API_BASE_URL": None})
    assert repr(build_sender(brevo)) == "BrevoEmailSender(url='https://api.brevo.com/v3/smtp/email')"


def test_resend_needs_an_api_key(settings: Settings) -> None:
    values = settings.model_dump()
    values.update({"EMAIL_PROVIDER": "resend", "EMAIL_API_KEY": None})
    with pytest.raises(ValueError, match="EMAIL_API_KEY must be set when EMAIL_PROVIDER is resend"):
        Settings.model_validate(values)
