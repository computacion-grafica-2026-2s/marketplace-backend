"""End to end: quotation through the API, calculation handler, internal CAD API, final states."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue.models import Job
from app.modules.cad.contract import CONTRACT_DIRECTORY
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import (
    claim,
    minimal_pdf,
    post_result,
    result_document,
    stored_files,
    user_headers,
)
from tests.quotations.conftest import DESTINATION, make_user, product_by_code


def test_full_flow_from_the_customer_request_to_sending_email(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    pdf_dir: Path,
) -> None:
    user = make_user(session, "Alice")
    customer = user_headers(cad_settings, user)
    body: dict[str, Any] = {
        "product_id": str(product_by_code(session, "INTERIOR_STUDY").id),
        "configuration": {"table_width": 1200, "wood_finish": "oak"},
        "destination": dict(DESTINATION),
    }
    created = client.post("/api/v1/quotations", json=body, headers=customer)
    assert created.status_code == 202
    quotation_id = created.json()["id"]
    assert created.json()["status"] == "PENDING"

    assert worker.run_once() is True  # CALCULATE_QUOTATION
    status = client.get(f"/api/v1/quotations/{quotation_id}/status", headers=customer).json()
    assert (status["status"], status["progress_step"]) == ("GENERATING_CAD", 3)

    claimed = claim(client, worker_headers, "mock-1")
    assert claimed.status_code == 200
    payload = claimed.json()
    cad_schema = json.loads((CONTRACT_DIRECTORY / "cad-job.schema.json").read_text())
    assert list(Draft202012Validator(cad_schema).iter_errors(payload)) == []
    assert payload["quotation_id"] == quotation_id
    assert payload["product"]["code"] == "INTERIOR_STUDY"
    status = client.get(f"/api/v1/quotations/{quotation_id}/status", headers=customer).json()
    assert (status["status"], status["progress_step"]) == ("GENERATING_PDF", 4)

    pdf = minimal_pdf("INTERIOR_STUDY table_width=1200")
    assert pdf.startswith(b"%PDF-") and pdf.endswith(b"%%EOF\n")
    result = post_result(
        client, worker_headers, payload["job_id"], result_document(payload["job_id"], pdf), pdf
    )
    assert result.status_code == 200

    status = client.get(f"/api/v1/quotations/{quotation_id}/status", headers=customer).json()
    assert (status["status"], status["progress_step"], status["failure_reason"]) == ("SENDING_EMAIL", 5, None)
    (stored,) = stored_files(pdf_dir)
    assert stored.read_bytes() == pdf

    session.rollback()
    jobs = {job.job_type: job for job in session.scalars(select(Job)).all()}
    assert {t: j.status for t, j in jobs.items()} == {
        "CALCULATE_QUOTATION": "SUCCEEDED",
        "GENERATE_CAD_PDF": "SUCCEEDED",
        "SEND_QUOTATION_EMAIL": "PENDING",
    }
    email_schema = json.loads((CONTRACT_DIRECTORY / "send-quotation-email-job.schema.json").read_text())
    email = jobs["SEND_QUOTATION_EMAIL"]
    assert list(Draft202012Validator(email_schema).iter_errors(email.payload)) == []
    assert email.payload["temp_pdf_ref"] == stored.name
    assert email.worker_type == "BACKEND"
    assert email.idempotency_key == f"email:{quotation_id}:1"
    # The temporary PDF is not served anywhere and the customer endpoint shows no file reference.
    assert stored.name not in client.get(f"/api/v1/quotations/{quotation_id}", headers=customer).text
