"""EmailSender interface and implementations (SMTP, Brevo HTTP API, in-memory fake)."""

from app.infrastructure.email.base import Attachment, EmailMessage, EmailSender, SendResult
from app.infrastructure.email.brevo import BrevoEmailSender
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.email.smtp import SmtpEmailSender

__all__ = [
    "Attachment",
    "BrevoEmailSender",
    "EmailMessage",
    "EmailSender",
    "FakeEmailSender",
    "SendResult",
    "SmtpEmailSender",
]
