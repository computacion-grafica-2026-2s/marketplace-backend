"""SMTP ``EmailSender`` built on the standard library (``smtplib``, called from the synchronous worker).

One conversation per message: connect, EHLO, optional STARTTLS, optional login, send, quit.

Failure classification (the result's ``retryable`` flag):

* retryable: timeouts, connection errors (refused, reset, DNS, TLS handshake), a server that disconnects,
  SMTP 4xx replies (also when every recipient was deferred with 4xx), an SMTP extension the server does
  not offer (STARTTLS or AUTH: a configuration problem that an operator can fix while the job retries),
  and any other SMTP error that carries no 5xx code;
* permanent: SMTP 5xx replies (rejected sender, rejected recipient, rejected data, failed login), and a
  recipient address that is not a plausible single address (no connection is made then).

``SendResult.error`` is a short fixed-shape text (``SMTP 550``, ``timeout``, ``connection error``...).
The server's reply text, the recipient, the body and the credentials never go into it, into an exception
message or into a log line. The password is only handed to ``smtplib.login``.
"""

from __future__ import annotations

import logging
import re
import smtplib
import ssl
from email.message import EmailMessage as MimeMessage
from email.utils import formatdate, make_msgid, parseaddr

from app.infrastructure.email.base import EmailMessage, SendResult, accepted_result, failed_result

logger = logging.getLogger("app.email.smtp")

_ADDRESS = re.compile(r"^[^@\s<>,;:\"\\\x00-\x1f\x7f]{1,64}@[^@\s<>,;:\"\\\x00-\x1f\x7f]{1,255}$")
MAX_ADDRESS_LENGTH = 320


def is_plausible_address(address: str) -> bool:
    return len(address) <= MAX_ADDRESS_LENGTH and _ADDRESS.fullmatch(address) is not None


def _code_result(code: int) -> SendResult:
    return failed_result(f"SMTP {code}", retryable=not 500 <= code <= 599)


def classify_exception(exc: BaseException) -> SendResult:
    """Map an exception raised while talking SMTP to a safe ``SendResult`` (never the exception text)."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [reply[0] for reply in exc.recipients.values()]
        if codes and all(400 <= code <= 499 for code in codes):
            return failed_result(f"SMTP {codes[0]} recipient deferred", retryable=True)
        permanent = next((code for code in codes if code >= 500), None)
        return failed_result(f"SMTP {permanent or 550} recipient refused", retryable=False)
    if isinstance(exc, smtplib.SMTPSenderRefused | smtplib.SMTPDataError | smtplib.SMTPHeloError):
        return _code_result(exc.smtp_code)
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return _code_result(exc.smtp_code)
    if isinstance(exc, smtplib.SMTPConnectError):
        return _code_result(exc.smtp_code)
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        if isinstance(exc.__context__, TimeoutError):  # smtplib wraps a read timeout in this error
            return failed_result("timeout", retryable=True)
        return failed_result("server disconnected", retryable=True)
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return failed_result("SMTP extension not supported by the server", retryable=True)
    if isinstance(exc, smtplib.SMTPResponseException):
        return _code_result(exc.smtp_code)
    if isinstance(exc, smtplib.SMTPException):
        return failed_result("SMTP error", retryable=True)
    if isinstance(exc, TimeoutError):  # socket.timeout is TimeoutError
        return failed_result("timeout", retryable=True)
    if isinstance(exc, ssl.SSLError):
        return failed_result("TLS error", retryable=True)
    if isinstance(exc, OSError):  # connection refused or reset, DNS failure, unreachable network
        return failed_result("connection error", retryable=True)
    return failed_result(f"unexpected error {type(exc).__name__}", retryable=True)


class SmtpEmailSender:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        from_address: str,
        username: str | None = None,
        password: str | None = None,
        use_starttls: bool = False,
        timeout_seconds: float = 30.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._from = from_address
        self._username = username
        self._password = password
        self._use_starttls = use_starttls
        self._timeout = timeout_seconds
        self._ssl_context = ssl_context

    def __repr__(self) -> str:  # no credentials, ever
        return f"SmtpEmailSender(host={self._host!r}, port={self._port})"

    # ------------------------------------------------------------------ building
    def _build(self, message: EmailMessage) -> tuple[MimeMessage, str]:
        envelope_from = parseaddr(self._from)[1] or self._from
        mime = MimeMessage()
        mime["From"] = self._from
        mime["To"] = message.to
        mime["Subject"] = message.subject
        mime["Date"] = formatdate(localtime=False, usegmt=True)
        domain = envelope_from.rpartition("@")[2] or None
        message_id = make_msgid(domain=domain)
        mime["Message-ID"] = message_id
        for name, value in message.headers.items():
            mime[name] = value
        mime.set_content(message.text_body)
        mime.add_alternative(message.html_body, subtype="html")
        for attachment in message.attachments:
            maintype, _, subtype = attachment.mime_type.partition("/")
            mime.add_attachment(
                attachment.content,
                maintype=maintype or "application",
                subtype=subtype or "octet-stream",
                filename=attachment.filename,
            )
        return mime, envelope_from

    # ------------------------------------------------------------------ sending
    def send(self, message: EmailMessage) -> SendResult:
        if not is_plausible_address(message.to):
            return failed_result("invalid recipient address", retryable=False)
        try:
            mime, envelope_from = self._build(message)
        except (ValueError, TypeError):
            return failed_result("message could not be built", retryable=False)
        message_id = str(mime["Message-ID"])
        try:
            self._deliver(mime, envelope_from, message.to)
        except Exception as exc:
            result = classify_exception(exc)
            logger.warning(
                "smtp send failed",
                extra={"error_class": type(exc).__name__, "retryable": result.retryable},
            )
            return result
        return accepted_result(message_id)

    def _deliver(self, mime: MimeMessage, envelope_from: str, recipient: str) -> None:
        with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as server:
            server.ehlo()
            if self._use_starttls:
                server.starttls(context=self._ssl_context or ssl.create_default_context())
                server.ehlo()
            if self._username:
                server.login(self._username, self._password or "")
            refused = server.send_message(mime, from_addr=envelope_from, to_addrs=[recipient])
            if refused:  # defensive: send_message raises when all recipients are refused
                raise smtplib.SMTPRecipientsRefused(refused)


__all__ = ["SmtpEmailSender", "classify_exception", "is_plausible_address"]
