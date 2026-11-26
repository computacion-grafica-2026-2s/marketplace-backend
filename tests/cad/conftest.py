"""Fixtures and helpers of the CAD coordination tests (internal API, storage, cleanup)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import get_session
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import GENERATE_CAD_PDF
from app.main import API_PREFIX, create_app
from app.modules.authentication import tokens
from app.modules.quotations.models import Quotation
from app.modules.users.models import User
from app.workers.quotation_worker import QuotationWorker

# The fixtures of the quotation tests (template database, clock, sessions) are shared.
from tests.quotations.conftest import (  # noqa: F401
    FakeClock,
    clock,
    db_url,
    engine,
    factory,
    make_user,
    new_quotation,
    session,
    template_db_url,
)

INTERNAL = f"{API_PREFIX}/internal/cad"
WORKER_KEY = "test-worker-key"
SessionFactory = sessionmaker[Session]


@pytest.fixture
def pdf_dir(tmp_path: Path) -> Path:
    """A directory that does not exist yet (the backend creates it)."""
    return tmp_path / "var" / "pdfs"


@pytest.fixture
def cad_settings(settings: Settings, pdf_dir: Path) -> Settings:
    return settings.model_copy(update={"CAD_TEMP_DIRECTORY": pdf_dir})


def build_client(
    settings: Settings, factory: SessionFactory, clock: FakeClock
) -> Generator[TestClient, None, None]:
    app = create_app(settings)
    app.state.clock = clock

    def override() -> Iterator[Session]:
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def client(cad_settings: Settings, factory: SessionFactory, clock: FakeClock) -> Iterator[TestClient]:
    yield from build_client(cad_settings, factory, clock)


@pytest.fixture
def worker_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {WORKER_KEY}"}


@pytest.fixture
def worker(factory: SessionFactory, cad_settings: Settings, clock: FakeClock) -> QuotationWorker:
    return QuotationWorker(factory, cad_settings, worker_id="backend-worker", clock=clock, jitter=lambda: 0.0)


def user_headers(settings: Settings, user: User) -> dict[str, str]:
    token, _ = tokens.create_access_token(
        settings.APP_SECRET_KEY.get_secret_value(), user_id=user.id, role=user.role
    )
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------------------------------ helpers


def minimal_pdf(text: str = "one") -> bytes:
    return f"%PDF-1.4\n1 0 obj\n<< /Title ({text}) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n".encode()


def make_cad_job(
    session: Session,
    settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    user: User | None = None,
) -> tuple[Quotation, Job]:
    """A calculated quotation (GENERATING_CAD) with its pending CAD job."""
    quotation = new_quotation(session, settings, clock, user)
    assert worker.run_once() is True
    session.expire_all()
    session.rollback()
    return quotation, cad_job_of(session, quotation.id)


def cad_job_of(session: Session, quotation_id: uuid.UUID) -> Job:
    session.rollback()
    return session.scalars(
        select(Job).where(Job.quotation_id == quotation_id, Job.job_type == GENERATE_CAD_PDF)
    ).one()


def reload_job(session: Session, job_id: uuid.UUID) -> Job:
    session.rollback()
    session.expire_all()
    return session.scalars(select(Job).where(Job.id == job_id)).one()


def reload_quotation(session: Session, quotation_id: uuid.UUID) -> Quotation:
    session.rollback()
    session.expire_all()
    return session.scalars(select(Quotation).where(Quotation.id == quotation_id)).one()


def claim(
    client: TestClient,
    headers: dict[str, str],
    worker_id: str = "cad-1",
    versions: tuple[str, ...] = ("1.0",),
) -> Any:
    return client.post(
        f"{INTERNAL}/jobs/claim",
        json={"worker_id": worker_id, "supported_contract_versions": list(versions)},
        headers=headers,
    )


def result_document(
    job_id: uuid.UUID | str,
    pdf: bytes | None = None,
    *,
    error: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "contract_version": "1.0",
        "job_id": str(job_id),
        "success": error is None,
        "metadata": {
            "worker_id": "cad-1",
            "worker_version": "0.1.0",
            "started_at": "2026-11-25T09:00:00Z",
            "finished_at": "2026-11-25T09:01:00Z",
        },
    }
    if error is None:
        content = pdf if pdf is not None else minimal_pdf()
        document["pdf"] = {"size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    else:
        document["error"] = error
    document.update(overrides)
    return document


def failure(
    category: str = "TIMEOUT", retryable: bool = True, message: str = "Inventor timed out"
) -> dict[str, Any]:
    return {"category": category, "message": message, "retryable": retryable}


def post_result(
    client: TestClient,
    headers: dict[str, str],
    job_id: uuid.UUID | str,
    document: dict[str, Any] | str,
    pdf: bytes | None = None,
    filename: str = "drawing.pdf",
) -> Any:
    text = document if isinstance(document, str) else json.dumps(document)
    files: dict[str, Any] = {"result": (None, text)}
    if pdf is not None:
        files["pdf"] = (filename, pdf, "application/pdf")
    return client.post(f"{INTERNAL}/jobs/{job_id}/result", files=files, headers=headers)


def stored_files(directory: Path) -> list[Path]:
    return sorted(directory.iterdir()) if directory.exists() else []
