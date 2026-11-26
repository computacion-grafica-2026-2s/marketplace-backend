"""Fixtures and helpers of the email tests: a quotation driven to SENDING_EMAIL through the real CAD flow."""

from __future__ import annotations

import email
import re
import uuid
from dataclasses import dataclass
from email.message import Message
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.infrastructure.email.base import EmailMessage
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import SEND_QUOTATION_EMAIL
from app.modules.notifications.models import EmailLog
from app.modules.orders.models import ConfirmationToken
from app.modules.quotations.models import Quotation
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker

# The CAD tests build the whole chain (template database, clock, API client, quotation worker).
# Fixtures are re-exported by importing them here (pytest finds them in this module's namespace).
from tests.cad.conftest import (  # noqa: F401
    build_client,
    cad_job_of,
    cad_settings,
    claim,
    client,
    minimal_pdf,
    pdf_dir,
    post_result,
    reload_job,
    reload_quotation,
    result_document,
    worker,
    worker_headers,
)
from tests.quotations.conftest import (  # noqa: F401
    FakeClock,
    clock,
    db_url,
    engine,
    factory,
    make_user,
    new_quotation,
    session,
    template_db_url,
)

SessionFactory = sessionmaker[Session]


@dataclass
class Prepared:
    quotation_id: uuid.UUID
    job_id: uuid.UUID
    ref: str
    pdf: bytes


@pytest.fixture
def sender() -> FakeEmailSender:
    return FakeEmailSender()


@pytest.fixture
def email_worker(
    factory: SessionFactory, cad_settings: Settings, sender: FakeEmailSender, clock: FakeClock
) -> EmailWorker:
    return EmailWorker(factory, cad_settings, sender, worker_id="email-1", clock=clock, jitter=lambda: 0.0)


def prepare_email_job(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    pdf_dir: Path,
    *,
    pdf: bytes | None = None,
) -> Prepared:
    """A quotation in SENDING_EMAIL with its PDF on disk and its SEND_QUOTATION_EMAIL job (CAD flow)."""
    quotation = new_quotation(session, cad_settings, clock)
    assert worker.run_once() is True  # CALCULATE_QUOTATION
    claimed = claim(client, worker_headers)
    assert claimed.status_code == 200
    content = pdf if pdf is not None else minimal_pdf("quotation")
    job_id = claimed.json()["job_id"]
    response = post_result(client, worker_headers, job_id, result_document(job_id, content), content)
    assert response.status_code == 200, response.text
    session.rollback()
    email_job = session.scalars(
        select(Job).where(Job.quotation_id == quotation.id, Job.job_type == SEND_QUOTATION_EMAIL)
    ).one()
    ref = email_job.payload["temp_pdf_ref"]
    assert (pdf_dir / ref).read_bytes() == content
    return Prepared(quotation.id, email_job.id, ref, content)


@pytest.fixture
def prepared(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    pdf_dir: Path,
) -> Prepared:
    return prepare_email_job(client, session, cad_settings, clock, worker, worker_headers, pdf_dir)


# ------------------------------------------------------------------------------------------ readers


def tokens_of(session: Session, quotation_id: uuid.UUID) -> list[ConfirmationToken]:
    session.rollback()
    return list(
        session.scalars(
            select(ConfirmationToken)
            .where(ConfirmationToken.quotation_id == quotation_id)
            .order_by(ConfirmationToken.created_at, ConfirmationToken.id)
        )
    )


def live_tokens(session: Session, quotation_id: uuid.UUID) -> list[ConfirmationToken]:
    return [t for t in tokens_of(session, quotation_id) if t.revoked_at is None]


def logs_of(session: Session, quotation_id: uuid.UUID) -> list[EmailLog]:
    session.rollback()
    return list(
        session.scalars(
            select(EmailLog)
            .where(EmailLog.quotation_id == quotation_id)
            .order_by(EmailLog.created_at, EmailLog.attempt)
        )
    )


def jobs_of_type(session: Session, quotation_id: uuid.UUID, job_type: str) -> list[Job]:
    session.rollback()
    session.expire_all()
    return list(
        session.scalars(select(Job).where(Job.quotation_id == quotation_id, Job.job_type == job_type))
    )


def quotation_row(session: Session, quotation_id: uuid.UUID) -> Quotation:
    return reload_quotation(session, quotation_id)


_CONFIRM = re.compile(r"/confirm/([A-Za-z0-9_-]+)")


def token_in(message: EmailMessage) -> str:
    """The raw token from the plain-text body (and checked against the HTML body)."""
    text_match = _CONFIRM.search(message.text_body)
    html_match = _CONFIRM.search(message.html_body)
    assert text_match is not None and html_match is not None
    assert text_match.group(1) == html_match.group(1)
    return text_match.group(1)


def parse_mime(raw: bytes) -> Message:
    return email.message_from_bytes(raw)
