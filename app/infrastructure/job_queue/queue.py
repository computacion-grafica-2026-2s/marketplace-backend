"""PostgreSQL job queue: enqueue, claim, outcome recording and stuck-job recovery.

Design (docs/phase3/01-backend-architecture.md, docs/phase1/04-state-machines.md):

* ``enqueue`` runs in the caller's session and transaction, so a business row and its job commit
  together (outbox). The unique ``idempotency_key`` makes a second enqueue harmless: it returns the
  existing job and creates nothing.
* ``claim_next`` picks one ``PENDING`` job of the worker's type and supported job types with
  ``FOR UPDATE SKIP LOCKED``, marks it ``PROCESSING`` (``attempts + 1``, lock fields) and commits
  at once. The handler runs outside that transaction.
* ``mark_succeeded`` and ``mark_failed`` record the outcome in a NEW transaction. Both only act on a
  job that is still ``PROCESSING`` and still locked by the same worker with the same attempt number.
  A worker whose job was recovered after a lock timeout therefore cannot overwrite the new run.
* ``recover_stuck`` returns ``PROCESSING`` jobs older than the lock timeout to ``PENDING``, or to
  ``DEAD`` when their attempts are used up.
* Time comes from an injectable clock (a ``now`` argument), never from ``now()`` in SQL, so tests
  run without sleeping.

Error text stored in ``last_error`` must be safe: no secrets and no personal data.
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import utc_now
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import JitterSource, backoff_delay, policy_for

logger = logging.getLogger("app.job_queue")

STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
STATUS_DEAD = "DEAD"

MAX_ERROR_LENGTH = 1000

SessionFactory = sessionmaker[Session]


@dataclass(frozen=True)
class ClaimedJob:
    """What a handler receives: an explicit, immutable view of the claimed job."""

    id: uuid.UUID
    job_type: str
    worker_type: str
    idempotency_key: str
    payload: dict[str, Any]
    quotation_id: uuid.UUID | None
    order_id: uuid.UUID | None
    attempts: int
    max_attempts: int
    locked_by: str


class JobFinalState(StrEnum):
    """What ``mark_failed`` did with the job."""

    RETRY = "RETRY"  # back to PENDING with a later available_at
    DEAD = "DEAD"  # retryable error but attempts are exhausted
    FAILED = "FAILED"  # non-retryable error, final
    LOST = "LOST"  # the job is no longer ours (recovered after the lock timeout): nothing written


FinalHook = Callable[[Session, ClaimedJob], None]
"""Runs inside the transaction that makes a job final (FAILED or DEAD), to update the parent row."""


class NonRetryableJobError(Exception):
    """Raised by a handler for an error that a retry cannot fix. ``str(error)`` must be safe to store."""


@dataclass(frozen=True)
class EnqueueResult:
    job_id: uuid.UUID
    created: bool


@dataclass(frozen=True)
class RecoveryResult:
    requeued: tuple[uuid.UUID, ...]
    dead: tuple[uuid.UUID, ...]


def _safe_error(text: str) -> str:
    return text[:MAX_ERROR_LENGTH]


def enqueue(
    session: Session,
    *,
    job_type: str,
    worker_type: str,
    idempotency_key: str,
    payload: dict[str, Any] | None = None,
    quotation_id: uuid.UUID | None = None,
    order_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    available_at: datetime | None = None,
    now: datetime | None = None,
) -> EnqueueResult:
    """Insert a job in the caller's transaction (the caller commits). Idempotent by ``idempotency_key``."""
    moment = now or utc_now()
    new_id = job_id or uuid.uuid4()
    statement = (
        pg_insert(Job)
        .values(
            id=new_id,
            job_type=job_type,
            worker_type=worker_type,
            quotation_id=quotation_id,
            order_id=order_id,
            status=STATUS_PENDING,
            idempotency_key=idempotency_key,
            payload=payload or {},
            max_attempts=policy_for(job_type).max_attempts,
            available_at=available_at or moment,
            created_at=moment,
        )
        .on_conflict_do_nothing(index_elements=[Job.idempotency_key])
        .returning(Job.id)
    )
    inserted = session.execute(statement).scalar_one_or_none()
    if inserted is not None:
        return EnqueueResult(inserted, True)
    existing = session.execute(select(Job.id).where(Job.idempotency_key == idempotency_key)).scalar_one()
    return EnqueueResult(existing, False)


def to_claimed(job: Job) -> ClaimedJob:
    return ClaimedJob(
        id=job.id,
        job_type=job.job_type,
        worker_type=job.worker_type,
        idempotency_key=job.idempotency_key,
        payload=dict(job.payload or {}),
        quotation_id=job.quotation_id,
        order_id=job.order_id,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        locked_by=job.locked_by or "",
    )


def claim_in_session(
    session: Session,
    *,
    worker_type: str,
    job_types: Sequence[str],
    worker_id: str,
    now: datetime,
    extra_conditions: Sequence[ColumnElement[bool]] = (),
) -> ClaimedJob | None:
    """Claim one due ``PENDING`` job inside the caller's transaction (the caller commits).

    Lets a caller change other rows in the SAME transaction as the claim, so a failure rolls both
    back and the job stays ``PENDING``. ``extra_conditions`` narrow the candidates (for example by
    payload) without skipping other jobs.
    """
    job = session.execute(
        select(Job)
        .where(
            Job.status == STATUS_PENDING,
            Job.worker_type == worker_type,
            Job.job_type.in_(list(job_types)),
            Job.available_at <= now,
            *extra_conditions,
        )
        .order_by(Job.available_at, Job.created_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()
    if job is None:
        return None
    job.status = STATUS_PROCESSING
    job.attempts += 1
    job.locked_at = now
    job.locked_by = worker_id
    session.flush()
    return to_claimed(job)


def claim_next(
    factory: SessionFactory,
    *,
    worker_type: str,
    job_types: Sequence[str],
    worker_id: str,
    now: datetime | None = None,
) -> ClaimedJob | None:
    """Claim one due ``PENDING`` job, or return ``None``. The claim is committed before returning."""
    moment = now or utc_now()
    with factory() as session, session.begin():
        return claim_in_session(
            session, worker_type=worker_type, job_types=job_types, worker_id=worker_id, now=moment
        )


class LockExtension(StrEnum):
    EXTENDED = "EXTENDED"
    NOT_HELD = "NOT_HELD"  # the job is not PROCESSING, or locked by someone else
    NOT_FOUND = "NOT_FOUND"


def extend_lock(
    factory: SessionFactory,
    *,
    job_id: uuid.UUID,
    worker_type: str,
    worker_id: str,
    now: datetime | None = None,
) -> LockExtension:
    """Heartbeat: move ``locked_at`` to ``now`` while the job is ``PROCESSING`` and locked by the worker."""
    moment = now or utc_now()
    with factory() as session, session.begin():
        job = session.execute(
            select(Job).where(Job.id == job_id, Job.worker_type == worker_type).with_for_update()
        ).scalar_one_or_none()
        if job is None:
            return LockExtension.NOT_FOUND
        if job.status != STATUS_PROCESSING or job.locked_by != worker_id:
            return LockExtension.NOT_HELD
        job.locked_at = moment
        return LockExtension.EXTENDED


def fail_in_session(session: Session, job_id: uuid.UUID, error: str, now: datetime) -> None:
    """Make a job ``FAILED`` (no retry) inside the caller's transaction."""
    job = session.execute(select(Job).where(Job.id == job_id).with_for_update()).scalar_one()
    job.status = STATUS_FAILED
    job.last_error = _safe_error(error)
    job.completed_at = now


def _owned_processing_job(session: Session, claimed: ClaimedJob) -> Job | None:
    """The job row locked for update, only when this claim still owns it."""
    job = session.execute(select(Job).where(Job.id == claimed.id).with_for_update()).scalar_one_or_none()
    if (
        job is None
        or job.status != STATUS_PROCESSING
        or job.locked_by != claimed.locked_by
        or job.attempts != claimed.attempts
    ):
        return None
    return job


def mark_succeeded(
    factory: SessionFactory,
    claimed: ClaimedJob,
    result: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> bool:
    """Record success in a new transaction. ``False`` when the claim was lost."""
    moment = now or utc_now()
    with factory() as session, session.begin():
        job = _owned_processing_job(session, claimed)
        if job is None:
            logger.warning("job outcome ignored, claim lost", extra={"job_id": str(claimed.id)})
            return False
        job.status = STATUS_SUCCEEDED
        job.result = result
        job.completed_at = moment
        job.last_error = None
        return True


def mark_failed(
    factory: SessionFactory,
    claimed: ClaimedJob,
    error: str,
    *,
    retryable: bool,
    now: datetime | None = None,
    jitter: JitterSource = random.random,
    on_final: FinalHook | None = None,
) -> JobFinalState:
    """Record a failure in a new transaction: retry with backoff, or FAILED / DEAD (final)."""
    moment = now or utc_now()
    with factory() as session, session.begin():
        job = _owned_processing_job(session, claimed)
        if job is None:
            logger.warning("job outcome ignored, claim lost", extra={"job_id": str(claimed.id)})
            return JobFinalState.LOST
        job.last_error = _safe_error(error)
        if retryable and job.attempts < job.max_attempts:
            delay = backoff_delay(policy_for(job.job_type), job.attempts, jitter)
            job.status = STATUS_PENDING
            job.available_at = moment + delay
            job.locked_at = None
            job.locked_by = None
            return JobFinalState.RETRY
        final = JobFinalState.DEAD if retryable else JobFinalState.FAILED
        job.status = STATUS_DEAD if retryable else STATUS_FAILED
        job.completed_at = moment
        if on_final is not None:
            on_final(session, claimed)
        return final


def recover_stuck(
    factory: SessionFactory,
    *,
    lock_timeout: timedelta,
    worker_type: str | None = None,
    now: datetime | None = None,
    on_dead: FinalHook | None = None,
    job_types: Sequence[str] | None = None,
) -> RecoveryResult:
    """Return ``PROCESSING`` jobs locked longer than ``lock_timeout`` to ``PENDING`` (or ``DEAD``).

    ``job_types`` limits recovery to the types a worker owns, so that two worker kinds with different final
    hooks never recover (and finalize) each other's jobs.
    """
    moment = now or utc_now()
    requeued: list[uuid.UUID] = []
    dead: list[uuid.UUID] = []
    with factory() as session, session.begin():
        stmt = (
            select(Job)
            .where(Job.status == STATUS_PROCESSING, Job.locked_at < moment - lock_timeout)
            .order_by(Job.locked_at, Job.id)
            .with_for_update(skip_locked=True)
        )
        if worker_type is not None:
            stmt = stmt.where(Job.worker_type == worker_type)
        if job_types is not None:
            stmt = stmt.where(Job.job_type.in_(list(job_types)))
        for job in session.scalars(stmt).all():
            if job.attempts >= job.max_attempts:
                job.status = STATUS_DEAD
                job.completed_at = moment
                job.last_error = "lock timeout and no attempts left"
                dead.append(job.id)
                if on_dead is not None:
                    on_dead(session, to_claimed(job))
            else:
                job.status = STATUS_PENDING
                job.available_at = moment
                job.locked_at = None
                job.locked_by = None
                job.last_error = "lock timeout, returned to the queue"
                requeued.append(job.id)
    return RecoveryResult(tuple(requeued), tuple(dead))
