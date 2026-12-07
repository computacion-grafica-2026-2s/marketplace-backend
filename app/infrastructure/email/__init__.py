"""EmailSender interface and implementations (SMTP, Brevo and Resend HTTP APIs, in-memory fake)."""

from app.infrastructure.email.base import Attachment, EmailMessage, EmailSender, SendResult
from app.infrastructure.email.brevo import BrevoEmailSender
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.email.resend import ResendEmailSender
from app.infrastructure.email.smtp import SmtpEmailSender

__all__ = [
    "Attachment",
    "BrevoEmailSender",
    "EmailMessage",
    "EmailSender",
    "FakeEmailSender",
    "ResendEmailSender",
    "SendResult",
    "SmtpEmailSender",
]
