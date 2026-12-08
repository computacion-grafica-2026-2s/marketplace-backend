"""Quotation flow with the catalog: catalog path, worker path, MODEL_NOT_FOUND, retries and cleanup."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.catalog.errors import CatalogUnavailableError
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.service import CatalogService
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import (
    CLEANUP_TEMP_PDF,
    GENERATE_CAD_PDF,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
    WORKER_CAD,
)
from app.infrastructure.job_queue.queue import ClaimedJob
from app.modules.cad import catalog_flow, storage
from app.modules.cad import cleanup as cad_cleanup
from app.modules.quotations.context import WorkflowContext
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import SessionFactory, claim, reload_job, reload_quotation, stored_files
from tests.catalog.conftest import catalog_parameters_of, default_configuration
from tests.catalog.support import POINTER_PATH, Model, pdf_bytes, publish, sha256
from tests.quotations.conftest import FakeClock, new_quotation

EXTERIOR = "EXTERIOR_STUDY"


def exterior_model(session: Session, **overrides: object) -> Model:
    parameters = catalog_parameters_of(session, EXTERIOR)
    return Model("exterior-study", parameters, **overrides)  # type: ignore[arg-type]


def jobs_of(session: Session, quotation_id: uuid.UUID, job_type: str) -> list[Job]:
    session.rollback()
    return list(
        session.scalars(select(Job).where(Job.quotation_id == quotation_id, Job.job_type == job_type))
    )


def _configuration(session: Session, code: str) -> dict[str, Any]:
    if code == "INTERIOR_STUDY":
        return {}  # new_quotation has its own valid configuration for it
    return {"configuration": default_configuration(session, code)}


def calculate(
    session: Session, settings: Settings, clock: FakeClock, worker: QuotationWorker, code: str = EXTERIOR
) -> uuid.UUID:
    quotation = new_quotation(session, settings, clock, code=code, **_configuration(session, code))
    assert worker.run_once() is True  # CALCULATE_QUOTATION
    return quotation.id


def as_claimed(job: Job) -> ClaimedJob:
    return ClaimedJob(
        id=job.id,
        job_type=job.job_type,
        worker_type=job.worker_type,
        idempotency_key=job.idempotency_key,
        payload=dict(job.payload),
        quotation_id=job.quotation_id,
        order_id=None,
        attempts=1,
        max_attempts=job.max_attempts,
        locked_by="backend-worker",
    )


# ------------------------------------------------------------------------------------ catalog path


def test_a_found_combination_skips_the_cad_worker_and_goes_to_email(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    catalog_client: TestClient,
    worker_headers: dict[str, str],
    pdf_dir: Path,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)

    # Calculation finished: GENERATING_CAD, one job, and it is not for the CAD worker.
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_BACKEND
    assert job.payload["source"] == "catalog"
    assert job.payload["catalog"]["pdf"]["sha256"] == sha256(model.pdf)
    assert claim(catalog_client, worker_headers).status_code == 204  # nothing for the CAD worker

    assert catalog_worker.run_once() is True  # resolves the catalog PDF
    assert reload_quotation(session, quotation_id).status == "SENDING_EMAIL"
    assert reload_job(session, job.id).status == "SUCCEEDED"
    assert [j.worker_type for j in jobs_of(session, quotation_id, GENERATE_CAD_PDF)] == [WORKER_BACKEND]

    # Same temp_pdf_ref and checks as a worker PDF: random name in the temp directory, same bytes and hash.
    (email_job,) = jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)
    ref = email_job.payload["temp_pdf_ref"]
    assert storage.is_valid_ref(ref)
    assert [p.name for p in stored_files(pdf_dir)] == [ref]
    assert (pdf_dir / ref).read_bytes() == model.pdf
    assert email_job.payload["pdf_sha256"] == sha256(model.pdf)
    assert email_job.idempotency_key == f"email:{quotation_id}:1"
    assert (pdf_dir / ref).stat().st_mode & 0o777 == 0o600


def test_a_repeated_catalog_job_does_not_duplicate_the_copy_or_the_email(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog: CatalogService,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    publish(store, [exterior_model(session)])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    assert catalog_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    before = [p.name for p in stored_files(pdf_dir)]

    context = WorkflowContext(catalog_worker.factory, cad_settings, clock, catalog)
    outcome = catalog_flow.resolve_catalog_pdf(context, catalog, as_claimed(job))

    assert outcome == {"outcome": "SKIPPED"}
    assert [p.name for p in stored_files(pdf_dir)] == before
    assert len(jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)) == 1
    assert reload_quotation(session, quotation_id).status == "SENDING_EMAIL"


def test_cleanup_deletes_only_the_temporary_copy_never_the_bucket_original(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    snapshot = dict(store.objects)
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    assert catalog_worker.run_once() is True
    (email_job,) = jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)
    ref = email_job.payload["temp_pdf_ref"]
    context = WorkflowContext(catalog_worker.factory, cad_settings, clock)
    cleanup_job = ClaimedJob(
        id=uuid.uuid4(),
        job_type=CLEANUP_TEMP_PDF,
        worker_type=WORKER_BACKEND,
        idempotency_key="cleanup-test",
        payload={"temp_pdf_ref": ref},
        quotation_id=quotation_id,
        order_id=None,
        attempts=1,
        max_attempts=5,
        locked_by="backend-worker",
    )

    assert cad_cleanup.cleanup_temp_pdf(context, cleanup_job)["outcome"] == cad_cleanup.OUTCOME_DELETED
    assert stored_files(pdf_dir) == []
    assert store.objects == snapshot  # the original PDF is still in the bucket
    assert store.objects[model.path("pdf")] == model.pdf

    # The orphan sweep (what removes files nobody references) is also limited to the temp directory.
    sweep = ClaimedJob(**{**cleanup_job.__dict__, "payload": {"sweep": True}})
    cad_cleanup.cleanup_temp_pdf(context, sweep)
    assert store.objects == snapshot


# ---------------------------------------------------------------------------------- MODEL_NOT_FOUND


def test_a_missing_combination_fails_the_quotation_with_model_not_found(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    other = Model("exterior-study", {"unrelated": "x"})  # the template has models, this combination none
    publish(store, [other])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)

    quotation = reload_quotation(session, quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "MODEL_NOT_FOUND")
    assert quotation.completed_at is not None
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []  # nothing for any worker
    assert stored_files(pdf_dir) == []
    (calculation_job,) = jobs_of(session, quotation_id, "CALCULATE_QUOTATION")
    assert calculation_job.status == "FAILED"
    assert "MODEL_NOT_FOUND" in (calculation_job.last_error or "")


# ---------------------------------------------------------------------------------- worker (mock) path


def test_a_template_without_models_keeps_the_cad_worker_flow(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    catalog_client: TestClient,
    worker_headers: dict[str, str],
) -> None:
    publish(store, [exterior_model(session)])  # the manifest only knows exterior-study
    quotation_id = calculate(session, cad_settings, clock, catalog_worker, code="INTERIOR_STUDY")

    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD
    assert "source" not in job.payload and job.payload["output"] == {"format": "PDF"}
    claimed = claim(catalog_client, worker_headers)
    assert claimed.status_code == 200 and claimed.json()["job_id"] == str(job.id)


def test_an_empty_catalog_keeps_the_cad_worker_flow(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    catalog_worker: QuotationWorker,
) -> None:
    # No current.json yet: nothing published, so every product still goes to the CAD worker.
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD


def test_with_the_catalog_disabled_nothing_changes(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    plain_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    assert GENERATE_CAD_PDF not in plain_worker.job_types  # the job types of the worker are as before
    quotation_id = calculate(session, cad_settings, clock, plain_worker)
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD
    assert plain_worker.run_once() is False  # the backend worker does not take CAD jobs
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"


def test_the_backend_worker_handles_catalog_jobs_only_when_the_catalog_is_on(
    catalog_worker: QuotationWorker, plain_worker: QuotationWorker
) -> None:
    assert GENERATE_CAD_PDF in catalog_worker.job_types
    assert GENERATE_CAD_PDF not in plain_worker.job_types


# ---------------------------------------------------------------------------------- failures and retries


def test_a_bucket_outage_on_the_pdf_is_retried_and_then_succeeds(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    store.fail(model.path("pdf"), CatalogUnavailableError())

    assert catalog_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.attempts) == ("PENDING", 1)  # retryable: back in the queue
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"
    assert stored_files(pdf_dir) == []

    store.fail(model.path("pdf"), None)
    clock.advance(minutes=30)
    assert catalog_worker.run_once() is True
    assert reload_job(session, job.id).status == "SUCCEEDED"
    assert reload_quotation(session, quotation_id).status == "SENDING_EMAIL"
    assert len(jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)) == 1


def test_a_wrong_sha256_is_not_retried_and_fails_the_quotation(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    tampered = bytearray(model.pdf)
    tampered[-3] ^= 0x01  # same size, other bytes
    store.put(model.path("pdf"), bytes(tampered))

    assert catalog_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.status == "FAILED" and job.attempts == 1
    assert job.last_error == "CATALOG_INTEGRITY"
    quotation = reload_quotation(session, quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "CAD_GENERATION_FAILED")
    assert stored_files(pdf_dir) == []
    assert jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL) == []


def test_a_missing_object_fails_the_quotation_without_retry(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    del store.objects[model.path("pdf")]

    assert catalog_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.last_error) == ("FAILED", "CATALOG_OBJECT_NOT_FOUND")
    assert reload_quotation(session, quotation_id).failure_reason == "CAD_GENERATION_FAILED"


def test_a_file_that_is_not_a_pdf_is_refused(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    model = exterior_model(session, pdf=b"not a pdf document at all")
    publish(store, [model])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)

    assert catalog_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.last_error) == ("FAILED", "CATALOG_PDF_INVALID")
    assert stored_files(pdf_dir) == []


def test_a_pdf_above_the_size_limit_is_refused_before_download(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    factory: SessionFactory,
    pdf_dir: Path,
) -> None:
    model = exterior_model(session, pdf=pdf_bytes("x" * 500))
    publish(store, [model])
    small = cad_settings.model_copy(update={"CAD_MAX_PDF_BYTES": 100})
    catalog = CatalogService(store, clock=clock)
    worker = QuotationWorker(factory, small, worker_id="w", clock=clock, jitter=lambda: 0.0, catalog=catalog)
    quotation_id = calculate(session, small, clock, worker)
    store.reads.clear()

    assert worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.last_error) == ("FAILED", "CATALOG_PDF_TOO_LARGE")
    assert model.path("pdf") not in store.reads


def test_a_manifest_outage_during_calculation_is_retried(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
) -> None:
    publish(store, [exterior_model(session)])
    store.fail(POINTER_PATH, CatalogUnavailableError())
    quotation = new_quotation(
        session, cad_settings, clock, code=EXTERIOR, configuration=default_configuration(session, EXTERIOR)
    )
    assert catalog_worker.run_once() is True

    (calculation,) = jobs_of(session, quotation.id, "CALCULATE_QUOTATION")
    assert (calculation.status, calculation.attempts) == ("PENDING", 1)
    assert reload_quotation(session, quotation.id).status == "CALCULATING"

    store.fail(POINTER_PATH, None)
    clock.advance(minutes=30)
    assert catalog_worker.run_once() is True
    assert reload_quotation(session, quotation.id).status == "GENERATING_CAD"
