"""The quotation worker: job routing, periodic expiry, stubs, the main loop and graceful SIGTERM."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock, utc_now
from app.core.config import Settings
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import (
    CALCULATE_QUOTATION,
    CLEANUP_TEMP_PDF,
    EXPIRE_QUOTATIONS,
    GENERATE_CAD_PDF,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
)
from app.modules.quotations import state_machine as sm
from app.modules.quotations.models import Quotation
from app.workers.quotation_worker import EXPIRY_BUCKET_SECONDS, QuotationWorker
from tests import db_utils
from tests.quotations.conftest import FakeClock, make_user, new_quotation

SessionFactory = sessionmaker[Session]
REPO_ROOT = Path(__file__).resolve().parents[2]


def make_worker(factory: SessionFactory, settings: Settings, clock: FakeClock) -> QuotationWorker:
    return QuotationWorker(factory, settings, worker_id="w", clock=clock, jitter=lambda: 0.0)


def enqueue(
    factory: SessionFactory, clock: Clock, job_type: str, key: str, payload: dict[str, Any] | None = None
) -> uuid.UUID:
    with factory() as s, s.begin():
        return jq.enqueue(
            s,
            job_type=job_type,
            worker_type=WORKER_BACKEND,
            idempotency_key=key,
            payload=payload,
            now=clock(),
        ).job_id


def job_row(factory: SessionFactory, job_id: uuid.UUID) -> Job:
    with factory() as s:
        return s.scalars(select(Job).where(Job.id == job_id)).one()


def set_status(
    session: Session,
    quotation_id: uuid.UUID,
    status: str,
    expires_at_offset: timedelta | None = None,
    clock: FakeClock | None = None,
) -> None:
    values: dict[str, Any] = {"status": status}
    if expires_at_offset is not None and clock is not None:
        values["created_at"] = clock() - timedelta(days=30)  # expires_at must stay after created_at
        values["expires_at"] = clock() + expires_at_offset
    session.execute(update(Quotation).where(Quotation.id == quotation_id).values(**values))
    session.commit()


# --------------------------------------------------------------------------- routing


def test_the_worker_supports_exactly_the_documented_job_types(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    worker = make_worker(factory, settings, clock)
    # GENERATE_CAD_PDF is always registered: a catalog job left after CATALOG_ENABLED went off fails cleanly
    assert set(worker.job_types) == {
        CALCULATE_QUOTATION,
        CLEANUP_TEMP_PDF,
        EXPIRE_QUOTATIONS,
        GENERATE_CAD_PDF,
    }
    assert worker.run_once() is False  # empty queue


def test_the_worker_ignores_job_types_it_does_not_implement(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    job_id = enqueue(factory, clock, SEND_QUOTATION_EMAIL, "email:x:1")
    assert make_worker(factory, settings, clock).run_once() is False
    assert job_row(factory, job_id).status == "PENDING"


def test_cleanup_temp_pdf_runs_the_real_handler(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    job_id = enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:1", {"sweep": True})
    assert make_worker(factory, settings, clock).run_once() is True
    job = job_row(factory, job_id)
    assert (job.status, job.result) == ("SUCCEEDED", {"outcome": "SWEPT", "removed": 0})


def test_a_later_task_can_register_the_real_cleanup_handler(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    worker = make_worker(factory, settings, clock)
    seen: list[str] = []

    def real(job: jq.ClaimedJob) -> dict[str, Any]:
        seen.append(job.idempotency_key)
        return {"outcome": "REAL"}

    worker.register(CLEANUP_TEMP_PDF, real)
    job_id = enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:2")
    assert worker.run_once() is True
    assert seen == ["cleanup:2"] and job_row(factory, job_id).result == {"outcome": "REAL"}


def test_unexpected_handler_errors_are_retried_and_only_the_class_name_is_stored(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    worker = make_worker(factory, settings, clock)

    def broken(_job: jq.ClaimedJob) -> dict[str, Any]:
        raise ValueError("address Calle 1 # 2-3 leaked")

    worker.register(CLEANUP_TEMP_PDF, broken)
    job_id = enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:3")
    assert worker.run_once() is True
    job = job_row(factory, job_id)
    assert (job.status, job.attempts, job.last_error) == ("PENDING", 1, "ValueError")
    assert job.available_at == clock() + timedelta(minutes=5)  # CLEANUP_TEMP_PDF: base 5 min


def test_a_non_retryable_error_fails_the_job_at_once(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    worker = make_worker(factory, settings, clock)

    def refuse(_job: jq.ClaimedJob) -> dict[str, Any]:
        raise jq.NonRetryableJobError("DATA_PROBLEM: cannot be fixed by a retry")

    worker.register(CLEANUP_TEMP_PDF, refuse)
    job_id = enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:4")
    worker.run_once()
    job = job_row(factory, job_id)
    assert (job.status, job.attempts, job.last_error) == (
        "FAILED",
        1,
        "DATA_PROBLEM: cannot be fixed by a retry",
    )


# --------------------------------------------------------------------------- periodic expiry


def test_the_periodic_expiry_job_is_enqueued_once_per_five_minute_bucket(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    worker = make_worker(factory, settings, clock)
    assert worker.schedule_periodic() is True
    assert worker.schedule_periodic() is False  # same bucket
    clock.advance(seconds=EXPIRY_BUCKET_SECONDS - 1 - (int(clock().timestamp()) % EXPIRY_BUCKET_SECONDS))
    assert worker.schedule_periodic() is False  # still the same bucket
    clock.advance(seconds=1)
    assert worker.schedule_periodic() is True  # next bucket
    with factory() as s:
        keys = sorted(s.scalars(select(Job.idempotency_key).where(Job.job_type == EXPIRE_QUOTATIONS)))
    first = int(clock().timestamp()) // EXPIRY_BUCKET_SECONDS
    assert keys == [f"expire:{first - 1}", f"expire:{first}"]


def test_two_workers_enqueue_one_expiry_job_per_bucket(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    assert make_worker(factory, settings, clock).schedule_periodic() is True
    assert make_worker(factory, settings, clock).schedule_periodic() is False  # key already exists
    with factory() as s:
        assert len(list(s.scalars(select(Job).where(Job.job_type == EXPIRE_QUOTATIONS)))) == 1


def test_the_expiry_job_expires_only_what_the_state_machine_allows(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    owner = make_user(session)
    past, future = timedelta(minutes=-1), timedelta(days=1)
    expect: dict[str, str] = {}
    cases = [
        ("sent_due", "SENT", past, "EXPIRED"),
        ("sending_due", "SENDING_EMAIL", past, "EXPIRED"),
        ("sent_not_due", "SENT", future, "SENT"),
        ("pending_due", "PENDING", past, "PENDING"),
        ("generating_due", "GENERATING_CAD", past, "GENERATING_CAD"),
        ("accepted_due", "ACCEPTED", past, "ACCEPTED"),
        ("failed_due", "FAILED", past, "FAILED"),
    ]
    ids: dict[str, uuid.UUID] = {}
    for label, status, offset, expected in cases:
        quotation = new_quotation(session, settings, clock, owner)
        set_status(session, quotation.id, status, offset, clock)
        ids[label] = quotation.id
        expect[label] = expected

    worker = make_worker(factory, settings, clock)
    worker.schedule_periodic()
    with factory() as s, s.begin():  # the calculation jobs of the quotations above are not of interest
        s.execute(
            update(Job)
            .where(Job.job_type == CALCULATE_QUOTATION)
            .values(available_at=clock() + timedelta(days=9))
        )
    assert worker.run_once() is True  # the hourly cleanup sweep was queued first
    assert worker.run_once() is True  # the expiry job
    with factory() as s:
        statuses = {label: s.get(Quotation, qid) for label, qid in ids.items()}
    assert {label: q.status for label, q in statuses.items() if q} == expect
    assert statuses["sent_due"] is not None and statuses["sent_due"].completed_at == clock()
    expiry = next(job for job in _jobs(factory) if job.job_type == EXPIRE_QUOTATIONS)
    assert (expiry.status, expiry.result) == ("SUCCEEDED", {"expired": 2})

    # Running the sweep again finds nothing: idempotent.
    clock.advance(seconds=EXPIRY_BUCKET_SECONDS)
    worker.schedule_periodic()
    assert worker.run_once() is True
    again = [job for job in _jobs(factory) if job.job_type == EXPIRE_QUOTATIONS and job.status == "SUCCEEDED"]
    assert sorted(job.result["expired"] for job in again) == [0, 2]  # type: ignore[index]


def _jobs(factory: SessionFactory) -> list[Job]:
    with factory() as s:
        return list(s.scalars(select(Job)))


def test_every_status_change_of_the_expiry_job_goes_through_the_state_machine(
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quotation = new_quotation(session, settings, clock)
    set_status(session, quotation.id, "SENT", timedelta(minutes=-1), clock)
    seen: list[tuple[str, str]] = []
    original = sm.transition

    def spy(row: Any, new: str) -> None:
        seen.append((row.status, new))
        original(row, new)

    monkeypatch.setattr("app.modules.quotations.expiry.sm.transition", spy)
    worker = make_worker(factory, settings, clock)
    worker.schedule_periodic()
    with factory() as s, s.begin():
        s.execute(
            update(Job)
            .where(Job.job_type == CALCULATE_QUOTATION)
            .values(available_at=clock() + timedelta(days=9))
        )
    while worker.run_once():  # the hourly cleanup sweep and the expiry job
        pass
    assert seen == [("SENT", "EXPIRED")]


# --------------------------------------------------------------------------- main loop


def test_run_forever_processes_jobs_and_stops_when_asked(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    fast = settings.model_copy(update={"WORKER_POLL_INTERVAL_SECONDS": 0.05})
    worker = QuotationWorker(factory, fast, worker_id="loop")
    job_id = enqueue(factory, utc_now, CLEANUP_TEMP_PDF, "loop:1", {"sweep": True})
    stop = threading.Event()
    thread = threading.Thread(target=worker.run_forever, args=(stop,))
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and job_row(factory, job_id).status != "SUCCEEDED":
            time.sleep(0.05)
        assert job_row(factory, job_id).status == "SUCCEEDED"
        with factory() as s:  # the loop also queued the periodic expiry job
            assert s.scalars(select(Job).where(Job.job_type == EXPIRE_QUOTATIONS)).first() is not None
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_run_forever_recovers_stuck_jobs(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    job_id = enqueue(factory, clock, CLEANUP_TEMP_PDF, "stuck:1", {"sweep": True})
    claimed = jq.claim_next(
        factory, worker_type=WORKER_BACKEND, job_types=[CLEANUP_TEMP_PDF], worker_id="dead", now=clock()
    )
    assert claimed is not None
    clock.advance(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    worker = make_worker(factory, settings, clock)
    assert worker.recover().requeued == (job_id,)
    assert worker.run_once() is True
    assert job_row(factory, job_id).status == "SUCCEEDED"


@pytest.mark.parametrize("module", ["app.main", "app.workers.quotation_worker"])
def test_entry_points_register_every_table_so_job_foreign_keys_resolve(module: str) -> None:
    """In a fresh process, ``jobs`` must be able to resolve its foreign keys to quotations and orders
    (the unit tests import every model, a real process only imports what its entry point uses)."""
    code = (
        f"import {module}\n"
        "from app.infrastructure.job_queue.models import Job\n"
        "print(sorted(fk.column.table.name for fk in Job.__table__.foreign_keys))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['orders', 'quotations']"


def test_sigterm_stops_the_worker_process_gracefully(db_url: URL, session: Session) -> None:
    """Run the real entry point, wait until it has processed a job, send SIGTERM, expect exit code 0."""
    factory = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)
    with factory() as s, s.begin():
        job_id = jq.enqueue(
            s,
            job_type=CLEANUP_TEMP_PDF,
            worker_type=WORKER_BACKEND,
            idempotency_key="sigterm:1",
            payload={"sweep": True},
        ).job_id
    env = {
        **os.environ,
        "APP_ENV": "test",
        "APP_SECRET_KEY": "test-secret-not-for-production-use-only",
        "APP_BASE_URL": "http://localhost:3000",
        "CORS_ALLOWED_ORIGINS": "http://localhost:3000",
        "DATABASE_URL": db_utils.render(db_url),
        "EMAIL_HOST": "localhost",
        "EMAIL_PORT": "1025",
        "EMAIL_FROM": "quotations@example.invalid",
        "CAD_WORKER_API_KEY": "test-worker-key",
        "WORKER_POLL_INTERVAL_SECONDS": "0.1",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "app.workers.quotation_worker"],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and job_row(factory, job_id).status != "SUCCEEDED":
            assert process.poll() is None, "the worker exited early"
            time.sleep(0.1)
        if job_row(factory, job_id).status != "SUCCEEDED":
            process.kill()
            output = process.communicate(timeout=10)[0]
            pytest.fail(f"the job was not processed. Worker output:\n{output}")
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == 0
    finally:
        if process.poll() is None:
            process.kill()
    output = process.stdout.read() if process.stdout else ""
    assert "stopping after the current job" in output and "stopped" in output
