"""SmtpEmailSender against local fake SMTP servers (aiosmtpd and raw sockets)."""

from __future__ import annotations

import email
import email.policy
import smtplib
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from email.message import EmailMessage as MimeMessage
from pathlib import Path
from typing import Any

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword, Session

from app.infrastructure.email.base import Attachment, EmailMessage
from app.infrastructure.email.smtp import SmtpEmailSender, classify_exception, is_plausible_address

PASSWORD = "p4ssw0rd-never-in-logs"
USERNAME = "mailer-user"
RECIPIENT = "customer@example.com"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Recorder:
    """aiosmtpd handler: records messages, can answer RCPT or DATA with a scripted reply."""

    def __init__(self) -> None:
        self.envelopes: list[Envelope] = []
        self.rcpt_reply: str | None = None
        self.data_reply: str | None = None

    async def handle_RCPT(
        self, server: SMTP, session: Session, envelope: Envelope, address: str, options: Any
    ) -> str:
        if self.rcpt_reply is not None:
            return self.rcpt_reply
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:
        if self.data_reply is not None:
            return self.data_reply
        self.envelopes.append(envelope)
        return "250 Message accepted for delivery"


class Server:
    def __init__(self, recorder: Recorder, port: int) -> None:
        self.recorder = recorder
        self.port = port


@pytest.fixture
def smtp_server() -> Iterator[Server]:
    recorder = Recorder()
    port = free_port()
    controller = Controller(recorder, hostname="127.0.0.1", port=port)
    controller.start()
    try:
        yield Server(recorder, port)
    finally:
        controller.stop()


def sender_for(port: int, **kwargs: Any) -> SmtpEmailSender:
    return SmtpEmailSender(
        host="127.0.0.1", port=port, from_address="Quotes <quotes@example.test>", timeout_seconds=5, **kwargs
    )


def raw_content(envelope: Envelope) -> bytes:
    assert isinstance(envelope.content, bytes)
    return envelope.content


def message(**overrides: Any) -> EmailMessage:
    values: dict[str, Any] = {
        "to": RECIPIENT,
        "subject": "Your quotation abcd1234 for Interior study",
        "text_body": "plain text body",
        "html_body": "<p>html body</p>",
        "attachments": (Attachment("quotation.pdf", b"%PDF-1.4 fake", "application/pdf"),),
    }
    values.update(overrides)
    return EmailMessage(**values)


# --------------------------------------------------------------------------- success


def test_a_message_is_delivered_with_both_bodies_and_the_attachment(smtp_server: Server) -> None:
    result = sender_for(smtp_server.port).send(message())
    assert result.accepted is True and result.error is None
    assert result.provider_message_id is not None and result.provider_message_id.startswith("<")
    (envelope,) = smtp_server.recorder.envelopes
    assert envelope.mail_from == "quotes@example.test" and envelope.rcpt_tos == [RECIPIENT]
    parsed = email.message_from_bytes(raw_content(envelope), policy=email.policy.default)
    assert isinstance(parsed, MimeMessage)
    assert parsed["Subject"] == "Your quotation abcd1234 for Interior study"
    assert parsed["From"] == "Quotes <quotes@example.test>" and parsed["To"] == RECIPIENT
    assert parsed["Message-ID"] == result.provider_message_id
    assert parsed.get_body(preferencelist=("plain",)).get_content().strip() == "plain text body"  # type: ignore[union-attr]
    assert "html body" in parsed.get_body(preferencelist=("html",)).get_content()  # type: ignore[union-attr]
    (attachment,) = list(parsed.iter_attachments())
    assert attachment.get_filename() == "quotation.pdf"
    assert attachment.get_content_type() == "application/pdf"
    assert attachment.get_content() == b"%PDF-1.4 fake"


def test_a_message_without_attachment_is_delivered(smtp_server: Server) -> None:
    assert sender_for(smtp_server.port).send(message(attachments=())).accepted is True


# --------------------------------------------------------------------------- failure classification


@pytest.mark.parametrize(
    ("reply", "retryable"),
    [("451 Try later", True), ("421 Shutting down", True), ("554 Rejected", False), ("550 No", False)],
)
def test_data_replies_are_classified_by_their_code(smtp_server: Server, reply: str, retryable: bool) -> None:
    smtp_server.recorder.data_reply = reply
    result = sender_for(smtp_server.port).send(message())
    assert result.accepted is False and result.retryable is retryable
    assert result.error == f"SMTP {reply[:3]}"  # the server's text is not copied
    assert smtp_server.recorder.envelopes == []


def test_a_deferred_recipient_4xx_is_retryable(smtp_server: Server) -> None:
    smtp_server.recorder.rcpt_reply = "450 Greylisted"
    result = sender_for(smtp_server.port).send(message())
    assert (result.accepted, result.retryable) == (False, True)
    assert result.error is not None and "450" in result.error and RECIPIENT not in result.error


def test_a_refused_recipient_5xx_is_permanent(smtp_server: Server) -> None:
    smtp_server.recorder.rcpt_reply = "550 No such user"
    result = sender_for(smtp_server.port).send(message())
    assert (result.accepted, result.retryable) == (False, False)
    assert result.error is not None and "550" in result.error and RECIPIENT not in result.error


def test_connection_refused_is_retryable() -> None:
    result = sender_for(free_port()).send(message())
    assert (result.accepted, result.retryable, result.error) == (False, True, "connection error")


def test_a_silent_server_times_out_and_is_retryable() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        sender = SmtpEmailSender(
            host="127.0.0.1", port=port, from_address="q@example.test", timeout_seconds=0.3
        )
        result = sender.send(message())
    assert (result.accepted, result.retryable, result.error) == (False, True, "timeout")


def test_a_server_that_hangs_up_is_retryable() -> None:
    stop = threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])

        def serve() -> None:
            connection, _ = listener.accept()
            connection.sendall(b"220 hello\r\n")
            connection.recv(100)  # the EHLO
            connection.close()
            stop.set()

        thread = threading.Thread(target=serve)
        thread.start()
        result = sender_for(port).send(message())
        thread.join(timeout=5)
    assert (result.accepted, result.retryable, result.error) == (False, True, "server disconnected")


def test_a_5xx_greeting_is_permanent() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])

        def serve() -> None:
            connection, _ = listener.accept()
            connection.sendall(b"554 no service\r\n")
            connection.close()

        thread = threading.Thread(target=serve)
        thread.start()
        result = sender_for(port).send(message())
        thread.join(timeout=5)
    assert (result.accepted, result.retryable, result.error) == (False, False, "SMTP 554")


@pytest.mark.parametrize(
    "address",
    [
        "",
        "not-an-address",
        "a@b@c",
        "a b@example.com",
        "a@example.com\r\nBcc: x@example.com",
        "<a@example.com>",
        "a@",
        "@b.com",
        "a@b.com,c@d.com",
    ],
)
def test_an_invalid_recipient_is_permanent_and_never_connects(address: str) -> None:
    result = sender_for(free_port()).send(
        message(to=address)
    )  # nothing listens: a connection would be retryable
    assert (result.accepted, result.retryable, result.error) == (False, False, "invalid recipient address")


def test_a_plausible_address_is_accepted() -> None:
    assert is_plausible_address("first.last+tag@sub.example.com")
    assert not is_plausible_address("x" * 400 + "@example.com")


def test_a_header_value_that_cannot_be_built_is_permanent() -> None:
    result = sender_for(free_port()).send(message(headers={"X-Bad": "a\r\nInjected: yes"}))
    assert (result.accepted, result.retryable, result.error) == (False, False, "message could not be built")


def test_exception_classification() -> None:
    assert classify_exception(smtplib.SMTPServerDisconnected()).retryable
    assert classify_exception(TimeoutError()).retryable
    assert classify_exception(ConnectionResetError()).retryable
    assert classify_exception(socket.gaierror()).retryable
    assert classify_exception(ssl.SSLError()).error == "TLS error"
    assert classify_exception(smtplib.SMTPNotSupportedError("x")).retryable
    assert classify_exception(smtplib.SMTPException("x")).retryable
    assert classify_exception(smtplib.SMTPDataError(452, b"full")).retryable
    assert not classify_exception(smtplib.SMTPDataError(552, b"too big")).retryable
    assert not classify_exception(smtplib.SMTPSenderRefused(553, b"no", "a@b.c")).retryable
    assert classify_exception(smtplib.SMTPSenderRefused(451, b"later", "a@b.c")).retryable
    assert not classify_exception(smtplib.SMTPAuthenticationError(535, b"bad")).retryable
    assert classify_exception(smtplib.SMTPAuthenticationError(454, b"later")).retryable
    mixed = smtplib.SMTPRecipientsRefused({"a@b.c": (450, b"x"), "d@e.f": (550, b"y")})
    assert not classify_exception(mixed).retryable  # one permanent refusal makes the message permanent
    assert classify_exception(RuntimeError("boom")).error == "unexpected error RuntimeError"


# --------------------------------------------------------------------------- STARTTLS and login


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    directory = tmp_path_factory.mktemp("tls")
    key, cert = directory / "key.pem", directory / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    return cert, key


@pytest.fixture
def secure_server(certificate: tuple[Path, Path]) -> Iterator[Server]:
    cert, key = certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    recorder = Recorder()
    logins: list[str] = []

    def authenticate(
        server: SMTP, session: Session, envelope: Envelope, mechanism: str, data: Any
    ) -> AuthResult:
        assert isinstance(data, LoginPassword)
        logins.append(data.login.decode())
        ok = data.login == USERNAME.encode() and data.password == PASSWORD.encode()
        return AuthResult(success=ok, handled=False if ok else False)

    port = free_port()
    controller = Controller(
        recorder,
        hostname="127.0.0.1",
        port=port,
        tls_context=context,
        require_starttls=True,
        authenticator=authenticate,
        auth_required=True,
        auth_require_tls=True,
    )
    controller.start()
    try:
        yield Server(recorder, port)
    finally:
        controller.stop()


def trusting(certificate: tuple[Path, Path]) -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_verify_locations(str(certificate[0]))
    return context


def test_starttls_and_login_deliver_the_message(
    secure_server: Server, certificate: tuple[Path, Path]
) -> None:
    sender = sender_for(
        secure_server.port,
        use_starttls=True,
        username=USERNAME,
        password=PASSWORD,
        ssl_context=trusting(certificate),
    )
    result = sender.send(message())
    assert result.accepted is True, result.error
    assert len(secure_server.recorder.envelopes) == 1


def test_a_wrong_password_is_a_permanent_failure_that_never_shows_the_password(
    secure_server: Server, certificate: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    sender = sender_for(
        secure_server.port,
        use_starttls=True,
        username=USERNAME,
        password="wrong-" + PASSWORD,
        ssl_context=trusting(certificate),
    )
    result = sender.send(message())
    assert (result.accepted, result.retryable) == (False, False)
    assert result.error == "SMTP 535"
    everything = caplog.text + "".join(repr(record.__dict__) for record in caplog.records)
    for secret in (PASSWORD, "wrong-" + PASSWORD, USERNAME, RECIPIENT):
        assert secret not in everything and secret not in (result.error or "")
        assert secret not in repr(sender)
    assert secure_server.recorder.envelopes == []


def test_a_certificate_the_client_does_not_trust_is_a_retryable_tls_error(secure_server: Server) -> None:
    sender = sender_for(secure_server.port, use_starttls=True, username=USERNAME, password=PASSWORD)
    result = sender.send(message())  # default context: the self-signed certificate is rejected
    assert (result.accepted, result.retryable, result.error) == (False, True, "TLS error")


def test_starttls_requested_but_not_offered_is_retryable(smtp_server: Server) -> None:
    result = sender_for(smtp_server.port, use_starttls=True).send(message())
    assert (result.accepted, result.retryable) == (False, True)


def test_login_is_not_attempted_without_a_username(smtp_server: Server) -> None:
    # The plain server offers no AUTH: a login attempt would fail. Success proves none was made.
    assert sender_for(smtp_server.port, password="ignored-without-username").send(message()).accepted is True


def test_login_with_a_server_that_offers_no_auth_is_retryable(smtp_server: Server) -> None:
    result = sender_for(smtp_server.port, username=USERNAME, password=PASSWORD).send(message())
    assert (result.accepted, result.retryable) == (False, True)
