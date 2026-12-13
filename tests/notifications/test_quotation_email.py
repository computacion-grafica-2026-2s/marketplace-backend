"""SEND_QUOTATION_EMAIL: the handler end to end with the fake sender."""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CLEANUP_TEMP_PDF, SEND_QUOTATION_EMAIL, WORKER_BACKEND
from app.modules.notifications import quotation_email, rendering
from app.modules.quotations.models import Quotation
from app.workers.email_worker import EmailWorker
from tests.cad.conftest import reload_job
from tests.notifications.conftest import (
    Prepared,
    jobs_of_type,
    live_tokens,
    logs_of,
    quotation_row,
    token_in,
    tokens_of,
)
from tests.quotations.conftest import FakeClock


def claimed_email_job(session: Session, prepared: Prepared) -> jq.ClaimedJob:
    job = reload_job(session, prepared.job_id)
    return replace(jq.to_claimed(job), attempts=max(1, job.attempts))


# --------------------------------------------------------------------------- happy path


def test_happy_path_sends_one_email_with_the_pdf_and_a_matching_token(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    assert email_worker.run_once() is True

    assert len(sender.sent) == 1
    message = sender.sent[0]
    quotation = quotation_row(session, prepared.quotation_id)
    assert message.subject.startswith(f"Tu cotización {str(prepared.quotation_id)[:8]}: ")
    assert len(message.attachments) == 1
    assert message.attachments[0].content == prepared.pdf
    assert message.attachments[0].mime_type == "application/pdf"

    # The link carries a token whose SHA-256 is the ONLY live row, and nothing else is stored.
    raw = token_in(message)
    assert len(raw) >= 43  # 32 random bytes, URL-safe
    (live,) = live_tokens(session, prepared.quotation_id)
    assert bytes(live.token_hash) == hashlib.sha256(raw.encode()).digest()
    assert raw.encode() not in bytes(live.token_hash)
    assert live.expires_at == quotation.expires_at
    assert live.used_at is None
    assert f"http://localhost:3000/confirm/{raw}" in message.text_body
    assert f'href="http://localhost:3000/confirm/{raw}"' in message.html_body
    viewer = f"http://localhost:3000/quotations/{prepared.quotation_id}"
    assert viewer in message.text_body and f'href="{viewer}"' in message.html_body
    assert raw not in viewer  # the viewer link never carries the confirmation token
    assert "Cómo ver el modelo 3D" in message.html_body and "Adobe Acrobat Reader" in message.text_body
    assert len(tokens_of(session, prepared.quotation_id)) == 1

    # email_logs, quotation and the cleanup job
    (log,) = logs_of(session, prepared.quotation_id)
    assert (log.status, log.message_type, log.delivery_mode, log.attempt) == (
        "ACCEPTED",
        "QUOTATION",
        "ATTACHMENT",
        1,
    )
    assert log.recipient == message.to and log.provider_message_id and log.accepted_at == clock()
    assert (quotation.status, quotation.sent_at, quotation.failure_reason) == ("SENT", clock(), None)
    job = reload_job(session, prepared.job_id)
    assert job.status == "SUCCEEDED" and job.result == {"outcome": "SENT", "delivery_mode": "ATTACHMENT"}
    (cleanup,) = jobs_of_type(session, prepared.quotation_id, CLEANUP_TEMP_PDF)
    assert cleanup.payload == {"temp_pdf_ref": prepared.ref}
    assert cleanup.idempotency_key == f"cleanup:{prepared.quotation_id}:1"
    assert cleanup.worker_type == WORKER_BACKEND and cleanup.status == "PENDING"
    assert (pdf_dir / prepared.ref).exists()  # the cleanup job deletes it, not the email handler


def test_the_email_content_comes_from_the_snapshot(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    email_worker.run_once()
    message = sender.sent[0]
    quotation = quotation_row(session, prepared.quotation_id)
    body = message.text_body
    assert f"Total: {rendering.money_es(quotation.total_price)} USD" in body
    assert "Producto: " in body and "Ancho de la mesa" in body  # display name of the parameter definition
    assert "1200" in body and "roble" in body.lower()  # ENUM shown by its label (oak -> Roble)
    assert "Fecha estimada de entrega:" in body
    assert "no es un compromiso de la transportadora" in body
    assert re.search(r"Válida hasta el \d{1,2} de [a-z]+ de \d{4}, \d{2}:\d{2} \(hora de Colombia\)", body)
    for key, label in rendering.STAGE_LABELS:
        if getattr(quotation, key):  # stages that take time are listed
            assert label in body and label in message.html_body
    assert "Materiales" in body  # price breakdown lines of the pricing snapshot
    assert "plano técnico de tu modelo va adjunto" in body
    assert message.attachments[0].filename == f"plano-{str(prepared.quotation_id)[:8]}.pdf"


def test_running_the_handler_twice_sends_one_email(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    job = claimed_email_job(session, prepared)
    first = quotation_email.send_quotation_email(email_worker.deps, job)
    second = quotation_email.send_quotation_email(email_worker.deps, job)
    assert first["outcome"] == "SENT"
    assert second == {"outcome": "ALREADY_DONE", "status": "SENT"}
    assert len(sender.sent) == 1 and len(sender.attempts) == 1
    assert len(tokens_of(session, prepared.quotation_id)) == 1
    assert len(live_tokens(session, prepared.quotation_id)) == 1
    assert len(logs_of(session, prepared.quotation_id)) == 1
    assert len(jobs_of_type(session, prepared.quotation_id, CLEANUP_TEMP_PDF)) == 1


def test_a_crash_after_the_provider_accepted_does_not_send_again(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    """ACCEPTED was recorded but the quotation is still SENDING_EMAIL (the process died in between)."""
    email_worker.run_once()
    session.execute(
        update(Quotation)
        .where(Quotation.id == prepared.quotation_id)
        .values(status="SENDING_EMAIL", sent_at=None)
    )
    session.commit()
    rerun = quotation_email.send_quotation_email(email_worker.deps, claimed_email_job(session, prepared))
    assert rerun == {"outcome": "SENT_AFTER_EARLIER_ACCEPTANCE"}
    assert len(sender.attempts) == 1
    assert quotation_row(session, prepared.quotation_id).status == "SENT"
    assert len(tokens_of(session, prepared.quotation_id)) == 1  # no new token without a new email
    assert len(jobs_of_type(session, prepared.quotation_id, CLEANUP_TEMP_PDF)) == 1


def test_other_final_statuses_send_nothing(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    for status in ("ACCEPTED", "FAILED"):
        session.execute(update(Quotation).where(Quotation.id == prepared.quotation_id).values(status=status))
        session.commit()
        result = quotation_email.send_quotation_email(email_worker.deps, claimed_email_job(session, prepared))
        assert result == {"outcome": "ALREADY_DONE", "status": status}
    assert sender.attempts == [] and tokens_of(session, prepared.quotation_id) == []


# --------------------------------------------------------------------------- retries and failures


def test_a_retryable_failure_keeps_the_pdf_and_exactly_one_live_token(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    sender.fail_next(2, retryable=True, error="SMTP 421")

    assert email_worker.run_once() is True
    job = reload_job(session, prepared.job_id)
    assert (job.status, job.attempts, job.last_error) == ("PENDING", 1, "retryable: SMTP 421")
    assert job.available_at == clock() + timedelta(minutes=1)  # policy: 1 minute base, no jitter in tests
    assert quotation_row(session, prepared.quotation_id).status == "SENDING_EMAIL"
    assert (pdf_dir / prepared.ref).exists()
    assert sender.sent == [] and len(tokens_of(session, prepared.quotation_id)) == 1
    assert len(live_tokens(session, prepared.quotation_id)) == 1
    assert email_worker.run_once() is False  # not due yet

    clock.advance(minutes=1, seconds=1)
    assert email_worker.run_once() is True
    job = reload_job(session, prepared.job_id)
    assert (job.status, job.attempts) == ("PENDING", 2)
    assert job.available_at == clock() + timedelta(minutes=2)  # doubled
    assert len(tokens_of(session, prepared.quotation_id)) == 2
    assert len(live_tokens(session, prepared.quotation_id)) == 1  # the first attempt's token is revoked
    assert sum(t.revoked_at is not None for t in tokens_of(session, prepared.quotation_id)) == 1

    clock.advance(minutes=2, seconds=1)
    assert email_worker.run_once() is True
    assert reload_job(session, prepared.job_id).status == "SUCCEEDED"
    assert len(sender.sent) == 1 and len(sender.attempts) == 3  # no duplicate email
    tokens = tokens_of(session, prepared.quotation_id)
    assert len(tokens) == 3 and len(live_tokens(session, prepared.quotation_id)) == 1
    (live,) = live_tokens(session, prepared.quotation_id)
    assert bytes(live.token_hash) == hashlib.sha256(token_in(sender.sent[0]).encode()).digest()
    # The links of the failed attempts were never delivered and their tokens are revoked.
    assert [log.status for log in logs_of(session, prepared.quotation_id)] == ["FAILED", "FAILED", "ACCEPTED"]
    assert [log.attempt for log in logs_of(session, prepared.quotation_id)] == [1, 2, 3]
    assert logs_of(session, prepared.quotation_id)[0].error_details == "SMTP 421"
    assert quotation_row(session, prepared.quotation_id).status == "SENT"


def test_a_permanent_failure_fails_the_quotation_without_retry(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    pdf_dir: Path,
) -> None:
    sender.fail_next(1, retryable=False, error="SMTP 550 recipient refused")
    assert email_worker.run_once() is True
    job = reload_job(session, prepared.job_id)
    quotation = quotation_row(session, prepared.quotation_id)
    assert job.status == "FAILED" and job.attempts == 1
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "EMAIL_DELIVERY_FAILED")
    assert quotation.completed_at is not None and quotation.sent_at is None
    assert (pdf_dir / prepared.ref).exists()  # kept for the retention sweep
    assert jobs_of_type(session, prepared.quotation_id, CLEANUP_TEMP_PDF) == []
    (log,) = logs_of(session, prepared.quotation_id)
    assert (log.status, log.error_details) == ("FAILED", "SMTP 550 recipient refused")
    assert "recipient refused" in (job.last_error or "") and "@" not in (job.last_error or "")
    assert email_worker.run_once() is False


def test_exhausted_retries_end_dead_and_fail_the_quotation(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    sender.fail_always(retryable=True, error="timeout")
    for _attempt in range(6):  # SEND_QUOTATION_EMAIL: 6 attempts
        clock.advance(hours=2)
        assert email_worker.run_once() is True
    job = reload_job(session, prepared.job_id)
    quotation = quotation_row(session, prepared.quotation_id)
    assert (job.status, job.attempts) == ("DEAD", 6)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "EMAIL_DELIVERY_FAILED")
    assert (pdf_dir / prepared.ref).exists()
    assert sender.sent == [] and len(sender.attempts) == 6
    assert len(tokens_of(session, prepared.quotation_id)) == 6
    assert len(live_tokens(session, prepared.quotation_id)) == 1
    assert [log.status for log in logs_of(session, prepared.quotation_id)] == ["FAILED"] * 6
    clock.advance(hours=2)
    assert email_worker.run_once() is False


def test_a_job_recovered_after_the_lock_timeout_and_out_of_attempts_fails_the_quotation(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    clock: FakeClock,
    factory: Session,
) -> None:
    session.execute(update(Job).where(Job.id == prepared.job_id).values(attempts=5))
    session.commit()
    claimed = jq.claim_next(
        factory,  # type: ignore[arg-type]
        worker_type=WORKER_BACKEND,
        job_types=[SEND_QUOTATION_EMAIL],
        worker_id="crashed",
        now=clock(),
    )
    assert claimed is not None and claimed.attempts == 6
    clock.advance(seconds=email_worker.settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    outcome = email_worker.recover()
    assert outcome.dead == (prepared.job_id,)
    quotation = quotation_row(session, prepared.quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "EMAIL_DELIVERY_FAILED")


# --------------------------------------------------------------------------- the PDF


def test_a_missing_pdf_fails_the_quotation_with_email_pdf_missing(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    pdf_dir: Path,
) -> None:
    (pdf_dir / prepared.ref).unlink()
    assert email_worker.run_once() is True
    job = reload_job(session, prepared.job_id)
    quotation = quotation_row(session, prepared.quotation_id)
    assert job.status == "FAILED" and job.attempts == 1  # not retried
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "EMAIL_PDF_MISSING")
    assert sender.attempts == [] and tokens_of(session, prepared.quotation_id) == []


def test_a_checksum_mismatch_fails_the_quotation(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    pdf_dir: Path,
) -> None:
    session.execute(
        update(Job)
        .where(Job.id == prepared.job_id)
        .values(payload={**reload_job(session, prepared.job_id).payload, "pdf_sha256": "0" * 64})
    )
    session.commit()
    email_worker.run_once()
    assert quotation_row(session, prepared.quotation_id).failure_reason == "EMAIL_PDF_MISSING"
    assert sender.attempts == []


def test_a_matching_checksum_is_accepted(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    payload = {
        **reload_job(session, prepared.job_id).payload,
        "pdf_sha256": hashlib.sha256(prepared.pdf).hexdigest(),
    }
    session.execute(update(Job).where(Job.id == prepared.job_id).values(payload=payload))
    session.commit()
    email_worker.run_once()
    assert len(sender.sent) == 1


def test_a_path_like_temp_pdf_ref_is_rejected_and_never_read(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    pdf_dir: Path,
) -> None:
    secret = pdf_dir.parent / "outside.pdf"
    secret.write_bytes(b"%PDF-1.4 outside")
    for bad in (
        "../outside.pdf",
        "/etc/passwd",
        f"{pdf_dir.parent}/outside.pdf",
        "a.pdf",
        "A" * 32 + ".pdf",
        "",
    ):
        payload = {**reload_job(session, prepared.job_id).payload, "temp_pdf_ref": bad}
        session.execute(
            update(Job).where(Job.id == prepared.job_id).values(payload=payload, status="PENDING", attempts=0)
        )
        session.execute(
            update(Quotation)
            .where(Quotation.id == prepared.quotation_id)
            .values(status="SENDING_EMAIL", failure_reason=None, completed_at=None)
        )
        session.commit()
        assert email_worker.run_once() is True
        assert quotation_row(session, prepared.quotation_id).failure_reason == "EMAIL_PDF_MISSING"
        assert reload_job(session, prepared.job_id).status == "FAILED"
    assert sender.attempts == []
    assert secret.exists()


# --------------------------------------------------------------------------- expiry


def test_an_expired_quotation_sends_nothing_and_becomes_expired(
    session: Session,
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
    pdf_dir: Path,
) -> None:
    clock.advance(days=8)  # validity is 7 days
    assert email_worker.run_once() is True
    quotation = quotation_row(session, prepared.quotation_id)
    job = reload_job(session, prepared.job_id)
    assert (quotation.status, quotation.failure_reason) == ("EXPIRED", None)
    assert quotation.completed_at == clock()
    assert (job.status, job.result) == ("SUCCEEDED", {"outcome": "EXPIRED"})
    assert sender.attempts == [] and tokens_of(session, prepared.quotation_id) == []
    assert not (pdf_dir / prepared.ref).exists()


def test_a_quotation_that_expires_exactly_now_is_expired(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender, clock: FakeClock
) -> None:
    clock.now = quotation_row(session, prepared.quotation_id).expires_at
    email_worker.run_once()
    assert quotation_row(session, prepared.quotation_id).status == "EXPIRED" and sender.attempts == []


def test_a_job_for_a_quotation_in_another_status_is_a_non_retryable_error(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    session.execute(
        update(Quotation).where(Quotation.id == prepared.quotation_id).values(status="GENERATING_PDF")
    )
    session.commit()
    email_worker.run_once()
    job = reload_job(session, prepared.job_id)
    assert job.status == "FAILED" and "not waiting" in (job.last_error or "")
    assert quotation_row(session, prepared.quotation_id).status == "GENERATING_PDF"  # left alone
    assert sender.attempts == []


def test_only_status_and_completion_columns_of_the_quotation_change(
    session: Session, prepared: Prepared, email_worker: EmailWorker
) -> None:
    before = quotation_row(session, prepared.quotation_id)
    snapshot = (
        before.configuration,
        before.pricing_snapshot,
        before.total_price,
        before.estimated_delivery_date,
    )
    email_worker.run_once()
    after = quotation_row(session, prepared.quotation_id)
    assert (
        after.configuration,
        after.pricing_snapshot,
        after.total_price,
        after.estimated_delivery_date,
    ) == snapshot


def test_the_email_job_row_is_the_only_job_of_its_type(session: Session, prepared: Prepared) -> None:
    jobs = session.scalars(select(Job).where(Job.job_type == SEND_QUOTATION_EMAIL)).all()
    assert len(jobs) == 1 and jobs[0].id == prepared.job_id


def test_cad_settings_fixture_has_default_email_limits(cad_settings: Settings) -> None:
    assert cad_settings.EMAIL_MAX_ATTACHMENT_BYTES == 10_485_760
    assert cad_settings.DOWNLOAD_LINK_TTL_MINUTES == 60 and cad_settings.EMAIL_TIMEOUT_SECONDS == 30
