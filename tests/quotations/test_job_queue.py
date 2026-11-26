"""PostgreSQL job queue: enqueue, claim, outcomes, backoff, DEAD, recovery and concurrency."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import (
    CAD_LOCK_TIMEOUT,
    CALCULATE_QUOTATION,
    CLEANUP_TEMP_PDF,
    DEFAULT_LOCK_TIMEOUT,
    EXPIRE_QUOTATIONS,
    GENERATE_CAD_PDF,
    RETRY_POLICY,
    SEND_ORDER_CONFIRMATION_EMAIL,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
    WORKER_CAD,
    RetryPolicy,
    backoff_delay,
)
from tests.quotations.conftest import FakeClock

WORKER = "worker-a"
SessionFactory = sessionmaker[Session]


def add_job(
    factory: SessionFactory,
    clock: FakeClock,
    key: str | None = None,
    *,
    job_type: str = CLEANUP_TEMP_PDF,
    worker_type: str = WORKER_BACKEND,
    available_in: timedelta = timedelta(0),
) -> uuid.UUID:
    with factory() as session, session.begin():
        return jq.enqueue(
            session,
            job_type=job_type,
            worker_type=worker_type,
            idempotency_key=key or f"test:{uuid.uuid4()}",
            now=clock(),
            available_at=clock() + available_in,
        ).job_id


def load(factory: SessionFactory, job_id: uuid.UUID) -> Job:
    with factory() as session:
        return session.scalars(select(Job).where(Job.id == job_id)).one()


def claim(factory: SessionFactory, clock: FakeClock, worker: str = WORKER) -> jq.ClaimedJob | None:
    return jq.claim_next(
        factory,
        worker_type=WORKER_BACKEND,
        job_types=[CLEANUP_TEMP_PDF, CALCULATE_QUOTATION],
        worker_id=worker,
        now=clock(),
    )


# --------------------------------------------------------------------------- policy


def test_retry_policy_matches_the_policy_document() -> None:
    minute = timedelta(minutes=1)
    assert RETRY_POLICY[CALCULATE_QUOTATION] == RetryPolicy(3, timedelta(seconds=30), 5 * minute)
    assert RETRY_POLICY[GENERATE_CAD_PDF] == RetryPolicy(3, minute, 10 * minute)
    assert RETRY_POLICY[SEND_QUOTATION_EMAIL] == RetryPolicy(6, minute, 60 * minute)
    assert RETRY_POLICY[SEND_ORDER_CONFIRMATION_EMAIL] == RetryPolicy(6, minute, 60 * minute)
    assert RETRY_POLICY[CLEANUP_TEMP_PDF] == RetryPolicy(5, 5 * minute, 60 * minute)
    assert RETRY_POLICY[EXPIRE_QUOTATIONS].max_attempts == 1
    assert 10 * minute == DEFAULT_LOCK_TIMEOUT
    assert 30 * minute == CAD_LOCK_TIMEOUT


def test_backoff_is_exponential_capped_and_jittered_up_to_ten_percent() -> None:
    policy = RETRY_POLICY[CALCULATE_QUOTATION]  # 30 s base, 5 min cap
    no_jitter = [backoff_delay(policy, n, lambda: 0.0).total_seconds() for n in range(1, 7)]
    assert no_jitter == [30, 60, 120, 240, 300, 300]  # doubles, then the cap wins
    assert backoff_delay(policy, 1, lambda: 0.999999).total_seconds() == pytest.approx(33, abs=0.001)
    assert backoff_delay(policy, 9, lambda: 0.5).total_seconds() == pytest.approx(315)
    assert backoff_delay(policy, 5000, lambda: 0.0) == policy.cap  # no overflow
    with pytest.raises(ValueError):
        backoff_delay(policy, 0)


# --------------------------------------------------------------------------- enqueue


def test_enqueue_is_idempotent_by_key(factory: SessionFactory, clock: FakeClock) -> None:
    with factory() as session, session.begin():
        first = jq.enqueue(
            session,
            job_type=CLEANUP_TEMP_PDF,
            worker_type=WORKER_BACKEND,
            idempotency_key="k1",
            payload={"v": 1},
            now=clock(),
        )
    with factory() as session, session.begin():
        second = jq.enqueue(
            session,
            job_type=CLEANUP_TEMP_PDF,
            worker_type=WORKER_BACKEND,
            idempotency_key="k1",
            payload={"v": 2},
            now=clock(),
        )
    assert (first.created, second.created) == (True, False)
    assert first.job_id == second.job_id
    with factory() as session:
        jobs = session.scalars(select(Job).where(Job.idempotency_key == "k1")).all()
    assert len(jobs) == 1
    assert jobs[0].payload == {"v": 1}  # the first payload stays
    assert jobs[0].max_attempts == 5  # from the retry policy of CLEANUP_TEMP_PDF
    assert jobs[0].status == "PENDING"


def test_enqueue_commits_with_the_callers_transaction(factory: SessionFactory, clock: FakeClock) -> None:
    with factory() as session:
        jq.enqueue(
            session, job_type=CLEANUP_TEMP_PDF, worker_type=WORKER_BACKEND, idempotency_key="rb", now=clock()
        )
        session.rollback()
    with factory() as session:
        assert session.scalars(select(Job).where(Job.idempotency_key == "rb")).first() is None


# --------------------------------------------------------------------------- claim


def test_claim_sets_the_lock_and_counts_the_attempt(factory: SessionFactory, clock: FakeClock) -> None:
    job_id = add_job(factory, clock, "claim-1")
    claimed = claim(factory, clock)
    assert claimed is not None
    assert (claimed.id, claimed.attempts, claimed.locked_by, claimed.idempotency_key) == (
        job_id,
        1,
        WORKER,
        "claim-1",
    )
    row = load(factory, job_id)
    assert (row.status, row.attempts, row.locked_by, row.locked_at) == ("PROCESSING", 1, WORKER, clock())
    assert claim(factory, clock) is None  # nothing else is due


def test_claim_is_committed_before_the_handler_runs(factory: SessionFactory, clock: FakeClock) -> None:
    add_job(factory, clock, "claim-visible")
    claimed = claim(factory, clock)
    assert claimed is not None
    # "The handler runs": another connection already sees PROCESSING, so no lock is held by the claim.
    with factory() as other:
        assert other.scalars(select(Job.status).where(Job.id == claimed.id)).one() == "PROCESSING"


def test_claim_filters_by_worker_type_job_type_and_available_at(
    factory: SessionFactory, clock: FakeClock
) -> None:
    add_job(factory, clock, "cad", job_type=GENERATE_CAD_PDF, worker_type=WORKER_CAD)
    add_job(factory, clock, "other-type", job_type=EXPIRE_QUOTATIONS)  # not in the supported list
    later = add_job(factory, clock, "later", available_in=timedelta(minutes=5))
    assert claim(factory, clock) is None
    clock.advance(minutes=5)
    claimed = claim(factory, clock)
    assert claimed is not None and claimed.id == later
    cad = jq.claim_next(
        factory, worker_type=WORKER_CAD, job_types=[GENERATE_CAD_PDF], worker_id="cad-1", now=clock()
    )
    assert cad is not None and cad.job_type == GENERATE_CAD_PDF


def test_claim_takes_the_oldest_due_job_first(factory: SessionFactory, clock: FakeClock) -> None:
    first = add_job(factory, clock, "old")
    clock.advance(seconds=1)
    second = add_job(factory, clock, "new")
    clock.advance(seconds=1)
    order = [c.id for c in (claim(factory, clock), claim(factory, clock)) if c is not None]
    assert order == [first, second]


# --------------------------------------------------------------------------- outcomes


def test_success_is_recorded_in_a_new_transaction(factory: SessionFactory, clock: FakeClock) -> None:
    add_job(factory, clock, "ok")
    claimed = claim(factory, clock)
    assert claimed is not None
    clock.advance(seconds=3)
    assert jq.mark_succeeded(factory, claimed, {"outcome": "DONE"}, now=clock())
    row = load(factory, claimed.id)
    assert (row.status, row.result, row.completed_at, row.last_error) == (
        "SUCCEEDED",
        {"outcome": "DONE"},
        clock(),
        None,
    )


def test_retryable_failure_backs_off_and_returns_to_pending(
    factory: SessionFactory, clock: FakeClock
) -> None:
    add_job(factory, clock, "retry", job_type=CALCULATE_QUOTATION)
    claimed = claim(factory, clock)
    assert claimed is not None
    final_calls: list[uuid.UUID] = []
    state = jq.mark_failed(
        factory,
        claimed,
        "OperationalError",
        retryable=True,
        now=clock(),
        jitter=lambda: 0.0,
        on_final=lambda _s, job: final_calls.append(job.id),
    )
    assert state is jq.JobFinalState.RETRY
    row = load(factory, claimed.id)
    assert row.status == "PENDING"
    assert row.available_at == clock() + timedelta(seconds=30)  # attempt 1: base
    assert (row.locked_at, row.locked_by, row.last_error) == (None, None, "OperationalError")
    assert final_calls == []
    # Not claimable before the backoff has passed, claimable afterwards.
    clock.advance(seconds=29)
    assert claim(factory, clock) is None
    clock.advance(seconds=1)
    second = claim(factory, clock)
    assert second is not None and second.attempts == 2


def test_backoff_doubles_with_every_attempt(factory: SessionFactory, clock: FakeClock) -> None:
    add_job(factory, clock, "double", job_type=CALCULATE_QUOTATION)
    delays: list[float] = []
    for _ in range(2):
        claimed = claim(factory, clock)
        assert claimed is not None
        jq.mark_failed(factory, claimed, "x", retryable=True, now=clock(), jitter=lambda: 0.0)
        delays.append((load(factory, claimed.id).available_at - clock()).total_seconds())
        clock.advance(hours=1)
    assert delays == [30, 60]


def test_attempts_exhausted_makes_the_job_dead_and_calls_the_final_hook(
    factory: SessionFactory, clock: FakeClock
) -> None:
    job_id = add_job(factory, clock, "dead", job_type=CALCULATE_QUOTATION)  # max_attempts 3
    final: list[str] = []
    states = []
    for _ in range(3):
        claimed = claim(factory, clock)
        assert claimed is not None
        states.append(
            jq.mark_failed(
                factory,
                claimed,
                "OperationalError",
                retryable=True,
                now=clock(),
                jitter=lambda: 0.0,
                on_final=lambda _s, job: final.append(job.idempotency_key),
            )
        )
        clock.advance(hours=1)
    assert states == [jq.JobFinalState.RETRY, jq.JobFinalState.RETRY, jq.JobFinalState.DEAD]
    row = load(factory, job_id)
    assert (row.status, row.attempts, row.completed_at is not None) == ("DEAD", 3, True)
    assert final == ["dead"]
    assert claim(factory, clock) is None


def test_non_retryable_failure_is_final_at_once(factory: SessionFactory, clock: FakeClock) -> None:
    job_id = add_job(factory, clock, "fatal", job_type=CALCULATE_QUOTATION)
    claimed = claim(factory, clock)
    assert claimed is not None
    final: list[uuid.UUID] = []
    state = jq.mark_failed(
        factory,
        claimed,
        "MATERIAL_PRICE_MISSING: no price",
        retryable=False,
        now=clock(),
        on_final=lambda _s, job: final.append(job.id),
    )
    assert state is jq.JobFinalState.FAILED
    row = load(factory, job_id)
    assert (row.status, row.attempts, row.last_error) == ("FAILED", 1, "MATERIAL_PRICE_MISSING: no price")
    assert final == [job_id]


def test_a_failing_final_hook_rolls_the_outcome_back(factory: SessionFactory, clock: FakeClock) -> None:
    job_id = add_job(factory, clock, "hook-fails", job_type=CALCULATE_QUOTATION)
    claimed = claim(factory, clock)
    assert claimed is not None

    def broken(_session: Session, _job: jq.ClaimedJob) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        jq.mark_failed(factory, claimed, "x", retryable=False, now=clock(), on_final=broken)
    assert load(factory, job_id).status == "PROCESSING"  # the job is still ours, stuck recovery will find it


def test_last_error_is_truncated(factory: SessionFactory, clock: FakeClock) -> None:
    add_job(factory, clock, "long")
    claimed = claim(factory, clock)
    assert claimed is not None
    jq.mark_failed(factory, claimed, "e" * 5000, retryable=False, now=clock())
    assert len(load(factory, claimed.id).last_error or "") == jq.MAX_ERROR_LENGTH


# --------------------------------------------------------------------------- recovery


def test_stuck_job_returns_to_pending_after_the_lock_timeout(
    factory: SessionFactory, clock: FakeClock
) -> None:
    job_id = add_job(factory, clock, "stuck")
    claimed = claim(factory, clock, "crashed-worker")
    assert claimed is not None  # the worker "crashes": no outcome is ever recorded
    timeout = timedelta(minutes=10)

    clock.advance(minutes=10)  # exactly the timeout: not older than it
    assert jq.recover_stuck(factory, lock_timeout=timeout, now=clock()) == jq.RecoveryResult((), ())
    assert load(factory, job_id).status == "PROCESSING"

    clock.advance(seconds=1)
    result = jq.recover_stuck(factory, lock_timeout=timeout, now=clock())
    assert result.requeued == (job_id,) and result.dead == ()
    row = load(factory, job_id)
    assert (row.status, row.locked_at, row.locked_by, row.attempts) == ("PENDING", None, None, 1)
    assert row.available_at == clock()
    again = claim(factory, clock, "healthy-worker")
    assert again is not None and (again.id, again.attempts, again.locked_by) == (job_id, 2, "healthy-worker")


def test_recovery_makes_a_job_dead_when_attempts_are_used_up(
    factory: SessionFactory, clock: FakeClock
) -> None:
    job_id = add_job(factory, clock, "stuck-dead", job_type=CALCULATE_QUOTATION)  # max 3
    final: list[uuid.UUID] = []
    for round_number in range(3):
        claimed = claim(factory, clock)
        assert claimed is not None
        clock.advance(minutes=11)
        result = jq.recover_stuck(
            factory,
            lock_timeout=timedelta(minutes=10),
            now=clock(),
            on_dead=lambda _s, job: final.append(job.id),
        )
        assert result.dead == ((job_id,) if round_number == 2 else ())
    row = load(factory, job_id)
    assert (row.status, row.attempts) == ("DEAD", 3)
    assert final == [job_id]


def test_recovery_only_touches_the_given_worker_type(factory: SessionFactory, clock: FakeClock) -> None:
    add_job(factory, clock, "cad-stuck", job_type=GENERATE_CAD_PDF, worker_type=WORKER_CAD)
    cad = jq.claim_next(
        factory, worker_type=WORKER_CAD, job_types=[GENERATE_CAD_PDF], worker_id="c", now=clock()
    )
    assert cad is not None
    clock.advance(minutes=11)
    result = jq.recover_stuck(
        factory, lock_timeout=timedelta(minutes=10), worker_type=WORKER_BACKEND, now=clock()
    )
    assert result == jq.RecoveryResult((), ())
    assert load(factory, cad.id).status == "PROCESSING"


def test_a_worker_that_lost_its_job_cannot_overwrite_the_new_run(
    factory: SessionFactory, clock: FakeClock
) -> None:
    job_id = add_job(factory, clock, "slow")
    slow = claim(factory, clock, "slow-worker")
    assert slow is not None
    clock.advance(minutes=11)
    jq.recover_stuck(factory, lock_timeout=timedelta(minutes=10), now=clock())
    fast = claim(factory, clock, "fast-worker")
    assert fast is not None and fast.id == job_id

    # The slow worker finishes late: its outcome is ignored.
    assert jq.mark_succeeded(factory, slow, {"who": "slow"}, now=clock()) is False
    assert jq.mark_failed(factory, slow, "late", retryable=True, now=clock()) is jq.JobFinalState.LOST
    row = load(factory, job_id)
    assert (row.status, row.locked_by, row.result) == ("PROCESSING", "fast-worker", None)

    assert jq.mark_succeeded(factory, fast, {"who": "fast"}, now=clock()) is True
    assert load(factory, job_id).result == {"who": "fast"}


# --------------------------------------------------------------------------- concurrency


def test_concurrent_workers_never_claim_the_same_job(factory: SessionFactory, clock: FakeClock) -> None:
    total, workers = 60, 6
    created = {add_job(factory, clock, f"many-{n}") for n in range(total)}
    barrier = threading.Barrier(workers)
    claimed_by: dict[str, list[uuid.UUID]] = {f"w{n}": [] for n in range(workers)}
    errors: list[BaseException] = []

    def work(name: str) -> None:
        try:
            barrier.wait(timeout=10)
            while True:
                job = claim(factory, clock, name)
                if job is None:
                    return
                claimed_by[name].append(job.id)
        except BaseException as exc:  # reported in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(name,)) for name in claimed_by]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    everything = [job_id for ids in claimed_by.values() for job_id in ids]
    assert len(everything) == total  # nothing claimed twice, nothing lost
    assert set(everything) == created
    assert sum(1 for ids in claimed_by.values() if ids) >= 2  # the work really was shared


def test_a_row_locked_by_one_worker_is_skipped_by_the_other(
    factory: SessionFactory, clock: FakeClock
) -> None:
    first = add_job(factory, clock, "lock-1")
    clock.advance(seconds=1)
    second = add_job(factory, clock, "lock-2")
    clock.advance(seconds=1)

    holder = factory()
    holder.begin()
    locked = holder.execute(
        select(Job.id)
        .where(Job.status == "PENDING")
        .order_by(Job.available_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one()
    assert locked == first  # worker A is in the middle of its claim, the row is locked
    try:
        b = claim(factory, clock, "worker-b")
        assert b is not None and b.id == second  # B neither waits nor takes A's row
        assert claim(factory, clock, "worker-c") is None  # nothing else is free
    finally:
        holder.rollback()
        holder.close()
    assert load(factory, first).status == "PENDING"
