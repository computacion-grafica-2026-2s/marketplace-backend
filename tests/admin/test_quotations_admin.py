"""Admin quotation review: list, detail, and recalculation of REQUIRES_REVIEW quotations."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue.models import Job
from app.modules.quotations.models import Quotation
from app.workers.quotation_worker import QuotationWorker
from tests.quotations.conftest import DESTINATION, make_user, new_quotation

from .conftest import ADMIN, FakeClock, audit_count, audit_rows, product_id

NO_RATE = {**DESTINATION, "country_code": "BR", "city": "Sao Paulo"}  # no transport rate is seeded for BR


def reload(session: Session, quotation_id: Any) -> Quotation:
    session.rollback()
    session.expire_all()
    row = session.get(Quotation, quotation_id)
    assert row is not None
    return row


def jobs_of(session: Session, quotation_id: Any, job_type: str = "CALCULATE_QUOTATION") -> list[Job]:
    session.rollback()
    return list(
        session.scalars(
            select(Job)
            .where(Job.quotation_id == quotation_id, Job.job_type == job_type)
            .order_by(Job.created_at, Job.idempotency_key)
        )
    )


def put_rate(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    payload = {"country_code": "BR", "duration_days": "6", "price": "20", "currency": "USD", **body}
    return client.put(f"{ADMIN}/transport-rates", json=payload, headers=headers)


# --------------------------------------------------------------------------- recalculation
def test_recalculation_after_the_missing_transport_rate_is_supplied(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    admin_user: Any,
    customer: Any,
) -> None:
    quotation = new_quotation(session, cad_settings, clock, customer, destination=NO_RATE)
    assert worker.run_once() is True
    row = reload(session, quotation.id)
    assert row.status == "REQUIRES_REVIEW"
    assert row.estimate_status == "UNAVAILABLE"
    assert row.failure_reason == "ESTIMATE_UNAVAILABLE"
    assert row.estimated_delivery_date is None
    assert row.total_price is None

    # The review queue shows it, with the reason, the schedule summary and the finished first job.
    detail = client.get(f"{ADMIN}/quotations/{quotation.id}", headers=admin_headers).json()
    assert detail["status"] == "REQUIRES_REVIEW"
    assert detail["failure_reason"] == "ESTIMATE_UNAVAILABLE"
    assert detail["schedule"]["estimate_status"] == "UNAVAILABLE"
    assert detail["schedule"]["total_days"] is None
    assert detail["schedule"]["transport_match"] == "NONE"
    assert any("ransport" in name for name in detail["schedule"]["unknown_nodes"])
    assert detail["schedule"]["known_lower_bound_days"] is not None
    assert [(j["job_type"], j["status"]) for j in detail["jobs"]] == [("CALCULATE_QUOTATION", "SUCCEEDED")]

    review = client.get(
        f"{ADMIN}/quotations", params={"status": "REQUIRES_REVIEW"}, headers=admin_headers
    ).json()
    assert [item["id"] for item in review["items"]] == [str(quotation.id)]

    # Supply the missing rate through the admin API, then recalculate.
    assert put_rate(client, admin_headers).status_code == 200
    clock.advance(seconds=5)
    response = client.post(f"{ADMIN}/quotations/{quotation.id}/recalculate", headers=admin_headers)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "REQUIRES_REVIEW"  # still, until the worker picks the job up
    queued = jobs_of(session, quotation.id)
    assert [j.idempotency_key for j in queued] == [f"calc:{quotation.id}:1", f"calc:{quotation.id}:2"]
    assert queued[1].status == "PENDING"
    assert queued[1].payload["run"] == 2
    assert queued[1].worker_type == "BACKEND"

    audit = audit_rows(session, "QUOTATION", quotation.id)
    assert len(audit) == 1
    assert audit[0].action == "QUOTATION_RECALCULATION_REQUESTED"
    assert audit[0].actor_user_id == admin_user.id
    assert audit[0].before_value == {"status": "REQUIRES_REVIEW", "run": 1}
    assert audit[0].after_value == {"status": "REQUIRES_REVIEW", "run": 2}

    # A second request while the first job is queued would only duplicate it.
    twice = client.post(f"{ADMIN}/quotations/{quotation.id}/recalculate", headers=admin_headers)
    assert twice.status_code == 409
    assert twice.json()["error"]["code"] == "RECALCULATION_PENDING"
    assert len(jobs_of(session, quotation.id)) == 2

    # The real handler: a delivered estimate and the next step.
    assert worker.run_once() is True
    row = reload(session, quotation.id)
    assert row.status == "GENERATING_CAD", row.failure_reason
    assert row.estimate_status == "AVAILABLE"
    assert row.estimated_delivery_date is not None
    assert row.total_price is not None
    assert row.failure_reason is None
    assert row.assumptions_snapshot is not None
    assert row.assumptions_snapshot["run"] == 2
    assert row.assumptions_snapshot["transport"]["match"] == "COUNTRY_DEFAULT"
    assert row.assumptions_snapshot["transport"]["duration_days"] == "6"
    assert [j.status for j in jobs_of(session, quotation.id)] == ["SUCCEEDED", "SUCCEEDED"]
    cad = jobs_of(session, quotation.id, "GENERATE_CAD_PDF")
    assert len(cad) == 1
    assert cad[0].status == "PENDING"

    # Not recalculable any more.
    again = client.post(f"{ADMIN}/quotations/{quotation.id}/recalculate", headers=admin_headers)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "INVALID_STATUS"


def test_recalculation_after_the_missing_lead_time_is_supplied(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    customer: Any,
) -> None:
    """The chair wood has no stock, so the chair needs a procurement node: an unknown lead time means an
    unavailable estimate until the admin supplies it."""
    materials = client.get(f"{ADMIN}/materials", params={"page_size": 100}, headers=admin_headers).json()[
        "items"
    ]
    chair_wood = next(m for m in materials if m["code"] == "WOOD_CHAIR")
    assert (
        client.patch(
            f"{ADMIN}/materials/{chair_wood['id']}",
            json={"procurement_lead_time_days": None},
            headers=admin_headers,
        ).status_code
        == 200
    )

    quotation = new_quotation(session, cad_settings, clock, customer)
    assert worker.run_once() is True
    assert reload(session, quotation.id).status == "REQUIRES_REVIEW"

    assert (
        client.patch(
            f"{ADMIN}/materials/{chair_wood['id']}",
            json={"procurement_lead_time_days": "4"},
            headers=admin_headers,
        ).status_code
        == 200
    )
    assert (
        client.post(f"{ADMIN}/quotations/{quotation.id}/recalculate", headers=admin_headers).status_code
        == 202
    )
    assert worker.run_once() is True
    row = reload(session, quotation.id)
    assert row.status == "GENERATING_CAD", row.failure_reason
    assert row.estimate_status == "AVAILABLE"
    assert row.estimated_delivery_date is not None
    # procurement 4 + chair fabrication 3 = 7 (longer than the 5 day table), then 1 + 1 + 3: 12 working days
    assert str(row.estimated_total_duration) == "12.00"


def test_recalculate_run_number_increments_each_time(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    customer: Any,
) -> None:
    quotation = new_quotation(session, cad_settings, clock, customer, destination=NO_RATE)
    assert worker.run_once() is True
    for expected_run in (2, 3):
        # data is still missing: each recalculation ends in REQUIRES_REVIEW again
        assert (
            client.post(f"{ADMIN}/quotations/{quotation.id}/recalculate", headers=admin_headers).status_code
            == 202
        )
        assert worker.run_once() is True
        assert reload(session, quotation.id).status == "REQUIRES_REVIEW"
        keys = [j.idempotency_key for j in jobs_of(session, quotation.id)]
        assert keys[-1] == f"calc:{quotation.id}:{expected_run}"
    assert len(jobs_of(session, quotation.id)) == 3


@pytest.mark.parametrize(
    "status",
    [
        "PENDING",
        "CALCULATING",
        "GENERATING_CAD",
        "GENERATING_PDF",
        "SENDING_EMAIL",
        "SENT",
        "ACCEPTED",
        "EXPIRED",
        "FAILED",
    ],
)
def test_recalculation_is_refused_for_every_other_status(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    customer: Any,
    status: str,
) -> None:
    quotation = new_quotation(session, cad_settings, clock, customer)
    session.execute(
        text("UPDATE quotations SET status = :s WHERE id = :id"), {"s": status, "id": quotation.id}
    )
    session.commit()
    count = audit_count(session)
    jobs = len(jobs_of(session, quotation.id))
    response = client.post(f"{ADMIN}/quotations/{quotation.id}/recalculate", headers=admin_headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATUS"
    assert audit_count(session) == count
    assert len(jobs_of(session, quotation.id)) == jobs


def test_recalculate_unknown_quotation_is_404(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post(
        f"{ADMIN}/quotations/00000000-0000-0000-0000-000000000001/recalculate", headers=admin_headers
    )
    assert response.status_code == 404


# ------------------------------------------------------------------------------- list and detail
def test_list_filters_pagination_and_privacy(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
) -> None:
    alice = make_user(session, "Alice")
    bob = make_user(session, "Bob")
    made = []
    for owner, code in ((alice, "INTERIOR_STUDY"), (bob, "INTERIOR_STUDY"), (alice, "EXTERIOR_TABLE_3D")):
        clock.advance(hours=1)
        configuration = (
            {"table_width": 1200, "wood_finish": "oak"}
            if code == "INTERIOR_STUDY"
            else {"forma": "rectangular", "capacidad": "6", "sombrilla": "abierta", "acabado": "madera"}
        )
        made.append(
            new_quotation(session, cad_settings, clock, owner, code=code, configuration=configuration)
        )
    assert worker.run_once() is True  # the oldest becomes GENERATING_CAD

    everything = client.get(f"{ADMIN}/quotations", headers=admin_headers).json()
    assert everything["total"] == 3
    assert [item["id"] for item in everything["items"]] == [str(q.id) for q in reversed(made)]  # newest first
    item = everything["items"][0]
    assert set(item) == {
        "id",
        "user_id",
        "user_email",
        "product_id",
        "product_code",
        "product_name",
        "status",
        "estimate_status",
        "total_price",
        "estimated_delivery_date",
        "destination_country_code",
        "failure_reason",
        "created_at",
        "updated_at",
        "expires_at",
    }
    assert item["user_email"] == alice.email

    def ids(**params: Any) -> list[str]:
        body = client.get(f"{ADMIN}/quotations", params=params, headers=admin_headers).json()
        return [i["id"] for i in body["items"]]

    assert ids(user_id=str(alice.id)) == [str(made[2].id), str(made[0].id)]
    assert ids(user_id=str(bob.id)) == [str(made[1].id)]
    assert ids(product_id=str(product_id(session, "EXTERIOR_TABLE_3D"))) == [str(made[2].id)]
    assert ids(status="GENERATING_CAD") == [str(made[0].id)]
    assert ids(status="PENDING") == [str(made[2].id), str(made[1].id)]
    first = made[0].created_at
    assert ids(created_from=(first + timedelta(minutes=30)).isoformat()) == [str(made[2].id), str(made[1].id)]
    assert ids(created_to=(first + timedelta(minutes=30)).isoformat()) == [str(made[0].id)]
    assert ids(created_from=first.isoformat(), created_to=(first + timedelta(hours=1)).isoformat()) == [
        str(made[0].id)
    ]
    assert ids(created_from="2026-11-25") == [
        str(q.id) for q in reversed(made)
    ]  # a date without a zone is UTC
    page = client.get(f"{ADMIN}/quotations", params={"page": 2, "page_size": 2}, headers=admin_headers).json()
    assert (page["page"], page["page_size"], page["total"], len(page["items"])) == (2, 2, 3, 1)
    assert (
        client.get(f"{ADMIN}/quotations", params={"status": "NOPE"}, headers=admin_headers).status_code == 422
    )

    # the detail carries no destination, name, configuration secrets or job payloads
    detail = client.get(f"{ADMIN}/quotations/{made[0].id}", headers=admin_headers).json()
    serialized = str(detail)
    for private in ("Calle 1", "Bogota", "110111", "payload", "client_idempotency_key", alice.name):
        assert private not in serialized, private
    assert "destination" not in detail
    assert detail["price_breakdown"]
    assert detail["total_price"]["currency"] == "USD"
    assert detail["schedule"]["total_days"] == "10"
    assert {j["job_type"] for j in detail["jobs"]} == {"CALCULATE_QUOTATION", "GENERATE_CAD_PDF"}
    assert detail["order_id"] is None
    assert (
        client.get(
            f"{ADMIN}/quotations/00000000-0000-0000-0000-000000000001", headers=admin_headers
        ).status_code
        == 404
    )
