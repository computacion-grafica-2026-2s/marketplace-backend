"""CAD coordination use cases: claim, heartbeat and result (docs/phase3/03-cad-and-email-contracts.md).

Order of the claim (decision): the job claim and the quotation transition ``GENERATING_CAD`` to
``GENERATING_PDF`` happen in ONE database transaction (``claim_in_session``). If anything fails, both
roll back: the job stays ``PENDING`` and no worker holds a job whose quotation did not move. The
transition is idempotent: a job that was requeued (retryable failure, lock timeout) finds its quotation
already in ``GENERATING_PDF`` and carries on.

Result of a worker:

* Success: the PDF is verified (size limit, declared size, SHA-256, ``%PDF-`` magic) and written to the
  temporary directory under a random name BEFORE the database transaction. In one transaction the job
  becomes ``SUCCEEDED``, the quotation moves to ``SENDING_EMAIL`` and the ``SEND_QUOTATION_EMAIL`` job is
  queued. If that transaction fails or does not apply, the file is deleted again.
* Failure: ``mark_failed`` of the job queue (backoff for retryable errors). A job that becomes final fails
  its quotation with a stable code (``CAD_<category>`` or ``CAD_GENERATION_FAILED``). The text of
  ``error.message`` goes to the job's ``last_error`` only, never to the quotation.
* Repeats: the same result for a finished job is accepted again without work; another result is a
  conflict (409 ``CAD_RESULT_CONFLICT``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, BinaryIO

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import (
    GENERATE_CAD_PDF,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
    WORKER_CAD,
)
from app.infrastructure.job_queue.queue import (
    STATUS_DEAD,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_PROCESSING,
    STATUS_SUCCEEDED,
    ClaimedJob,
    FinalHook,
    JobFinalState,
    LockExtension,
)
from app.infrastructure.pdf_store.base import TempPdfStore
from app.infrastructure.pdf_store.errors import PdfStoreError
from app.modules.cad import contract
from app.modules.cad.errors import (
    CadJobNotClaimedError,
    CadJobNotFoundError,
    CadLockNotHeldError,
    CadPdfInvalidError,
    CadPdfTooLargeError,
    CadQuotationStateError,
    CadResultConflictError,
    CadResultInvalidError,
)
from app.modules.quotations import state_machine as sm
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation

logger = logging.getLogger("app.cad")

REASON_PAYLOAD_INVALID = "CAD_PAYLOAD_INVALID"
REASON_GENERATION_FAILED = "CAD_GENERATION_FAILED"
MAX_JOBS_PER_CLAIM = 20  # jobs that turn out to be unusable are failed and the next one is tried
PDF_MAGIC = b"%PDF-"
_RUN_PATTERN = re.compile(r":([0-9]+)$")


# ------------------------------------------------------------------------------------- quotation helpers


def _lock_quotation(session: Session, quotation_id: uuid.UUID | None) -> Quotation | None:
    if quotation_id is None:
        return None
    return session.execute(
        select(Quotation).where(Quotation.id == quotation_id).with_for_update()
    ).scalar_one_or_none()


def _fail_quotation(quotation: Quotation, reason: str, now: datetime) -> None:
    """``FAILED`` with a stable code. Only a quotation that waits for CAD output changes."""
    if quotation.status in (sm.GENERATING_CAD, sm.GENERATING_PDF):
        sm.transition(quotation, sm.FAILED)
        quotation.failure_reason = reason
        quotation.completed_at = now


def final_hook(ctx: WorkflowContext, reason: str, result: dict[str, Any] | None = None) -> FinalHook:
    """Hook for the queue: the CAD job is final (FAILED or DEAD), so the quotation fails too."""

    def hook(session: Session, job: ClaimedJob) -> None:
        if result is not None:
            row = session.get(Job, job.id)
            if row is not None:
                row.result = result
        quotation = _lock_quotation(session, job.quotation_id)
        if quotation is not None:
            _fail_quotation(quotation, reason, ctx.clock())

    return hook


def fail_after_dead_job(ctx: WorkflowContext) -> FinalHook:
    """Hook for ``recover_stuck``: a CAD job out of attempts fails its quotation with a generic code."""
    return final_hook(ctx, REASON_GENERATION_FAILED)


# ------------------------------------------------------------------------------------------------ claim


def claim_job(ctx: WorkflowContext, worker_id: str, supported_versions: list[str]) -> dict[str, Any] | None:
    """Claim the next compatible CAD job and return its payload, or ``None``."""
    majors = sorted({str(contract.contract_major(version)) for version in supported_versions})
    compatible = func.split_part(Job.payload["contract_version"].astext, ".", 1).in_(majors)
    for _ in range(MAX_JOBS_PER_CLAIM):
        now = ctx.clock()
        with ctx.factory() as session, session.begin():
            claimed = job_queue.claim_in_session(
                session,
                worker_type=WORKER_CAD,
                job_types=(GENERATE_CAD_PDF,),
                worker_id=worker_id,
                now=now,
                extra_conditions=(compatible,),
            )
            if claimed is None:
                break
            payload = _prepare_claim(session, claimed, now)
        if payload is not None:
            logger.info(
                "cad job claimed",
                extra={"job_id": str(claimed.id), "quotation_id": str(claimed.quotation_id)},
            )
            return payload
    _warn_when_only_incompatible_jobs_wait(ctx, supported_versions)
    return None


def _prepare_claim(session: Session, claimed: ClaimedJob, now: datetime) -> dict[str, Any] | None:
    """Inside the claim transaction: validate the payload and move the quotation. ``None`` = job failed."""
    quotation = _lock_quotation(session, claimed.quotation_id)
    if quotation is None:
        job_queue.fail_in_session(session, claimed.id, "the job has no quotation", now)
        return None
    if not _payload_is_valid(claimed):
        job_queue.fail_in_session(session, claimed.id, REASON_PAYLOAD_INVALID, now)
        _fail_quotation(quotation, REASON_PAYLOAD_INVALID, now)
        logger.error(
            "cad job payload is invalid", extra={"job_id": str(claimed.id), "quotation_id": str(quotation.id)}
        )
        return None
    if quotation.status == sm.GENERATING_CAD:
        sm.transition(quotation, sm.GENERATING_PDF)
    elif quotation.status != sm.GENERATING_PDF:  # a requeued job finds GENERATING_PDF: fine
        job_queue.fail_in_session(session, claimed.id, "the quotation does not wait for CAD output", now)
        return None
    return claimed.payload


def _payload_is_valid(claimed: ClaimedJob) -> bool:
    try:
        contract.validate_cad_job(claimed.payload)
    except contract.SchemaViolationError:
        return False
    same_job = claimed.payload["job_id"] == str(claimed.id)
    same_quotation = claimed.payload["quotation_id"] == str(claimed.quotation_id)
    return bool(same_job and same_quotation)


def _warn_when_only_incompatible_jobs_wait(ctx: WorkflowContext, supported_versions: list[str]) -> None:
    with ctx.factory() as session:
        waiting = session.scalar(
            select(func.count())
            .select_from(Job)
            .where(
                Job.status == STATUS_PENDING,
                Job.worker_type == WORKER_CAD,
                Job.job_type == GENERATE_CAD_PDF,
                Job.available_at <= ctx.clock(),
            )
        )
    if waiting:
        logger.warning(
            "cad jobs wait but none has a contract version this worker supports",
            extra={"waiting": waiting, "supported": ",".join(supported_versions)},
        )


# -------------------------------------------------------------------------------------------- heartbeat


def heartbeat(ctx: WorkflowContext, job_id: uuid.UUID, worker_id: str) -> datetime:
    """Extend the job lock. Returns the time at which the lock would expire now."""
    now = ctx.clock()
    outcome = job_queue.extend_lock(
        ctx.factory, job_id=job_id, worker_type=WORKER_CAD, worker_id=worker_id, now=now
    )
    if outcome is LockExtension.NOT_FOUND:
        raise CadJobNotFoundError()
    if outcome is LockExtension.NOT_HELD:
        raise CadLockNotHeldError()
    return now + timedelta(seconds=ctx.settings.CAD_JOB_LOCK_TIMEOUT_SECONDS)


# -------------------------------------------------------------------------------------------- result


class ResultStatus(StrEnum):
    RECORDED = "RECORDED"
    DUPLICATE = "DUPLICATE"


@dataclass(frozen=True)
class ResultOutcome:
    job_status: str
    status: ResultStatus


@dataclass(frozen=True)
class _JobView:
    """Plain copy of the job row, safe to use after the session closed."""

    id: uuid.UUID
    status: str
    attempts: int
    max_attempts: int
    locked_by: str | None
    idempotency_key: str
    quotation_id: uuid.UUID | None
    result: dict[str, Any] | None

    def as_claimed(self) -> ClaimedJob:
        return ClaimedJob(
            id=self.id,
            job_type=GENERATE_CAD_PDF,
            worker_type=WORKER_CAD,
            idempotency_key=self.idempotency_key,
            payload={},
            quotation_id=self.quotation_id,
            order_id=None,
            attempts=self.attempts,
            max_attempts=self.max_attempts,
            locked_by=self.locked_by or "",
        )


@dataclass(frozen=True)
class _Incoming:
    success: bool
    sha256: str | None = None
    category: str | None = None
    retryable: bool | None = None


class _Decision(StrEnum):
    PROCEED = "PROCEED"
    DUPLICATE = "DUPLICATE"


def _read_job(ctx: WorkflowContext, job_id: uuid.UUID) -> _JobView:
    with ctx.factory() as session:
        job = session.get(Job, job_id)
        if job is None or job.worker_type != WORKER_CAD or job.job_type != GENERATE_CAD_PDF:
            raise CadJobNotFoundError()
        return _JobView(
            id=job.id,
            status=job.status,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
            locked_by=job.locked_by,
            idempotency_key=job.idempotency_key,
            quotation_id=job.quotation_id,
            result=None if job.result is None else dict(job.result),
        )


def _decide(view: _JobView, incoming: _Incoming) -> _Decision:
    """Compare the incoming result with what the job already holds. Raises for 404/409 situations."""
    stored = view.result or {}
    if view.status == STATUS_PROCESSING:
        return _Decision.PROCEED
    if view.status == STATUS_SUCCEEDED:
        same = incoming.success and stored.get("pdf_sha256") == incoming.sha256
    elif view.status in (STATUS_FAILED, STATUS_DEAD):
        same = not incoming.success and stored.get("error") == _error_record(incoming)
    else:  # PENDING: a retried failure may be repeated while the job waits for its next run
        if incoming.success or stored.get("last_failure") != {
            "attempt": view.attempts,
            **_error_record(incoming),
        }:
            raise CadJobNotClaimedError()
        same = True
    if not same:
        raise CadResultConflictError()
    return _Decision.DUPLICATE


def _error_record(incoming: _Incoming) -> dict[str, Any]:
    return {"category": incoming.category, "retryable": incoming.retryable}


def parse_result(result_text: str, job_id: uuid.UUID, has_pdf: bool) -> dict[str, Any]:
    """The validated result document. Raises ``CadResultInvalidError`` (422) for any violation."""
    try:
        document = json.loads(result_text)
    except (ValueError, RecursionError):
        raise CadResultInvalidError([("result", "is not valid JSON")]) from None
    try:
        contract.validate_cad_result(document)
    except contract.SchemaViolationError as exc:
        raise CadResultInvalidError([(f"result.{field}", issue) for field, issue in exc.issues]) from None
    if document["job_id"] != str(job_id):
        raise CadResultInvalidError([("result.job_id", "does not match the job in the path")])
    if document["success"] and not has_pdf:
        raise CadResultInvalidError([("pdf", "is required when success is true")])
    if not document["success"] and has_pdf:
        raise CadResultInvalidError([("pdf", "is not allowed when success is false")])
    return dict(document)


def submit_result(
    ctx: WorkflowContext, job_id: uuid.UUID, result_text: str, pdf: BinaryIO | None
) -> ResultOutcome:
    document = parse_result(result_text, job_id, pdf is not None)
    success = bool(document["success"])
    if success:
        incoming = _Incoming(True, sha256=document["pdf"]["sha256"])
    else:
        error = document["error"]
        incoming = _Incoming(False, category=error["category"], retryable=error["retryable"])
    view = _read_job(ctx, job_id)
    if _decide(view, incoming) is _Decision.DUPLICATE:
        return ResultOutcome(view.status, ResultStatus.DUPLICATE)
    reported_worker = document["metadata"]["worker_id"]
    if view.locked_by is not None and reported_worker != view.locked_by:
        logger.warning(
            "cad result comes from another worker id than the claim", extra={"job_id": str(job_id)}
        )
    if success:
        assert pdf is not None
        return _record_success(ctx, view, document["pdf"], pdf)
    return _record_failure(ctx, view, document["error"], incoming)


def _read_limited(stream: BinaryIO, limit: int) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise CadPdfTooLargeError()
    return data


def _verify_pdf(data: bytes, declared: dict[str, Any]) -> str:
    """Check size, hash and magic bytes of the upload. Returns its SHA-256."""
    if len(data) != declared["size_bytes"]:
        raise CadPdfInvalidError("result.pdf.size_bytes", "does not match the uploaded file")
    digest = hashlib.sha256(data).hexdigest()
    if digest != declared["sha256"]:
        raise CadPdfInvalidError("result.pdf.sha256", "does not match the uploaded file")
    if not data.startswith(PDF_MAGIC):
        raise CadPdfInvalidError("pdf", "is not a PDF document")
    return digest


class _Applied(StrEnum):
    ACCEPTED = "ACCEPTED"
    JOB_CHANGED = "JOB_CHANGED"
    QUOTATION_STATE = "QUOTATION_STATE"


def _delete_quietly(store: TempPdfStore, ref: str) -> None:
    """Drop a copy nothing refers to. A store failure here must not hide the error being handled; the
    hourly sweep removes what is left."""
    try:
        store.delete(ref)
    except PdfStoreError:
        logger.warning("temporary pdf could not be deleted, the sweep will remove it")


def _record_success(
    ctx: WorkflowContext, view: _JobView, declared: dict[str, Any], stream: BinaryIO
) -> ResultOutcome:
    data = _read_limited(stream, ctx.settings.CAD_MAX_PDF_BYTES)
    digest = _verify_pdf(data, declared)
    store = ctx.pdfs
    ref = store.put(data)
    try:
        applied = _apply_success(ctx, view.id, ref, digest, len(data))
    except BaseException:
        _delete_quietly(store, ref)
        raise
    if applied is _Applied.ACCEPTED:
        logger.info("cad result recorded", extra={"job_id": str(view.id), "success": True})
        return ResultOutcome(STATUS_SUCCEEDED, ResultStatus.RECORDED)
    _delete_quietly(store, ref)
    if applied is _Applied.QUOTATION_STATE:
        raise CadQuotationStateError()
    return _after_race(ctx, view.id, _Incoming(True, sha256=digest))


def _after_race(ctx: WorkflowContext, job_id: uuid.UUID, incoming: _Incoming) -> ResultOutcome:
    """The job changed between the first read and the write: decide again on its new state."""
    view = _read_job(ctx, job_id)
    if _decide(view, incoming) is _Decision.DUPLICATE:
        return ResultOutcome(view.status, ResultStatus.DUPLICATE)
    raise CadJobNotClaimedError()


def run_number(idempotency_key: str) -> int:
    match = _RUN_PATTERN.search(idempotency_key)
    return int(match.group(1)) if match else 1


def enqueue_quotation_email(
    session: Session,
    ctx: WorkflowContext,
    quotation_id: uuid.UUID,
    ref: str,
    digest: str,
    retention_until: datetime,
    run: int,
    now: datetime,
) -> None:
    """Queue ``SEND_QUOTATION_EMAIL`` for a stored PDF. Shared by the worker path and the catalog path."""
    email_payload = {
        "contract_version": ctx.settings.CAD_CONTRACT_VERSION,
        "quotation_id": str(quotation_id),
        "temp_pdf_ref": ref,
        "pdf_sha256": digest,
        "pdf_retention_until": retention_until.isoformat(),
    }
    contract.validate_send_quotation_email_job(email_payload)
    job_queue.enqueue(
        session,
        job_type=SEND_QUOTATION_EMAIL,
        worker_type=WORKER_BACKEND,
        idempotency_key=f"email:{quotation_id}:{run}",
        payload=email_payload,
        quotation_id=quotation_id,
        now=now,
    )


def _apply_success(ctx: WorkflowContext, job_id: uuid.UUID, ref: str, digest: str, size: int) -> _Applied:
    """One transaction: job SUCCEEDED, quotation SENDING_EMAIL, email job queued."""
    now = ctx.clock()
    with ctx.factory() as session, session.begin():
        job = session.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one()
        if job.status != STATUS_PROCESSING:
            return _Applied.JOB_CHANGED
        quotation = _lock_quotation(session, job.quotation_id)
        if quotation is None or quotation.status != sm.GENERATING_PDF:
            job_queue.fail_in_session(session, job.id, "the quotation does not wait for a PDF", now)
            return _Applied.QUOTATION_STATE
        retention_until = now + timedelta(hours=ctx.settings.CAD_PDF_RETENTION_HOURS)
        job.status = STATUS_SUCCEEDED
        job.completed_at = now
        job.last_error = None
        job.result = {
            "temp_pdf_ref": ref,
            "pdf_sha256": digest,
            "size_bytes": size,
            "pdf_retention_until": retention_until.isoformat(),
        }
        sm.transition(quotation, sm.SENDING_EMAIL)
        enqueue_quotation_email(
            session, ctx, quotation.id, ref, digest, retention_until, run_number(job.idempotency_key), now
        )
    return _Applied.ACCEPTED


def _record_failure(
    ctx: WorkflowContext, view: _JobView, error: dict[str, Any], incoming: _Incoming
) -> ResultOutcome:
    category = str(error["category"])
    retryable = bool(error["retryable"])
    reason = REASON_GENERATION_FAILED if retryable else f"CAD_{category}"
    record = {"error": _error_record(incoming)}
    now = ctx.clock()
    state = job_queue.mark_failed(
        ctx.factory,
        view.as_claimed(),
        # The job's last_error only, never the customer-visible reason. Control characters (a NUL byte
        # would make PostgreSQL reject the row) become spaces.
        f"{category}: {_printable(str(error['message']))}",
        retryable=retryable,
        now=now,
        on_final=final_hook(ctx, reason, record),
    )
    if state is JobFinalState.LOST:
        return _after_race(ctx, view.id, incoming)
    if state is JobFinalState.RETRY:
        _remember_retried_failure(ctx, view, incoming)
        status = STATUS_PENDING
    else:
        status = STATUS_DEAD if state is JobFinalState.DEAD else STATUS_FAILED
    logger.info(
        "cad failure recorded",
        extra={"job_id": str(view.id), "category": category, "retryable": retryable, "outcome": state.value},
    )
    return ResultOutcome(status, ResultStatus.RECORDED)


def _printable(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


def _remember_retried_failure(ctx: WorkflowContext, view: _JobView, incoming: _Incoming) -> None:
    """Keep the failure of this attempt so that a repeated upload of it is recognised."""
    with ctx.factory() as session, session.begin():
        job = session.execute(select(Job).where(Job.id == view.id).with_for_update()).scalar_one()
        if job.status == STATUS_PENDING and job.attempts == view.attempts:
            job.result = {"last_failure": {"attempt": view.attempts, **_error_record(incoming)}}
