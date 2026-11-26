"""Admin operations views: job monitoring, job retry and the audit log reader.

Job responses NEVER carry ``payload`` or ``result`` (they can hold the destination address, tokens and file
references). Only identifiers, states, counters, timestamps and the safe ``last_error`` text are returned.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal, get_args

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError
from app.core.pagination import Page
from app.infrastructure.job_queue.models import Job
from app.modules.materials import audit
from app.modules.materials.models import AdminAuditLog
from app.modules.users.models import User

JobStatusValue = Literal["PENDING", "PROCESSING", "SUCCEEDED", "FAILED", "DEAD"]
JobTypeValue = Literal[
    "CALCULATE_QUOTATION",
    "GENERATE_CAD_PDF",
    "SEND_QUOTATION_EMAIL",
    "CLEANUP_TEMP_PDF",
    "EXPIRE_QUOTATIONS",
    "SEND_ORDER_CONFIRMATION_EMAIL",
]
WorkerTypeValue = Literal["BACKEND", "CAD"]

ENTITY_JOB = "JOB"
ACTION_JOB_RETRIED = "JOB_RETRIED"

# Statuses that a retry may start from.
RETRYABLE_STATUSES = frozenset({"DEAD", "FAILED"})
# Every job type has an idempotent handler (docs/phase3/04-reliability-and-security-policy.md): a repeated run
# of a finished step finds its work done and succeeds or skips. That is why a retry is allowed for all types.
SAFE_TO_RETRY_TYPES = frozenset(get_args(JobTypeValue))


class JobResponse(BaseModel):
    id: uuid.UUID
    type: str
    worker_type: str
    status: str
    attempts: int
    max_attempts: int
    available_at: datetime
    locked_by: str | None
    last_error: str | None
    quotation_id: uuid.UUID | None
    order_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class AuditLogEntry(BaseModel):
    id: uuid.UUID
    actor_user_id: uuid.UUID
    action: str
    entity_type: str
    entity_id: str
    before_value: Any | None
    after_value: Any | None
    created_at: datetime


class InvalidJobStatusError(ConflictError):
    code = "INVALID_STATUS"


def job_response(job: Job) -> JobResponse:
    return JobResponse(
        id=job.id,
        type=job.job_type,
        worker_type=job.worker_type,
        status=job.status,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        available_at=job.available_at,
        locked_by=job.locked_by,
        last_error=job.last_error,
        quotation_id=job.quotation_id,
        order_id=job.order_id,
        created_at=job.created_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
    )


def list_jobs(
    session: Session,
    *,
    status: str | None,
    job_type: str | None,
    worker_type: str | None,
    page: int,
    page_size: int,
) -> Page[JobResponse]:
    conditions = []
    if status is not None:
        conditions.append(Job.status == status)
    if job_type is not None:
        conditions.append(Job.job_type == job_type)
    if worker_type is not None:
        conditions.append(Job.worker_type == worker_type)
    total = session.scalar(select(func.count()).select_from(Job).where(*conditions)) or 0
    rows = session.scalars(
        select(Job)
        .where(*conditions)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return Page[JobResponse](
        items=[job_response(j) for j in rows], page=page, page_size=page_size, total=total
    )


def _job_state(job: Job) -> dict[str, Any]:
    return {
        "job_type": job.job_type,
        "status": job.status,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "last_error": job.last_error,
    }


def retry_job(session: Session, actor: User, job_id: uuid.UUID, now: datetime) -> JobResponse:
    """DEAD or FAILED job back to PENDING: attempts 0, available now, lock and last error cleared."""
    try:
        job = session.scalar(
            select(Job).where(Job.id == job_id).with_for_update().execution_options(populate_existing=True)
        )
        if job is None:
            raise NotFoundError("Job not found.")
        if job.job_type not in SAFE_TO_RETRY_TYPES:
            raise InvalidJobStatusError(f"Jobs of type {job.job_type} cannot be retried by hand.")
        if job.status not in RETRYABLE_STATUSES:
            raise InvalidJobStatusError(
                f"A job in status {job.status} cannot be retried; only DEAD or FAILED can."
            )
        before = _job_state(job)
        job.status = "PENDING"
        job.attempts = 0
        job.available_at = now
        job.locked_at = None
        job.locked_by = None
        job.last_error = None
        job.completed_at = None
        session.flush()
        audit.record(
            session,
            actor_user_id=actor.id,
            action=ACTION_JOB_RETRIED,
            entity_type=ENTITY_JOB,
            entity_id=job.id,
            before=before,
            after=_job_state(job),
            now=now,
        )
        session.commit()
        session.refresh(job)
        return job_response(job)
    except BaseException:
        session.rollback()
        raise


def list_audit_log(
    session: Session,
    *,
    entity_type: str | None,
    entity_id: str | None,
    actor: uuid.UUID | None,
    page: int,
    page_size: int,
) -> Page[AuditLogEntry]:
    conditions = []
    if entity_type is not None:
        conditions.append(AdminAuditLog.entity_type == entity_type)
    if entity_id is not None:
        conditions.append(AdminAuditLog.entity_id == entity_id)
    if actor is not None:
        conditions.append(AdminAuditLog.actor_user_id == actor)
    total = session.scalar(select(func.count()).select_from(AdminAuditLog).where(*conditions)) or 0
    rows = session.scalars(
        select(AdminAuditLog)
        .where(*conditions)
        .order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return Page[AuditLogEntry](
        items=[
            AuditLogEntry(
                id=r.id,
                actor_user_id=r.actor_user_id,
                action=r.action,
                entity_type=r.entity_type,
                entity_id=r.entity_id,
                before_value=r.before_value,
                after_value=r.after_value,
                created_at=r.created_at,
            )
            for r in rows
        ],
        page=page,
        page_size=page_size,
        total=total,
    )
