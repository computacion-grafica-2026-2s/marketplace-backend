"""Fixtures of the S3 temporary PDF tests: three services (API, quotation worker, email worker) that share a
fake bucket and no disk."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.service import CatalogService
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.pdf_store.s3 import S3PdfStore
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import (  # noqa: F401
    SessionFactory,
    build_client,
    cad_settings,
    pdf_dir,
    user_headers,
    worker_headers,
)
from tests.catalog.conftest import catalog, store  # noqa: F401
from tests.pdf_store.fake_s3 import FakeS3Client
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

BUCKET = "private-bucket-name"


def s3_settings_for(base: Settings, tmp_path: Path, service: str, **overrides: object) -> Settings:
    """Settings of one service: ``TEMP_PDF_STORE=s3`` and its own (never created) disk directory."""
    update: dict[str, object] = {
        "TEMP_PDF_STORE": "s3",
        "S3_ENDPOINT": AnyHttpUrl("https://storage.example.invalid"),
        "S3_BUCKET": BUCKET,
        "S3_ACCESS_KEY_ID": SecretStr("AKIAEXAMPLEONLY"),
        "S3_SECRET_ACCESS_KEY": SecretStr("secret-example-only"),
        "S3_REGION": "us-east-1",
        "CAD_TEMP_DIRECTORY": tmp_path / "disks" / service,
    }
    update.update(overrides)
    return base.model_copy(update=update)


@pytest.fixture
def s3_client() -> FakeS3Client:
    return FakeS3Client()


@pytest.fixture
def new_store(s3_client: FakeS3Client, cad_settings: Settings) -> Callable[[], S3PdfStore]:
    """Each call is another service's own store object over the same bucket."""

    def build() -> S3PdfStore:
        return S3PdfStore(
            endpoint="https://storage.example.invalid",
            bucket=BUCKET,
            access_key_id="AKIAEXAMPLEONLY",
            secret_access_key="secret-example-only",
            region="us-east-1",
            max_bytes=cad_settings.CAD_MAX_PDF_BYTES,
            client=s3_client,
        )

    return build


@pytest.fixture
def api_settings(cad_settings: Settings, tmp_path: Path) -> Settings:
    return s3_settings_for(cad_settings, tmp_path, "api")


@pytest.fixture
def worker_settings(cad_settings: Settings, tmp_path: Path) -> Settings:
    return s3_settings_for(cad_settings, tmp_path, "quotation-worker")


@pytest.fixture
def mail_settings(cad_settings: Settings, tmp_path: Path) -> Settings:
    return s3_settings_for(cad_settings, tmp_path, "email-worker")


@pytest.fixture
def api(
    api_settings: Settings,
    factory: SessionFactory,
    clock: FakeClock,
    catalog: CatalogService,
    new_store: Callable[[], S3PdfStore],
) -> Iterator[TestClient]:
    for client in build_client(api_settings, factory, clock):
        client.app.state.pdf_store = new_store()  # type: ignore[attr-defined]
        client.app.state.catalog = catalog  # type: ignore[attr-defined]
        yield client


@pytest.fixture
def q_worker(
    factory: SessionFactory,
    worker_settings: Settings,
    clock: FakeClock,
    catalog: CatalogService,
    new_store: Callable[[], S3PdfStore],
) -> QuotationWorker:
    return QuotationWorker(
        factory,
        worker_settings,
        worker_id="backend-worker",
        clock=clock,
        jitter=lambda: 0.0,
        catalog=catalog,
        pdf_store=new_store(),
    )


@pytest.fixture
def sender() -> FakeEmailSender:
    return FakeEmailSender()


@pytest.fixture
def mail_worker(
    factory: sessionmaker[Session],
    mail_settings: Settings,
    sender: FakeEmailSender,
    clock: FakeClock,
    new_store: Callable[[], S3PdfStore],
) -> EmailWorker:
    return EmailWorker(
        factory, mail_settings, sender, worker_id="email-1", clock=clock, jitter=lambda: 0.0, pdfs=new_store()
    )


def seed_catalog_bucket(s3_client: FakeS3Client, catalog_store: FakeCatalogStore) -> dict[str, bytes]:
    """Put the objects of the fake catalog also in the fake bucket (what ``CopyObject`` reads)."""
    for path, data in catalog_store.objects.items():
        s3_client.seed(BUCKET, path, data)
    return dict(catalog_store.objects)
