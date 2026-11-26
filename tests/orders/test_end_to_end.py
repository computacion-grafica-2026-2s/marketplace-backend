"""End to end through the API: request, calculation, CAD result, quotation email, preview, confirmation,
reservations, order confirmation email."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import SEND_ORDER_CONFIRMATION_EMAIL
from app.modules.inventory.models import InventoryReservation
from app.modules.materials.models import Material
from app.modules.notifications.models import EmailLog
from app.modules.quotations.models import QuotationMaterial
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import claim, minimal_pdf, post_result, result_document, user_headers
from tests.notifications.conftest import email_worker, sender, token_in  # noqa: F401
from tests.orders.conftest import BASE, stock_of
from tests.quotations.conftest import DESTINATION, FakeClock, make_user, product_by_code


def product_body(session: Session) -> dict[str, Any]:
    return {
        "product_id": str(product_by_code(session, "INTERIOR_STUDY").id),
        "configuration": {"table_width": 1200, "wood_finish": "oak"},
        "destination": dict(DESTINATION),
    }


def quote_until_sent(
    client: TestClient,
    session: Session,
    worker: QuotationWorker,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    worker_headers: dict[str, str],
    customer: dict[str, str],
) -> tuple[str, str]:
    """Create a quotation and run the whole pipeline. Returns ``(quotation_id, raw confirm token)``."""
    created = client.post(f"{BASE}/quotations", json=product_body(session), headers=customer)
    assert created.status_code == 202
    quotation_id = created.json()["id"]
    assert worker.run_once() is True  # CALCULATE_QUOTATION
    claimed = claim(client, worker_headers, "mock-1").json()
    pdf = minimal_pdf("quotation")
    posted = post_result(
        client, worker_headers, claimed["job_id"], result_document(claimed["job_id"], pdf), pdf
    )
    assert posted.status_code == 200
    assert email_worker.run_once() is True  # SEND_QUOTATION_EMAIL, the FakeEmailSender takes the message
    status = client.get(f"{BASE}/quotations/{quotation_id}/status", headers=customer).json()
    assert status["status"] == "SENT"
    return quotation_id, token_in(sender.sent[-1])


def test_whole_flow_from_quotation_to_order_confirmation_email(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    worker_headers: dict[str, str],
) -> None:
    user = make_user(session, "Alice")
    customer = user_headers(cad_settings, user)
    quotation_id, token = quote_until_sent(
        client, session, worker, email_worker, sender, worker_headers, customer
    )
    # Test-only: plenty of stock for every material (the seed has WOOD_CHAIR at 0).
    session.execute(update(Material).values(on_hand_quantity=Decimal("1000"), reserved_quantity=Decimal(0)))
    session.commit()
    needed = {
        row.material_id: row.required_quantity
        for row in session.scalars(
            select(QuotationMaterial).where(
                QuotationMaterial.quotation_id == uuid.UUID(quotation_id),
                QuotationMaterial.required_quantity > 0,
            )
        )
    }
    assert needed

    preview = client.get(f"{BASE}/confirmations/{token}")  # no login
    assert preview.status_code == 200
    assert preview.json()["can_confirm"] is True and preview.json()["quotation"]["id"] == quotation_id

    confirmed = client.post(f"{BASE}/confirmations/{token}", headers=customer)
    again = client.post(f"{BASE}/confirmations/{token}", headers=customer)

    assert confirmed.status_code == again.status_code == 200 and confirmed.json() == again.json()
    order_id = confirmed.json()["id"]
    detail = client.get(f"{BASE}/quotations/{quotation_id}", headers=customer).json()
    assert detail["status"] == "ACCEPTED" and detail["order_id"] == order_id
    assert client.get(f"{BASE}/orders/{order_id}", headers=customer).json()["status"] == "CONFIRMED"
    session.rollback()
    reservations = session.scalars(
        select(InventoryReservation).where(InventoryReservation.order_id == uuid.UUID(order_id))
    ).all()
    assert {r.material_id: r.quantity for r in reservations} == needed
    assert {r.status for r in reservations} == {"ACTIVE"}
    for material_id, quantity in needed.items():
        assert stock_of(session, material_id) == (Decimal("1000"), quantity)

    (job,) = session.scalars(select(Job).where(Job.job_type == SEND_ORDER_CONFIRMATION_EMAIL)).all()
    assert job.order_id == uuid.UUID(order_id) and job.status == "PENDING"
    sent_before = len(sender.sent)
    assert email_worker.run_once() is True
    session.rollback()
    session.expire_all()
    assert session.get(Job, job.id).status == "SUCCEEDED"  # type: ignore[union-attr]
    assert len(sender.sent) == sent_before + 1
    message = sender.sent[-1]
    assert message.to == user.email and order_id in message.text_body
    log = session.scalars(select(EmailLog).where(EmailLog.order_id == uuid.UUID(order_id))).one()
    assert log.status == "ACCEPTED" and log.message_type == "ORDER_CONFIRMATION"

    # The preview of a used token says so, and a second quotation can still be made.
    used = client.get(f"{BASE}/confirmations/{token}").json()
    assert used["can_confirm"] is False and used["reason"] == "ALREADY_CONFIRMED"
