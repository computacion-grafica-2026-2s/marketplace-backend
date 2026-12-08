"""Log hygiene (token, links, credentials), the worker loop and job routing between the two workers."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import utc_now
from app.core.config import Settings
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.policy import (
    CALCULATE_QUOTATION,
    CLEANUP_TEMP_PDF,
    EXPIRE_QUOTATIONS,
    GENERATE_CAD_PDF,
    SEND_ORDER_CONFIRMATION_EMAIL,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
)
from app.modules.notifications.models import EmailLog
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker
from tests import db_utils
from tests.cad.conftest import reload_job
from tests.notifications.conftest import Prepared, token_in
from tests.quotations.conftest import FakeClock
from tests.quotations.test_worker import REPO_ROOT, enqueue, job_row

PASSWORD = "smtp-password-must-not-leak"


def everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    return caplog.text + "".join(repr(record.__dict__) for record in caplog.records)


# --------------------------------------------------------------------------- log hygiene


def test_the_raw_token_the_link_and_credentials_never_reach_the_logs(
    prepared: Prepared,
    factory: sessionmaker[Session],
    cad_settings: Settings,
    sender: FakeEmailSender,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pydantic import SecretStr

    settings = cad_settings.model_copy(
        update={"EMAIL_USERNAME": "mailer", "EMAIL_PASSWORD": SecretStr(PASSWORD)}
    )
    worker = EmailWorker(factory, settings, sender, clock=clock, jitter=lambda: 0.0)
    caplog.set_level("DEBUG")
    sender.fail_next(1, retryable=True, error="SMTP 421")  # a failure path and then the success path
    worker.run_once()
    clock.advance(minutes=2)
    worker.run_once()

    message = sender.sent[0]
    token = token_in(message)
    logged = everything_logged(caplog)
    assert len(logged) > 100  # the workers did log something
    assert token not in logged
    assert f"/confirm/{token}" not in logged and "/confirm/" not in logged
    assert PASSWORD not in logged and "mailer" not in logged
    assert message.to not in logged  # recipient addresses stay out of application logs
    assert message.subject not in logged
    assert message.text_body[:60] not in logged
    assert "Total:" not in logged


def test_the_email_log_row_may_hold_the_recipient_but_job_errors_are_safe(
    session: Session, prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender
) -> None:
    sender.fail_next(1, retryable=True, error="timeout")
    email_worker.run_once()
    job = reload_job(session, prepared.job_id)
    log = session.scalars(select(EmailLog)).one()
    assert job.last_error == "retryable: timeout"
    assert log.error_details == "timeout" and "@" in log.recipient


def test_an_unexpected_handler_error_stores_only_the_class_name(
    session: Session, prepared: Prepared, email_worker: EmailWorker, caplog: pytest.LogCaptureFixture
) -> None:
    class Boom(Exception):
        pass

    def explode(_message: Any) -> Any:
        raise Boom("secret@example.com and the token abc")

    email_worker.deps.sender.send = explode  # type: ignore[method-assign,assignment]
    caplog.set_level("DEBUG")
    email_worker.run_once()
    job = reload_job(session, prepared.job_id)
    # send_safely turns a raising sender into a retryable failure with a class-name-only text
    assert job.status == "PENDING" and job.last_error == "retryable: sender error Boom"
    assert "secret@example.com" not in everything_logged(caplog)


# --------------------------------------------------------------------------- routing


def test_the_two_workers_own_disjoint_job_types(
    factory: sessionmaker[Session], cad_settings: Settings, sender: FakeEmailSender, clock: FakeClock
) -> None:
    quotation_worker = QuotationWorker(factory, cad_settings, clock=clock)
    email_worker = EmailWorker(factory, cad_settings, sender, clock=clock)
    assert email_worker.job_types == (SEND_ORDER_CONFIRMATION_EMAIL, SEND_QUOTATION_EMAIL)
    # GENERATE_CAD_PDF is always registered (catalog jobs, worker_type BACKEND), not the CAD worker's
    assert set(quotation_worker.job_types) == {
        CALCULATE_QUOTATION,
        CLEANUP_TEMP_PDF,
        EXPIRE_QUOTATIONS,
        GENERATE_CAD_PDF,
    }
    assert set(quotation_worker.job_types).isdisjoint(email_worker.job_types)


def test_each_worker_claims_only_its_own_job_types(
    factory: sessionmaker[Session], cad_settings: Settings, sender: FakeEmailSender, clock: FakeClock
) -> None:
    quotation_worker = QuotationWorker(factory, cad_settings, worker_id="q", clock=clock, jitter=lambda: 0.0)
    email_worker = EmailWorker(factory, cad_settings, sender, worker_id="e", clock=clock, jitter=lambda: 0.0)
    email_ids = [
        enqueue(factory, clock, SEND_QUOTATION_EMAIL, "email:routing:1"),
        enqueue(factory, clock, SEND_ORDER_CONFIRMATION_EMAIL, "order-email:routing"),
    ]
    quotation_ids = [
        enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:routing", {"sweep": True}),
        enqueue(factory, clock, EXPIRE_QUOTATIONS, "expire:routing"),
    ]

    # The quotation worker runs its two jobs and leaves the email jobs alone.
    while quotation_worker.run_once():
        pass
    assert [job_row(factory, i).status for i in quotation_ids] == ["SUCCEEDED", "SUCCEEDED"]
    assert [(job_row(factory, i).status, job_row(factory, i).attempts) for i in email_ids] == [
        ("PENDING", 0),
        ("PENDING", 0),
    ]

    # More quotation-side work, then the email worker: it runs its two jobs and leaves the other alone.
    later = [
        enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:routing:2", {"sweep": True}),
        enqueue(factory, clock, EXPIRE_QUOTATIONS, "expire:routing:2"),
    ]
    while email_worker.run_once():
        pass
    assert [job_row(factory, i).attempts for i in email_ids] == [1, 1]  # claimed (no data: they end FAILED)
    assert [(job_row(factory, i).status, job_row(factory, i).attempts) for i in later] == [
        ("PENDING", 0),
        ("PENDING", 0),
    ]


def test_each_worker_recovers_only_its_own_stuck_jobs(
    factory: sessionmaker[Session], cad_settings: Settings, sender: FakeEmailSender, clock: FakeClock
) -> None:
    quotation_worker = QuotationWorker(factory, cad_settings, clock=clock)
    email_worker = EmailWorker(factory, cad_settings, sender, clock=clock)
    email_id = enqueue(factory, clock, SEND_QUOTATION_EMAIL, "email:stuck:1")
    cleanup_id = enqueue(factory, clock, CLEANUP_TEMP_PDF, "cleanup:stuck:1", {"sweep": True})
    for job_type in (SEND_QUOTATION_EMAIL, CLEANUP_TEMP_PDF):
        assert (
            jq.claim_next(
                factory, worker_type=WORKER_BACKEND, job_types=[job_type], worker_id="dead", now=clock()
            )
            is not None
        )
    clock.advance(seconds=cad_settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    assert quotation_worker.recover().requeued == (cleanup_id,)
    assert job_row(factory, email_id).status == "PROCESSING"
    assert email_worker.recover().requeued == (email_id,)
    assert job_row(factory, email_id).status == "PENDING"


# --------------------------------------------------------------------------- the loop


def test_the_loop_processes_jobs_and_stops_when_asked(
    factory: sessionmaker[Session], cad_settings: Settings, sender: FakeEmailSender
) -> None:
    fast = cad_settings.model_copy(update={"WORKER_POLL_INTERVAL_SECONDS": 0.05})
    worker = EmailWorker(factory, fast, sender, worker_id="loop")
    job_id = enqueue(factory, utc_now, SEND_ORDER_CONFIRMATION_EMAIL, "order-email:loop")
    stop = threading.Event()
    thread = threading.Thread(target=worker.run_forever, args=(stop,))
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and job_row(factory, job_id).status != "FAILED":
            time.sleep(0.05)
        assert job_row(factory, job_id).status == "FAILED"  # no order: ends at once, not retryable
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_the_loop_recovers_stuck_jobs(
    factory: sessionmaker[Session], cad_settings: Settings, sender: FakeEmailSender, clock: FakeClock
) -> None:
    job_id = enqueue(factory, clock, SEND_ORDER_CONFIRMATION_EMAIL, "order-email:stuck")
    claimed = jq.claim_next(
        factory,
        worker_type=WORKER_BACKEND,
        job_types=[SEND_ORDER_CONFIRMATION_EMAIL],
        worker_id="dead",
        now=clock(),
    )
    assert claimed is not None
    clock.advance(seconds=cad_settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    worker = EmailWorker(factory, cad_settings, sender, clock=clock)
    assert worker.recover().requeued == (job_id,)
    assert worker.run_once() is True


def test_sigterm_stops_the_email_worker_process_gracefully(db_url: URL, session: Session) -> None:
    factory = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)
    with factory() as s, s.begin():
        job_id = jq.enqueue(
            s,
            job_type=SEND_ORDER_CONFIRMATION_EMAIL,
            worker_type=WORKER_BACKEND,
            idempotency_key="order-email:sigterm",
            payload={"order_id": str(uuid.uuid4())},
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
        [sys.executable, "-m", "app.workers.email_worker"],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and job_row(factory, job_id).status != "FAILED":
            assert process.poll() is None, "the worker exited early"
            time.sleep(0.1)
        if job_row(factory, job_id).status != "FAILED":
            process.kill()
            pytest.fail(f"the job was not processed. Worker output:\n{process.communicate(timeout=10)[0]}")
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == 0
    finally:
        if process.poll() is None:
            process.kill()
    output = process.stdout.read() if process.stdout else ""
    assert "stopping after the current job" in output and "stopped" in output


def test_the_email_worker_entry_point_registers_every_table() -> None:
    code = (
        "import app.workers.email_worker\n"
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
