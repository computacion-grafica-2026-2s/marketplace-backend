"""Quotation flow with the catalog: catalog path, worker path, MODEL_NOT_FOUND, retries and cleanup."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.session import SessionTransaction

from app.core.config import Settings
from app.infrastructure.catalog.errors import CatalogUnavailableError
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.ondemand import (
    FakeOnDemandClient,
    OnDemandModel,
    OnDemandPart,
    OnDemandUnavailableError,
)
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
from app.modules.cad import service as cad_service
from app.modules.quotations.context import WorkflowContext
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import SessionFactory, claim, reload_job, reload_quotation, stored_files
from tests.catalog.conftest import catalog_parameters_of, default_configuration
from tests.catalog.support import POINTER_PATH, Model, pdf_bytes, publish, sha256
from tests.quotations.conftest import FakeClock, new_quotation

EXTERIOR = "EXTERIOR_TABLE_3D"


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


# ----  catalog path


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


# ----  MODEL_NOT_FOUND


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


# ----  worker (mock) path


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
    quotation_id = calculate(session, cad_settings, clock, plain_worker)
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD
    assert plain_worker.run_once() is False  # the backend worker does not take CAD jobs
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"


def test_the_backend_worker_always_handles_catalog_jobs(
    catalog_worker: QuotationWorker, plain_worker: QuotationWorker
) -> None:
    assert GENERATE_CAD_PDF in catalog_worker.job_types
    assert GENERATE_CAD_PDF in plain_worker.job_types  # registered even with the catalog off


# ----  the catalog flag changes with jobs in flight
def test_catalog_on_with_a_catalog_job_in_flight_finishes_it(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
) -> None:
    publish(store, [exterior_model(session)])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    assert catalog_worker.run_once() is True
    assert reload_quotation(session, quotation_id).status == "SENDING_EMAIL"


def test_catalog_turned_off_with_a_catalog_job_in_flight_fails_cleanly(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    plain_worker: QuotationWorker,
    pdf_dir: Path,
) -> None:
    publish(store, [exterior_model(session)])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)  # job queued with the catalog on
    # The deployment restarts with CATALOG_ENABLED=false: the same job is claimed by a worker without catalog.
    assert plain_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.attempts, job.last_error) == ("FAILED", 1, "CATALOG_DISABLED")  # not retried
    quotation = reload_quotation(session, quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "CAD_GENERATION_FAILED")
    assert quotation.completed_at is not None
    pending = [j for j in jobs_of(session, quotation_id, GENERATE_CAD_PDF) if j.status == "PENDING"]
    assert pending == [] and stored_files(pdf_dir) == []
    assert plain_worker.run_once() is False  # nothing left in the queue


def test_catalog_turned_on_with_old_flow_quotations_in_flight_leaves_them_to_the_cad_worker(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    plain_worker: QuotationWorker,
    catalog_worker: QuotationWorker,
    catalog_client: TestClient,
    worker_headers: dict[str, str],
) -> None:
    quotation_id = calculate(session, cad_settings, clock, plain_worker)  # queued with the catalog off
    publish(store, [exterior_model(session)])  # ... and then the catalog is switched on
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD
    assert catalog_worker.run_once() is False  # the backend worker never takes it
    assert reload_job(session, job.id).status == "PENDING"
    claimed = claim(catalog_client, worker_headers)
    assert claimed.status_code == 200 and claimed.json()["job_id"] == str(job.id)


# ----  failures and retries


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


# ----  COMMIT with unknown outcome
def test_a_failure_before_the_commit_deletes_the_copy(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish(store, [exterior_model(session)])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("before the commit")

    monkeypatch.setattr(cad_service, "enqueue_quotation_email", boom)
    assert catalog_worker.run_once() is True
    assert stored_files(pdf_dir) == []  # nothing refers to the copy
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"


def test_a_commit_that_raises_after_applying_keeps_the_copy_and_the_rerun_is_a_no_op(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    pdf_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish(store, [exterior_model(session)])
    quotation_id = calculate(session, cad_settings, clock, catalog_worker)
    real_commit = SessionTransaction.commit
    calls: list[int] = []

    def commit_then_lose_the_answer(self: SessionTransaction, *args: Any, **kwargs: Any) -> None:
        real_commit(self, *args, **kwargs)  # the database applied it...
        # flush() commits an inner sub-transaction through the same method: only the outermost one counts
        if armed and not calls and self.parent is None:
            calls.append(1)
            raise OperationalError("COMMIT", {}, Exception("connection lost"))  # ...but the answer got lost

    real_enqueue = cad_service.enqueue_quotation_email
    armed: list[int] = []

    def enqueue_and_arm(*args: Any, **kwargs: Any) -> Any:
        armed.append(1)  # only the COMMIT of the catalog step loses its answer
        return real_enqueue(*args, **kwargs)

    monkeypatch.setattr(cad_service, "enqueue_quotation_email", enqueue_and_arm)
    monkeypatch.setattr(SessionTransaction, "commit", commit_then_lose_the_answer)
    assert catalog_worker.run_once() is True
    monkeypatch.undo()

    assert reload_quotation(session, quotation_id).status == "SENDING_EMAIL"  # it was applied
    (email_job,) = jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)
    ref = email_job.payload["temp_pdf_ref"]
    assert [p.name for p in stored_files(pdf_dir)] == [ref]  # the copy the email refers to is still there
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.status == "PENDING" and job.attempts == 1  # retried
    clock.advance(minutes=30)
    assert catalog_worker.run_once() is True  # rerun: the quotation moved, so nothing else is created
    assert reload_job(session, job.id).status == "SUCCEEDED"
    assert [p.name for p in stored_files(pdf_dir)] == [ref]
    assert len(jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)) == 1


# ----  on-demand PDF fallback for free interior/exterior measures (Part 4)

INTERIOR = "INTERIOR_DESK_3D"
ONDEMAND_GROUP = "muebles_interior"
ONDEMAND_KEY = "sin-roble-l175-a90"
ONDEMAND_PDF_PATH = f"catalog/ondemand/{ONDEMAND_GROUP}/{ONDEMAND_KEY}.pdf"


def free_interior_configuration(session: Session) -> dict[str, Any]:
    """A valid interior configuration with free measurements that is not a pre-generated combination."""
    return {**default_configuration(session, INTERIOR), "largo": "175", "ancho": "90"}


def interior_model(pdf: bytes) -> OnDemandModel:
    """The on-demand answer the cad-worker returns: GLB path plus the PDF reference it cached in S3."""
    return OnDemandModel(
        group=ONDEMAND_GROUP,
        key=ONDEMAND_KEY,
        glb_path=f"catalog/ondemand/{ONDEMAND_GROUP}/{ONDEMAND_KEY}.glb",
        cached=False,
        parts=(OnDemandPart(name="Tablero_Escritorio", label="Tablero del escritorio"),),
        pdf_path=ONDEMAND_PDF_PATH,
        pdf_size_bytes=len(pdf),
        pdf_sha256=sha256(pdf),
    )


def calculate_free(
    session: Session, settings: Settings, clock: FakeClock, worker: QuotationWorker
) -> uuid.UUID:
    """Calculate a quotation for a free interior measure (largo/ancho not in the manifest)."""
    quotation = new_quotation(
        session, settings, clock, code=INTERIOR, configuration=free_interior_configuration(session)
    )
    assert worker.run_once() is True  # CALCULATE_QUOTATION
    return quotation.id


def ondemand_worker(
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    catalog: CatalogService,
    ondemand: FakeOnDemandClient,
) -> QuotationWorker:
    """A worker with the catalog on AND an on-demand client wired (CAD_ONDEMAND_ENABLED equivalent)."""
    return QuotationWorker(
        factory,
        settings,
        worker_id="backend-worker",
        clock=clock,
        jitter=lambda: 0.0,
        catalog=catalog,
        ondemand=ondemand,
    )


def catalog_worker_requiring_interior(
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    catalog: CatalogService,
) -> QuotationWorker:
    """A worker with the catalog on but NO on-demand client, requiring the interior template.

    This is the Railway shape when on-demand is off: ``interior-study`` is in
    ``CATALOG_REQUIRED_TEMPLATES`` so it never falls back to the CAD worker. A free interior size that is
    not a pre-generated combination therefore fails with ``MODEL_NOT_FOUND`` instead of reaching the CAD
    worker flow.
    """
    required = settings.model_copy(update={"CATALOG_REQUIRED_TEMPLATES": ["interior-study"]})
    return QuotationWorker(
        factory, required, worker_id="backend-worker", clock=clock, jitter=lambda: 0.0, catalog=catalog
    )


def test_a_free_measure_not_in_the_manifest_builds_the_pdf_on_demand_and_reaches_email(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog: CatalogService,
    factory: SessionFactory,
    pdf_dir: Path,
) -> None:
    # The manifest has the template (exterior-study) but no interior free-measure combination.
    publish(store, [exterior_model(session)])
    pdf = pdf_bytes("ondemand")
    store.put(ONDEMAND_PDF_PATH, pdf)  # the cad-worker cached the on-demand PDF in the same bucket
    ondemand = FakeOnDemandClient()
    ondemand.set(
        "interior-study",
        {"largo": "175", "ancho": "90", "cajon": "sin", "acabado": "roble"},
        interior_model(pdf),
    )
    worker = ondemand_worker(factory, cad_settings, clock, catalog, ondemand)
    quotation_id = calculate_free(session, cad_settings, clock, worker)

    # The slow on-demand HTTP build ran during calculation; the job is a BACKEND catalog job built from it.
    assert ondemand.calls == [
        ("interior-study", {"largo": "175", "ancho": "90", "cajon": "sin", "acabado": "roble"})
    ]
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_BACKEND
    assert job.payload["source"] == "catalog"
    assert job.payload["catalog"]["version"] == "ondemand"
    assert job.payload["catalog"]["pdf"] == {
        "path": ONDEMAND_PDF_PATH,
        "size_bytes": len(pdf),
        "sha256": sha256(pdf),
    }

    # resolve_catalog_pdf fetches the on-demand PDF from the bucket and reaches SENDING_EMAIL.
    assert worker.run_once() is True
    assert reload_quotation(session, quotation_id).status == "SENDING_EMAIL"
    assert reload_job(session, job.id).status == "SUCCEEDED"
    (email_job,) = jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)
    ref = email_job.payload["temp_pdf_ref"]
    assert (pdf_dir / ref).read_bytes() == pdf
    assert email_job.payload["pdf_sha256"] == sha256(pdf)


def test_with_on_demand_disabled_a_free_measure_still_fails_with_model_not_found(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog: CatalogService,
    factory: SessionFactory,
    pdf_dir: Path,
) -> None:
    """No on-demand client wired: the free size is still a plain MODEL_NOT_FOUND, never the CAD worker.

    ``interior-study`` is a required template (the Railway shape with ``CAD_ONDEMAND_ENABLED`` off), so the
    missing free combination fails instead of falling back to the CAD worker.
    """
    publish(store, [exterior_model(session)])  # the manifest knows exterior-study, not interior-study
    worker = catalog_worker_requiring_interior(factory, cad_settings, clock, catalog)
    quotation_id = calculate_free(session, cad_settings, clock, worker)

    quotation = reload_quotation(session, quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "MODEL_NOT_FOUND")
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []  # nothing for any worker
    assert stored_files(pdf_dir) == []


def test_a_not_available_on_demand_result_fails_with_model_not_found(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog: CatalogService,
    factory: SessionFactory,
) -> None:
    publish(store, [exterior_model(session)])
    ondemand = FakeOnDemandClient()  # unseeded -> OnDemandModelNotAvailableError for the free measure
    worker = ondemand_worker(factory, cad_settings, clock, catalog, ondemand)
    quotation_id = calculate_free(session, cad_settings, clock, worker)

    quotation = reload_quotation(session, quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "MODEL_NOT_FOUND")
    (calculation_job,) = jobs_of(session, quotation_id, "CALCULATE_QUOTATION")
    assert calculation_job.status == "FAILED" and calculation_job.attempts == 1  # not retried
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []


def test_a_transient_on_demand_failure_is_retried_not_a_permanent_quotation_failure(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog: CatalogService,
    factory: SessionFactory,
) -> None:
    publish(store, [exterior_model(session)])
    pdf = pdf_bytes("ondemand")
    store.put(ONDEMAND_PDF_PATH, pdf)
    params = {"largo": "175", "ancho": "90", "cajon": "sin", "acabado": "roble"}
    ondemand = FakeOnDemandClient()
    ondemand.set("interior-study", params, OnDemandUnavailableError("down"))  # the build is unreachable
    worker = ondemand_worker(factory, cad_settings, clock, catalog, ondemand)
    quotation_id = calculate_free(session, cad_settings, clock, worker)

    (calculation_job,) = jobs_of(session, quotation_id, "CALCULATE_QUOTATION")
    assert (calculation_job.status, calculation_job.attempts) == ("PENDING", 1)  # retried, not DEAD
    assert reload_quotation(session, quotation_id).status == "CALCULATING"  # not FAILED

    ondemand.set("interior-study", params, interior_model(pdf))  # the service recovers
    clock.advance(minutes=30)
    assert worker.run_once() is True
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_BACKEND and job.payload["catalog"]["version"] == "ondemand"


def test_the_music_box_is_never_built_on_demand(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog: CatalogService,
    factory: SessionFactory,
) -> None:
    """A music-box combination missing from the manifest fails with MODEL_NOT_FOUND, never on-demand."""
    publish(store, [Model("music-box", {"unrelated": "x"})])  # the template has models, not this combination
    ondemand = FakeOnDemandClient(default=interior_model(pdf_bytes("should-not-be-used")))
    worker = ondemand_worker(factory, cad_settings, clock, catalog, ondemand)
    quotation_id = calculate(session, cad_settings, clock, worker, code="MUSIC_BOX_3D")

    quotation = reload_quotation(session, quotation_id)
    assert (quotation.status, quotation.failure_reason) == ("FAILED", "MODEL_NOT_FOUND")
    assert ondemand.calls == []  # the music box template is not on the on-demand allowlist
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []
