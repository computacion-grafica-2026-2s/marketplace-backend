"""Claim, contract negotiation, heartbeat and recovery of abandoned CAD jobs."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue.models import Job
from app.modules.cad import service
from app.modules.cad.contract import CONTRACT_DIRECTORY
from app.modules.quotations import state_machine as sm
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import (
    INTERNAL,
    SessionFactory,
    claim,
    make_cad_job,
    reload_job,
    reload_quotation,
)
from tests.quotations.conftest import FakeClock


def test_no_job_gives_204(client: TestClient, worker_headers: dict[str, str]) -> None:
    response = claim(client, worker_headers)
    assert response.status_code == 204
    assert response.content == b""


def test_claim_returns_a_valid_payload_and_moves_job_and_quotation(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_CAD
    response = claim(client, worker_headers, worker_id="cad-7")
    assert response.status_code == 200
    payload = response.json()
    schema = json.loads((CONTRACT_DIRECTORY / "cad-job.schema.json").read_text())
    assert list(Draft202012Validator(schema).iter_errors(payload)) == []
    assert payload["job_id"] == str(job.id)
    assert payload["quotation_id"] == str(quotation.id)
    assert payload["contract_version"] == "1.0"
    assert payload == job.payload
    claimed = reload_job(session, job.id)
    assert (claimed.status, claimed.attempts, claimed.locked_by) == ("PROCESSING", 1, "cad-7")
    assert claimed.locked_at == clock()
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_PDF
    assert claim(client, worker_headers).status_code == 204  # nothing left for a second worker


def test_the_minor_version_may_differ_but_the_major_must_match(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    with caplog.at_level("WARNING", logger="app.cad"):
        response = claim(client, worker_headers, versions=("2.0", "0.9"))
    assert response.status_code == 204
    assert any("contract version" in r.getMessage() for r in caplog.records)
    waiting = reload_job(session, job.id)
    assert (waiting.status, waiting.attempts, waiting.locked_by) == ("PENDING", 0, None)
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_CAD
    assert claim(client, worker_headers, versions=("2.0", "1.7")).status_code == 200


def test_an_incompatible_job_does_not_block_a_compatible_one_behind_it(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    _, old = make_cad_job(session, cad_settings, clock, worker)
    session.execute(
        update(Job).where(Job.id == old.id).values(payload={**old.payload, "contract_version": "2.0"})
    )
    session.commit()
    clock.advance(seconds=1)
    _, newer = make_cad_job(session, cad_settings, clock, worker)
    response = claim(client, worker_headers, versions=("1.0",))
    assert response.status_code == 200
    assert response.json()["job_id"] == str(newer.id)
    assert reload_job(session, old.id).status == "PENDING"


def test_a_stored_payload_that_breaks_the_schema_fails_the_job_and_the_quotation(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    broken = {**job.payload, "product": {"code": "lower", "template_id": "../x", "template_version": ""}}
    session.execute(update(Job).where(Job.id == job.id).values(payload=broken))
    session.commit()
    assert claim(client, worker_headers).status_code == 204
    failed = reload_job(session, job.id)
    assert (failed.status, failed.last_error) == ("FAILED", "CAD_PAYLOAD_INVALID")
    reloaded = reload_quotation(session, quotation.id)
    assert (reloaded.status, reloaded.failure_reason) == (sm.FAILED, "CAD_PAYLOAD_INVALID")


def test_a_payload_for_another_job_is_invalid(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    other = {**job.payload, "job_id": str(uuid.uuid4())}
    session.execute(update(Job).where(Job.id == job.id).values(payload=other))
    session.commit()
    assert claim(client, worker_headers).status_code == 204
    assert reload_quotation(session, quotation.id).failure_reason == "CAD_PAYLOAD_INVALID"


def test_a_job_whose_quotation_is_not_waiting_is_failed_and_the_next_one_is_served(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    stale_quotation, stale = make_cad_job(session, cad_settings, clock, worker)
    session.execute(update(Quotation).where(Quotation.id == stale_quotation.id).values(status=sm.EXPIRED))
    session.commit()
    clock.advance(seconds=1)
    _, fresh = make_cad_job(session, cad_settings, clock, worker)
    response = claim(client, worker_headers)
    assert response.json()["job_id"] == str(fresh.id)
    assert reload_job(session, stale.id).status == "FAILED"
    assert reload_quotation(session, stale_quotation.id).status == sm.EXPIRED  # left alone


def test_a_failure_in_the_quotation_step_leaves_the_job_pending(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claim and quotation move in one transaction: a failure after the claim rolls the claim back."""
    quotation, job = make_cad_job(session, cad_settings, clock, worker)

    def explode(*_: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(sm, "transition", explode)
    assert claim(client, worker_headers).status_code == 500
    monkeypatch.undo()
    after = reload_job(session, job.id)
    assert (after.status, after.attempts, after.locked_by, after.locked_at) == ("PENDING", 0, None, None)
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_CAD
    assert claim(client, worker_headers).status_code == 200  # and a retry works


def test_a_requeued_job_is_claimed_again_with_the_quotation_already_moved(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    assert claim(client, worker_headers, "dead-worker").status_code == 200
    clock.advance(seconds=cad_settings.CAD_JOB_LOCK_TIMEOUT_SECONDS + 1)
    assert worker.recover().requeued == (job.id,)
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_PDF
    again = claim(client, worker_headers, "cad-2")
    assert again.status_code == 200
    reclaimed = reload_job(session, job.id)
    assert (reclaimed.attempts, reclaimed.locked_by) == (2, "cad-2")
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_PDF


# ------------------------------------------------------------------------------- concurrency


def test_concurrent_claims_never_hand_out_the_same_job(
    cad_settings: Settings,
    factory: SessionFactory,
    session: Session,
    clock: FakeClock,
    worker: QuotationWorker,
) -> None:
    jobs = [make_cad_job(session, cad_settings, clock, worker)[1].id for _ in range(5)]
    ctx = WorkflowContext(factory, cad_settings, clock)
    workers = 12
    barrier = threading.Barrier(workers)

    def run(index: int) -> str | None:
        barrier.wait()
        payload = service.claim_job(ctx, f"cad-{index}", ["1.0"])
        return None if payload is None else str(payload["job_id"])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, range(workers)))
    handed_out = [r for r in results if r is not None]
    assert len(handed_out) == len(set(handed_out)) == 5
    assert set(handed_out) == {str(j) for j in jobs}
    for job_id in jobs:
        assert reload_job(session, job_id).attempts == 1


# ---------------------------------------------------------------------------------- heartbeat


def heartbeat(client: TestClient, headers: dict[str, str], job_id: uuid.UUID, worker_id: str) -> Any:
    return client.post(f"{INTERNAL}/jobs/{job_id}/heartbeat", json={"worker_id": worker_id}, headers=headers)


def test_heartbeat_extends_the_lock_so_the_job_survives_the_timeout(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    _, job = make_cad_job(session, cad_settings, clock, worker)
    assert claim(client, worker_headers, "cad-1").status_code == 200
    started = clock()
    clock.advance(minutes=25)
    response = heartbeat(client, worker_headers, job.id, "cad-1")
    assert response.status_code == 200
    expires = response.json()["lock_expires_at"]
    assert expires == (clock() + timedelta(seconds=cad_settings.CAD_JOB_LOCK_TIMEOUT_SECONDS)).isoformat()
    assert reload_job(session, job.id).locked_at == clock() != started
    clock.advance(minutes=25)  # 50 minutes after the claim, 25 after the heartbeat
    assert worker.recover().requeued == ()
    assert reload_job(session, job.id).status == "PROCESSING"
    clock.advance(minutes=6)  # now more than 30 minutes without a heartbeat
    assert worker.recover().requeued == (job.id,)


def test_heartbeat_rejects_another_worker_and_jobs_that_are_not_processing(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    _, job = make_cad_job(session, cad_settings, clock, worker)
    pending = heartbeat(client, worker_headers, job.id, "cad-1")
    assert pending.status_code == 409
    assert pending.json()["error"]["code"] == "CAD_LOCK_NOT_HELD"
    claim(client, worker_headers, "cad-1")
    clock.advance(minutes=5)
    stranger = heartbeat(client, worker_headers, job.id, "cad-2")
    assert stranger.status_code == 409
    assert reload_job(session, job.id).locked_at != clock()  # not extended
    assert heartbeat(client, worker_headers, uuid.uuid4(), "cad-1").status_code == 404


def test_heartbeat_does_not_work_for_a_backend_job(
    client: TestClient,
    session: Session,
    worker: QuotationWorker,
    factory: SessionFactory,
    clock: FakeClock,
    worker_headers: dict[str, str],
) -> None:
    from app.infrastructure.job_queue import queue as jq
    from app.infrastructure.job_queue.policy import CLEANUP_TEMP_PDF, WORKER_BACKEND

    with factory() as s, s.begin():
        job_id = jq.enqueue(
            s, job_type=CLEANUP_TEMP_PDF, worker_type=WORKER_BACKEND, idempotency_key="k", now=clock()
        ).job_id
    jq.claim_next(
        factory, worker_type=WORKER_BACKEND, job_types=[CLEANUP_TEMP_PDF], worker_id="b", now=clock()
    )
    assert heartbeat(client, worker_headers, job_id, "b").status_code == 404


# ------------------------------------------------------------------------------ lock timeout


def test_a_job_abandoned_by_a_dead_worker_returns_to_pending_after_the_cad_timeout(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    assert claim(client, worker_headers, "dies").status_code == 200
    # Longer than the 10 minutes of backend jobs, shorter than the 30 minutes of CAD jobs: still held.
    clock.advance(minutes=29)
    assert worker.recover().requeued == ()
    assert reload_job(session, job.id).status == "PROCESSING"
    clock.advance(minutes=2)
    assert worker.recover().requeued == (job.id,)
    pending = reload_job(session, job.id)
    assert (pending.status, pending.locked_by, pending.locked_at) == ("PENDING", None, None)
    assert claim(client, worker_headers, "alive").json()["job_id"] == str(job.id)
    assert reload_quotation(session, quotation.id).status == sm.GENERATING_PDF


def test_the_cad_lock_timeout_is_configurable(
    cad_settings: Settings,
    factory: SessionFactory,
    session: Session,
    clock: FakeClock,
    pdf_dir: Path,
    worker_headers: dict[str, str],
) -> None:
    short = cad_settings.model_copy(update={"CAD_JOB_LOCK_TIMEOUT_SECONDS": 60})
    short_worker = QuotationWorker(factory, short, worker_id="b", clock=clock, jitter=lambda: 0.0)
    _, job = make_cad_job(session, short, clock, short_worker)
    service.claim_job(WorkflowContext(factory, short, clock), "x", ["1.0"])
    clock.advance(seconds=61)
    assert short_worker.recover().requeued == (job.id,)


def test_a_cad_job_that_keeps_dying_ends_dead_and_fails_the_quotation_safely(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation, job = make_cad_job(session, cad_settings, clock, worker)
    for _ in range(job.max_attempts):
        assert claim(client, worker_headers, "dies").status_code == 200
        clock.advance(seconds=cad_settings.CAD_JOB_LOCK_TIMEOUT_SECONDS + 1)
        outcome = worker.recover()
    assert outcome.dead == (job.id,)
    assert reload_job(session, job.id).status == "DEAD"
    reloaded = reload_quotation(session, quotation.id)
    assert (reloaded.status, reloaded.failure_reason) == (sm.FAILED, "CAD_GENERATION_FAILED")
