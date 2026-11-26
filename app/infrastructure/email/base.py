"""The email sending contract (docs/phase3/03-cad-and-email-contracts.md, section 4; ADR-002).

Business code builds an ``EmailMessage`` and calls ``EmailSender.send``. The sender never raises for a
delivery problem: it returns a ``SendResult`` that says whether the provider accepted the message and,
when not, whether trying again can help (``retryable``). ``error`` is safe text (no address, no
credential, no body).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    mime_type: str = "application/pdf"


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    text_body: str
    html_body: str
    attachments: tuple[Attachment, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SendResult:
    accepted: bool
    provider_message_id: str | None = None
    retryable: bool = False  # only meaningful when not accepted
    error: str | None = None  # safe text only


class EmailSender(Protocol):
    def send(self, message: EmailMessage) -> SendResult: ...


def accepted_result(provider_message_id: str | None) -> SendResult:
    return SendResult(accepted=True, provider_message_id=provider_message_id)


def failed_result(error: str, *, retryable: bool) -> SendResult:
    return SendResult(accepted=False, retryable=retryable, error=error)
