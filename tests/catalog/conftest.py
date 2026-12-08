"""Fixtures of the catalog tests that need PostgreSQL: a worker and an app wired to a fake catalog bucket."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.service import CatalogService
from app.modules.configuration import domain, service
from app.modules.products.models import ProductParameter
from app.workers.quotation_worker import QuotationWorker

# Shared fixtures (template database, sessions, clock, cad_settings, pdf_dir, client builder).
from tests.cad.conftest import (  # noqa: F401
    SessionFactory,
    build_client,
    cad_settings,
    pdf_dir,
    user_headers,
    worker_headers,
)
from tests.quotations.conftest import (  # noqa: F401
    FakeClock,
    clock,
    db_url,
    engine,
    factory,
    make_user,
    new_quotation,
    product_by_code,
    session,
    template_db_url,
)


@pytest.fixture
def store() -> FakeCatalogStore:
    return FakeCatalogStore()


@pytest.fixture
def catalog(store: FakeCatalogStore, clock: FakeClock) -> CatalogService:
    return CatalogService(store, manifest_ttl_seconds=60, url_ttl_seconds=900, clock=clock)


@pytest.fixture
def catalog_worker(
    factory: SessionFactory, cad_settings: Settings, clock: FakeClock, catalog: CatalogService
) -> QuotationWorker:
    return QuotationWorker(
        factory, cad_settings, worker_id="backend-worker", clock=clock, jitter=lambda: 0.0, catalog=catalog
    )


@pytest.fixture
def plain_worker(factory: SessionFactory, cad_settings: Settings, clock: FakeClock) -> QuotationWorker:
    """A worker of a deployment with CATALOG_ENABLED=false."""
    return QuotationWorker(factory, cad_settings, worker_id="backend-worker", clock=clock, jitter=lambda: 0.0)


@pytest.fixture
def catalog_client(
    cad_settings: Settings, factory: SessionFactory, clock: FakeClock, catalog: CatalogService
) -> Iterator[TestClient]:
    for client in build_client(cad_settings, factory, clock):
        client.app.state.catalog = catalog  # type: ignore[attr-defined]
        yield client


@pytest.fixture
def disabled_client(
    cad_settings: Settings, factory: SessionFactory, clock: FakeClock
) -> Iterator[TestClient]:
    yield from build_client(cad_settings, factory, clock)


def default_configuration(session: Session, code: str) -> dict[str, Any]:
    """The default value of every parameter of a product (valid by construction, whatever the seed is)."""
    product = product_by_code(session, code)
    rows = session.scalars(select(ProductParameter).where(ProductParameter.product_id == product.id))
    return {row.name: row.default_value for row in rows}


def catalog_parameters_of(
    session: Session, code: str, configuration: dict[str, Any] | None = None
) -> dict[str, str]:
    """The ``parameters`` a manifest entry needs to match this configuration."""
    product = product_by_code(session, code)
    _product, definitions = service.definitions_for(session, product.id)
    result = domain.validate_configuration(
        definitions, default_configuration(session, code) if configuration is None else configuration
    )
    assert result.valid, result.errors
    return domain.catalog_parameters(result.normalized)
