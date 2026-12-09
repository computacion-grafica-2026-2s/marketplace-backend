"""Oversized PDFs: the email carries a signed download link and the public endpoint serves the file."""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.signed_links import sign_pdf_download, verify_pdf_download
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue.policy import CLEANUP_TEMP_PDF
from app.modules.notifications import rendering
from app.modules.quotations.models import Quotation
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker
from tests.notifications.conftest import (
    Prepared,
    jobs_of_type,
    logs_of,
    quotation_row,
    tokens_of,
)
from tests.quotations.conftest import FakeClock

SECRET = "test-secret-not-for-production-use-only"
LINK = re.compile(
    r"http://localhost:3000(/api/v1/downloads/quotations/[0-9a-f-]{36}/pdf\?expires=\d+&signature=[a-f0-9]{64})"
)


@pytest.fixture
def small_settings(cad_settings: Settings) -> Settings:
    return cad_settings.model_copy(update={"EMAIL_MAX_ATTACHMENT_BYTES": 16})


@pytest.fixture
def large_worker(
    factory: sessionmaker[Session], small_settings: Settings, sender: FakeEmailSender, clock: FakeClock
) -> EmailWorker:
    return EmailWorker(
        factory, small_settings, sender, worker_id="email-big", clock=clock, jitter=lambda: 0.0
    )


def link_path(sender: FakeEmailSender) -> str:
    match = LINK.search(sender.sent[0].text_body)
    assert match is not None
    return match.group(1)


def not_found_body(response: Any) -> dict[str, Any]:
    assert response.status_code == 404
    body: dict[str, Any] = response.json()
    body["error"].pop("correlation_id", None)
    return body


# --------------------------------------------------------------------------- the email


def test_an_oversized_pdf_is_sent_as_a_download_link(
    session: Session,
    prepared: Prepared,
    large_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    assert len(prepared.pdf) > 16
    large_worker.run_once()
    (message,) = sender.sent
    assert message.attachments == ()
    assert "demasiado grande para adjuntarlo" in message.text_body and "Descargar el PDF" in message.html_body
    viewer = f"http://localhost:3000/quotations/{prepared.quotation_id}"
    assert viewer in message.text_body and f'href="{viewer}"' in message.html_body
    assert "Cómo ver el modelo 3D" in message.html_body and "Adobe Acrobat Reader" in message.text_body
    path = link_path(sender)
    expires = int(re.search(r"expires=(\d+)", path).group(1))  # type: ignore[union-attr]
    assert expires == int((clock() + timedelta(minutes=60)).timestamp())
    assert (
        f"funciona hasta el {rendering.format_moment(clock() + timedelta(minutes=60))}" in message.text_body
    )
    (log,) = logs_of(session, prepared.quotation_id)
    assert (log.status, log.delivery_mode) == ("ACCEPTED", "DOWNLOAD_LINK")
    assert quotation_row(session, prepared.quotation_id).status == "SENT"
    # The PDF must outlive the link: the cleanup job waits for the link to expire.
    (cleanup,) = jobs_of_type(session, prepared.quotation_id, CLEANUP_TEMP_PDF)
    assert cleanup.available_at == clock() + timedelta(minutes=60)
    assert (pdf_dir / prepared.ref).exists()


def test_the_cleanup_of_a_download_link_email_waits_for_the_link_to_expire(
    prepared: Prepared,
    large_worker: EmailWorker,
    worker: QuotationWorker,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    large_worker.run_once()
    assert worker.run_once() is False  # the cleanup job is not due
    assert (pdf_dir / prepared.ref).exists()
    clock.advance(minutes=61)
    assert worker.run_once() is True
    assert not (pdf_dir / prepared.ref).exists()


def test_a_small_pdf_at_the_limit_is_attached(
    prepared: Prepared,
    factory: sessionmaker[Session],
    cad_settings: Settings,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    exact = cad_settings.model_copy(update={"EMAIL_MAX_ATTACHMENT_BYTES": len(prepared.pdf)})
    EmailWorker(factory, exact, sender, clock=clock).run_once()
    assert len(sender.sent[0].attachments) == 1


# --------------------------------------------------------------------------- the endpoint


def test_a_valid_link_serves_the_pdf_without_any_auth_header(
    prepared: Prepared, large_worker: EmailWorker, sender: FakeEmailSender, client: TestClient
) -> None:
    large_worker.run_once()
    response = client.get(link_path(sender))
    assert response.status_code == 200
    assert response.content == prepared.pdf
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "attachment" in response.headers["content-disposition"]
    # a second download inside the lifetime works too (the link is time-limited, not single use)
    assert client.get(link_path(sender)).status_code == 200


def test_every_invalid_link_gives_the_same_404(
    session: Session,
    prepared: Prepared,
    large_worker: EmailWorker,
    sender: FakeEmailSender,
    client: TestClient,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    large_worker.run_once()
    path = link_path(sender)
    base, _, query = path.partition("?")
    params = dict(part.split("=") for part in query.split("&"))
    qid = prepared.quotation_id
    signature = params["signature"]
    expires = params["expires"]
    flipped = ("0" if signature[0] != "0" else "1") + signature[1:]
    unknown = uuid.uuid4()
    unknown_expires, unknown_signature = sign_pdf_download(SECRET, unknown, clock() + timedelta(minutes=5))
    other_expires, other_signature = sign_pdf_download(SECRET, qid, clock() + timedelta(minutes=5))
    wrong_secret = sign_pdf_download("another-secret", qid, clock() + timedelta(minutes=5))
    attempts = [
        base,  # no parameters
        f"{base}?expires={expires}",
        f"{base}?signature={signature}",
        f"{base}?expires={expires}&signature={flipped}",  # bad signature
        f"{base}?expires={int(expires) + 1}&signature={signature}",  # expiry changed
        f"{base}?expires={expires}&signature={signature.upper()}",
        f"{base}?expires={expires}&signature=abc",
        f"{base}?expires=abc&signature={signature}",
        f"{base}?expires=-1&signature={signature}",
        f"/api/v1/downloads/quotations/{unknown}/pdf?expires={unknown_expires}&signature={unknown_signature}",
        f"/api/v1/downloads/quotations/{unknown}/pdf?expires={expires}&signature={signature}",  # id swapped
        "/api/v1/downloads/quotations/not-a-uuid/pdf?expires=1&signature=" + "a" * 64,
        f"/api/v1/downloads/quotations/{qid}/pdf?expires={wrong_secret[0]}&signature={wrong_secret[1]}",
        f"{base}?expires={other_expires}&signature={other_signature}",
    ]
    bodies = []
    for attempt in attempts[:-1]:
        bodies.append(not_found_body(client.get(attempt)))
    assert all(body == bodies[0] for body in bodies)
    assert bodies[0]["error"]["code"] == "NOT_FOUND"

    # A freshly signed link (any expiry in the future) for the real quotation is as good as the emailed one.
    assert client.get(attempts[-1]).status_code == 200

    # Expired link
    clock.advance(minutes=61)
    assert not_found_body(client.get(path)) == bodies[0]

    # File gone
    clock.advance(minutes=-30)
    assert client.get(path).status_code == 200
    (pdf_dir / prepared.ref).unlink()
    assert not_found_body(client.get(path)) == bodies[0]


def test_a_quotation_that_is_not_waiting_for_or_past_sending_is_not_downloadable(
    session: Session,
    prepared: Prepared,
    large_worker: EmailWorker,
    sender: FakeEmailSender,
    client: TestClient,
) -> None:
    large_worker.run_once()
    path = link_path(sender)
    assert client.get(path).status_code == 200
    for status in ("FAILED", "EXPIRED", "ACCEPTED"):
        session.execute(update(Quotation).where(Quotation.id == prepared.quotation_id).values(status=status))
        session.commit()
        assert client.get(path).status_code == 404


def test_the_signature_never_reaches_the_application_log(
    prepared: Prepared,
    large_worker: EmailWorker,
    sender: FakeEmailSender,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    large_worker.run_once()
    path = link_path(sender)
    signature = path.rsplit("signature=", 1)[1]
    client.get(path)
    client.get(path.replace(signature, "0" * 64))
    everything = caplog.text + "".join(repr(record.__dict__) for record in caplog.records)
    assert signature not in everything and "0" * 64 not in everything
    assert "signature=" not in everything


def test_the_endpoint_never_uses_a_path_from_the_request(
    prepared: Prepared, large_worker: EmailWorker, sender: FakeEmailSender, client: TestClient, pdf_dir: Path
) -> None:
    large_worker.run_once()
    secret = pdf_dir.parent / "outside.pdf"
    secret.write_bytes(b"%PDF-1.4 outside")
    path = link_path(sender)
    for extra in ("&ref=../outside.pdf", "&file=../../outside.pdf", "&path=/etc/passwd"):
        response = client.get(path + extra)
        assert response.status_code == 200 and response.content == prepared.pdf


def test_a_download_link_survives_retries_with_one_live_token(
    session: Session,
    prepared: Prepared,
    large_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    sender.fail_next(1)
    large_worker.run_once()
    clock.advance(minutes=2)
    large_worker.run_once()
    assert len(sender.sent) == 1 and len(tokens_of(session, prepared.quotation_id)) == 2


# --------------------------------------------------------------------------- the signature helpers


def test_signature_helpers_check_the_id_the_expiry_and_the_secret() -> None:
    quotation_id = uuid.uuid4()
    now = FakeClock().now
    expires, signature = sign_pdf_download(SECRET, quotation_id, now + timedelta(minutes=5))
    assert verify_pdf_download(SECRET, quotation_id, str(expires), signature, now)
    assert not verify_pdf_download(SECRET, quotation_id, str(expires), signature, now + timedelta(minutes=5))
    assert not verify_pdf_download(SECRET, uuid.uuid4(), str(expires), signature, now)
    assert not verify_pdf_download("other", quotation_id, str(expires), signature, now)
    assert not verify_pdf_download(SECRET, quotation_id, str(expires + 1), signature, now)
    assert not verify_pdf_download(SECRET, quotation_id, "1e9", signature, now)
    assert not verify_pdf_download(SECRET, quotation_id, str(expires), "", now)
