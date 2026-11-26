"""Full flow: customer request, calculation, CAD result (internal API), email worker, SENT, cleanup."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue.models import Job
from app.modules.orders.tokens import hash_token
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import claim, minimal_pdf, post_result, result_document, stored_files, user_headers
from tests.notifications.conftest import live_tokens, logs_of, token_in
from tests.quotations.conftest import DESTINATION, FakeClock, make_user, product_by_code


def test_from_the_customer_request_to_a_sent_quotation(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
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

    assert worker.run_once() is True  # CALCULATE_QUOTATION
    claimed = claim(client, worker_headers, "mock-1").json()
    pdf = minimal_pdf("INTERIOR_STUDY table_width=1200")
    result = post_result(
        client, worker_headers, claimed["job_id"], result_document(claimed["job_id"], pdf), pdf
    )
    assert result.status_code == 200
    status = client.get(f"/api/v1/quotations/{quotation_id}/status", headers=customer).json()
    assert status["status"] == "SENDING_EMAIL"
    assert worker.run_once() is False  # the quotation worker does not take the email job

    assert email_worker.run_once() is True
    status = client.get(f"/api/v1/quotations/{quotation_id}/status", headers=customer).json()
    assert (status["status"], status["progress_step"], status["failure_reason"]) == ("SENT", 6, None)

    (message,) = sender.sent
    assert message.to == user.email
    assert message.attachments[0].content == pdf
    raw = token_in(message)
    (live,) = live_tokens(session, uuid.UUID(quotation_id))
    assert bytes(live.token_hash) == hash_token(raw)
    assert [log.status for log in logs_of(session, uuid.UUID(quotation_id))] == ["ACCEPTED"]

    # The queued cleanup job removes the temporary PDF.
    (stored,) = stored_files(pdf_dir)
    assert worker.run_once() is True
    assert stored_files(pdf_dir) == [] and not stored.exists()

    session.rollback()
    statuses = {job.job_type: job.status for job in session.scalars(select(Job)).all()}
    assert statuses == {
        "CALCULATE_QUOTATION": "SUCCEEDED",
        "GENERATE_CAD_PDF": "SUCCEEDED",
        "SEND_QUOTATION_EMAIL": "SUCCEEDED",
        "CLEANUP_TEMP_PDF": "SUCCEEDED",
    }
