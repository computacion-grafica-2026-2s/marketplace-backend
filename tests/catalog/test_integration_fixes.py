"""Fixes found by the local integration run: non-retryable catalog errors and CATALOG_REQUIRED_TEMPLATES."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.catalog.errors import (
    CatalogAccessError,
    CatalogError,
    CatalogManifestError,
    CatalogMisconfiguredError,
    CatalogUnavailableError,
)
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.service import CatalogService
from app.infrastructure.job_queue.policy import GENERATE_CAD_PDF, WORKER_BACKEND, WORKER_CAD
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import SessionFactory, reload_quotation
from tests.catalog.conftest import default_configuration
from tests.catalog.support import POINTER_PATH, Model, publish
from tests.catalog.test_quotation_flow import EXTERIOR, calculate, exterior_model, jobs_of
from tests.quotations.conftest import FakeClock, new_quotation

ALL_REQUIRED = ["music-box", "exterior-study", "interior-study"]


def worker_requiring(
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    catalog: CatalogService,
    templates: list[str],
) -> QuotationWorker:
    required = settings.model_copy(update={"CATALOG_REQUIRED_TEMPLATES": templates})
    return QuotationWorker(
        factory, required, worker_id="backend-worker", clock=clock, jitter=lambda: 0.0, catalog=catalog
    )


# ---- 1. the bucket refuses us: a clear failure, not 100 s of retries
@pytest.mark.parametrize(
    "error",
    [CatalogAccessError(), CatalogMisconfiguredError(), CatalogManifestError()],
    ids=lambda e: e.code,
)
def test_a_non_retryable_catalog_error_fails_the_quotation_at_once_with_its_code(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    catalog_worker: QuotationWorker,
    error: CatalogError,
) -> None:
    publish(store, [exterior_model(session)])
    store.fail(POINTER_PATH, error)
    quotation = new_quotation(
        session, cad_settings, clock, code=EXTERIOR, configuration=default_configuration(session, EXTERIOR)
    )
    assert catalog_worker.run_once() is True
    stored = reload_quotation(session, quotation.id)
    assert (stored.status, stored.failure_reason) == ("FAILED", error.code)
    assert stored.completed_at is not None
    (calculation,) = jobs_of(session, quotation.id, "CALCULATE_QUOTATION")
    assert (calculation.status, calculation.attempts, calculation.last_error) == ("FAILED", 1, error.code)
    assert jobs_of(session, quotation.id, GENERATE_CAD_PDF) == []
    assert catalog_worker.run_once() is False  # nothing is waiting for a retry


def test_a_retryable_catalog_error_keeps_the_backoff_and_does_not_fail_the_quotation(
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
    assert calculation.available_at > clock()
    stored = reload_quotation(session, quotation.id)
    assert (stored.status, stored.failure_reason) == ("CALCULATING", None)


# ---- 2. CATALOG_REQUIRED_TEMPLATES
def test_a_required_template_without_a_published_catalog_fails_and_never_reaches_the_mock_worker(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    factory: SessionFactory,
    catalog: CatalogService,
) -> None:
    worker = worker_requiring(
        factory, cad_settings, clock, catalog, ALL_REQUIRED
    )  # the bucket has no current.json
    quotation_id = calculate(session, cad_settings, clock, worker)
    stored = reload_quotation(session, quotation_id)
    assert (stored.status, stored.failure_reason) == ("FAILED", "CATALOG_NOT_PUBLISHED")
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []  # no job for the CAD worker either


def test_a_required_template_missing_from_the_manifest_fails_with_model_not_found(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    factory: SessionFactory,
    catalog: CatalogService,
) -> None:
    publish(store, [Model("music-box", {"unrelated": "x"}, key="m", group="cajas_musicales")])
    worker = worker_requiring(factory, cad_settings, clock, catalog, ALL_REQUIRED)
    quotation_id = calculate(session, cad_settings, clock, worker)  # exterior-study has no entry at all
    stored = reload_quotation(session, quotation_id)
    assert (stored.status, stored.failure_reason) == ("FAILED", "MODEL_NOT_FOUND")
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []


def test_a_required_template_with_a_missing_combination_fails_with_model_not_found(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    factory: SessionFactory,
    catalog: CatalogService,
) -> None:
    publish(store, [Model("exterior-study", {"unrelated": "x"})])
    worker = worker_requiring(factory, cad_settings, clock, catalog, ALL_REQUIRED)
    quotation_id = calculate(session, cad_settings, clock, worker)
    assert reload_quotation(session, quotation_id).failure_reason == "MODEL_NOT_FOUND"
    assert jobs_of(session, quotation_id, GENERATE_CAD_PDF) == []


def test_a_required_template_with_its_model_uses_the_catalog(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    factory: SessionFactory,
    catalog: CatalogService,
) -> None:
    publish(store, [exterior_model(session)])
    worker = worker_requiring(factory, cad_settings, clock, catalog, ALL_REQUIRED)
    quotation_id = calculate(session, cad_settings, clock, worker)
    assert reload_quotation(session, quotation_id).status == "GENERATING_CAD"
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_BACKEND


def test_templates_outside_the_list_keep_the_current_behaviour(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    factory: SessionFactory,
    catalog: CatalogService,
) -> None:
    # Nothing published, and only music-box is required: the exterior table still goes to the CAD worker.
    worker = worker_requiring(factory, cad_settings, clock, catalog, ["music-box"])
    quotation_id = calculate(session, cad_settings, clock, worker)
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD


def test_an_empty_list_behaves_as_before(
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    factory: SessionFactory,
    catalog: CatalogService,
) -> None:
    publish(store, [Model("music-box", {"unrelated": "x"}, key="m", group="cajas_musicales")])
    worker = worker_requiring(factory, cad_settings, clock, catalog, [])
    quotation_id = calculate(session, cad_settings, clock, worker)
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert job.worker_type == WORKER_CAD
