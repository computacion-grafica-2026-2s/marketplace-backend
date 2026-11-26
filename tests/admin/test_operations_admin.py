"""Job monitoring and retry, audit log reader, orders overview and the quotation creation rate limit."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.models import Job
from app.modules.authentication.rate_limit import RateLimiter
from app.modules.orders import confirmation
from tests.orders.conftest import make_confirmable, make_material
from tests.quotations.conftest import DESTINATION, make_user, new_quotation

from .conftest import (
    ADMIN,
    BASE,
    FakeClock,
    SessionFactory,
    audit_count,
    audit_rows,
    build_client,
    new_material,
    product_id,
    user_headers,
)

SECRET = "TOP-SECRET-PERSONAL-DATA"


def make_job(
    session: Session,
    clock: FakeClock,
    *,
    status: str = "PENDING",
    job_type: str = "CALCULATE_QUOTATION",
    worker_type: str = "BACKEND",
    attempts: int = 0,
    last_error: str | None = None,
) -> Job:
    result = job_queue.enqueue(
        session,
        job_type=job_type,
        worker_type=worker_type,
        idempotency_key=f"test:{uuid.uuid4()}",
        payload={"address": SECRET, "token": SECRET},
        now=clock(),
    )
    session.commit()
    values: dict[str, Any] = {"status": status, "attempts": attempts, "last_error": last_error}
    sets = ", ".join(f"{key} = :{key}" for key in values)
    if status == "PROCESSING":
        sets += ", locked_at = :now, locked_by = 'worker-1'"
    elif status in ("DEAD", "FAILED"):
        sets += ", locked_by = 'worker-1', completed_at = :now"
    session.execute(
        text(f"UPDATE jobs SET {sets}, result = CAST(:result AS jsonb) WHERE id = :id"),
        {**values, "result": f'{{"pdf": "{SECRET}"}}', "id": result.job_id, "now": clock()},
    )
    session.commit()
    job = session.get(Job, result.job_id)
    assert job is not None
    session.refresh(job)
    return job


# -------------------------------------------------------------------------------------- jobs
def test_job_list_exposes_only_safe_fields_and_filters(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    quotation = new_quotation(session, client.app.state.settings, clock)  # type: ignore[attr-defined]
    dead = make_job(session, clock, status="DEAD", attempts=3, last_error="DatabaseError")
    cad = make_job(session, clock, job_type="GENERATE_CAD_PDF", worker_type="CAD")
    make_job(session, clock, job_type="CLEANUP_TEMP_PDF", status="SUCCEEDED")

    response = client.get(f"{ADMIN}/jobs", params={"page_size": 100}, headers=admin_headers)
    assert response.status_code == 200
    assert SECRET not in response.text
    assert "payload" not in response.text
    assert '"result"' not in response.text
    body = response.json()
    assert body["total"] == 4
    for item in body["items"]:
        assert set(item) == {
            "id",
            "type",
            "worker_type",
            "status",
            "attempts",
            "max_attempts",
            "available_at",
            "locked_by",
            "last_error",
            "quotation_id",
            "order_id",
            "created_at",
            "updated_at",
            "completed_at",
        }
    by_id = {item["id"]: item for item in body["items"]}
    assert by_id[str(dead.id)]["status"] == "DEAD"
    assert by_id[str(dead.id)]["attempts"] == 3
    assert by_id[str(dead.id)]["last_error"] == "DatabaseError"
    assert by_id[str(dead.id)]["locked_by"] == "worker-1"
    assert any(item["quotation_id"] == str(quotation.id) for item in body["items"])

    def ids(**params: Any) -> set[str]:
        return {
            i["id"] for i in client.get(f"{ADMIN}/jobs", params=params, headers=admin_headers).json()["items"]
        }

    assert ids(status="DEAD") == {str(dead.id)}
    assert ids(job_type="GENERATE_CAD_PDF") == {str(cad.id)}
    assert ids(worker_type="CAD") == {str(cad.id)}
    assert len(ids(worker_type="BACKEND")) == 3
    assert ids(status="DEAD", worker_type="CAD") == set()
    for bad in ({"status": "NOPE"}, {"job_type": "NOPE"}, {"worker_type": "NOPE"}):
        assert client.get(f"{ADMIN}/jobs", params=bad, headers=admin_headers).status_code == 422
    page = client.get(f"{ADMIN}/jobs", params={"page": 2, "page_size": 3}, headers=admin_headers).json()
    assert (page["page"], page["page_size"], page["total"], len(page["items"])) == (2, 3, 4, 1)


@pytest.mark.parametrize("status", ["DEAD", "FAILED"])
def test_retry_resets_a_dead_or_failed_job_and_audits_it(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    clock: FakeClock,
    admin_user: Any,
    status: str,
) -> None:
    job = make_job(session, clock, status=status, attempts=3, last_error="TimeoutError")
    clock.advance(minutes=7)
    response = client.post(f"{ADMIN}/jobs/{job.id}/retry", headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["attempts"], body["last_error"], body["locked_by"]) == (
        "PENDING",
        0,
        None,
        None,
    )
    assert SECRET not in response.text
    session.rollback()
    session.expire_all()
    row = session.get(Job, job.id)
    assert row is not None
    assert row.status == "PENDING"
    assert row.attempts == 0
    assert row.available_at == clock()
    assert row.locked_at is None
    assert row.locked_by is None
    assert row.last_error is None
    assert row.completed_at is None
    assert row.idempotency_key == job.idempotency_key  # the same job, not a copy
    rows = audit_rows(session, "JOB", job.id)
    assert len(rows) == 1
    assert rows[0].action == "JOB_RETRIED"
    assert rows[0].actor_user_id == admin_user.id
    assert rows[0].before_value == {
        "job_type": "CALCULATE_QUOTATION",
        "status": status,
        "attempts": 3,
        "max_attempts": job.max_attempts,
        "last_error": "TimeoutError",
    }
    assert rows[0].after_value == {
        "job_type": "CALCULATE_QUOTATION",
        "status": "PENDING",
        "attempts": 0,
        "max_attempts": job.max_attempts,
        "last_error": None,
    }
    assert SECRET not in str(rows[0].before_value) + str(rows[0].after_value)


@pytest.mark.parametrize("status", ["SUCCEEDED", "PENDING", "PROCESSING"])
def test_retry_is_refused_for_jobs_that_are_not_dead_or_failed(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock, status: str
) -> None:
    job = make_job(session, clock, status=status, attempts=1)
    count = audit_count(session)
    response = client.post(f"{ADMIN}/jobs/{job.id}/retry", headers=admin_headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATUS"
    assert audit_count(session) == count
    session.rollback()
    session.expire_all()
    row = session.get(Job, job.id)
    assert row is not None
    assert (row.status, row.attempts) == (status, 1)


def test_retry_unknown_job_is_404(client: TestClient, admin_headers: dict[str, str]) -> None:
    assert client.post(f"{ADMIN}/jobs/{uuid.uuid4()}/retry", headers=admin_headers).status_code == 404


def test_retried_job_is_claimed_again(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    clock: FakeClock,
    factory: SessionFactory,
) -> None:
    job = make_job(session, clock, status="DEAD", attempts=3, job_type="EXPIRE_QUOTATIONS")
    assert client.post(f"{ADMIN}/jobs/{job.id}/retry", headers=admin_headers).status_code == 200
    claimed = job_queue.claim_next(
        factory, worker_type="BACKEND", job_types=["EXPIRE_QUOTATIONS"], worker_id="w", now=clock()
    )
    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.attempts == 1


# ----------------------------------------------------------------------------------- audit log
def test_audit_log_filters_pagination_and_order(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock, admin_user: Any
) -> None:
    other_admin = make_user(session, "Other")
    other_admin.role = "ADMIN"
    session.commit()
    other_headers = user_headers(client.app.state.settings, other_admin)  # type: ignore[attr-defined]

    first = new_material(client, admin_headers)
    clock.advance(seconds=1)
    second = new_material(client, other_headers)
    clock.advance(seconds=1)
    client.patch(f"{ADMIN}/materials/{first['id']}", json={"name": "Again"}, headers=admin_headers)
    clock.advance(seconds=1)
    client.post(f"{ADMIN}/pricing-parameters", json={"key": "tax_percent", "value": 7}, headers=other_headers)

    everything = client.get(f"{ADMIN}/audit-log", params={"page_size": 100}, headers=admin_headers).json()
    assert everything["total"] == 4
    created = [row["created_at"] for row in everything["items"]]
    assert created == sorted(created, reverse=True)  # newest first
    assert everything["items"][0]["action"] == "PRICING_PARAMETER_ADDED"
    assert everything["items"][-1]["action"] == "MATERIAL_CREATED"
    assert set(everything["items"][0]) == {
        "id",
        "actor_user_id",
        "action",
        "entity_type",
        "entity_id",
        "before_value",
        "after_value",
        "created_at",
    }

    def entries(**params: Any) -> list[dict[str, Any]]:
        body = client.get(f"{ADMIN}/audit-log", params=params, headers=admin_headers).json()
        items: list[dict[str, Any]] = body["items"]
        return items

    assert [e["action"] for e in entries(entity_type="MATERIAL")] == [
        "MATERIAL_UPDATED",
        "MATERIAL_CREATED",
        "MATERIAL_CREATED",
    ]
    assert [e["action"] for e in entries(entity_type="MATERIAL", entity_id=first["id"])] == [
        "MATERIAL_UPDATED",
        "MATERIAL_CREATED",
    ]
    assert [e["entity_id"] for e in entries(entity_id=second["id"])] == [second["id"]]
    assert {e["actor_user_id"] for e in entries(actor=str(admin_user.id))} == {str(admin_user.id)}
    assert len(entries(actor=str(admin_user.id))) == 2
    assert len(entries(actor=str(other_admin.id))) == 2
    assert [e["action"] for e in entries(actor=str(other_admin.id), entity_type="PRICING_PARAMETER")] == [
        "PRICING_PARAMETER_ADDED"
    ]
    assert entries(entity_type="NOTHING") == []
    assert entries(actor=str(uuid.uuid4())) == []

    page1 = client.get(f"{ADMIN}/audit-log", params={"page": 1, "page_size": 3}, headers=admin_headers).json()
    page2 = client.get(f"{ADMIN}/audit-log", params={"page": 2, "page_size": 3}, headers=admin_headers).json()
    assert (page1["total"], len(page1["items"]), len(page2["items"])) == (4, 3, 1)
    assert not {i["id"] for i in page1["items"]} & {i["id"] for i in page2["items"]}
    assert (
        client.get(f"{ADMIN}/audit-log", params={"actor": "nope"}, headers=admin_headers).status_code == 422
    )
    # values hold the change, never credentials
    text_dump = str(everything)
    assert "password" not in text_dump.lower()
    assert "hash" not in text_dump.lower()


# ---------------------------------------------------------------------------------- orders
def test_orders_overview(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    clock: FakeClock,
    customer: Any,
) -> None:
    material = make_material(session, on_hand="10")
    first = make_confirmable(session, clock, customer, [(material, "2")])
    second = make_confirmable(session, clock, customer, [(material, "3")])
    clock.advance(minutes=1)
    one = confirmation.confirm(session, user_id=customer.id, raw_token=first.token, now=clock())
    clock.advance(minutes=1)
    two = confirmation.confirm(session, user_id=customer.id, raw_token=second.token, now=clock())

    listing = client.get(f"{ADMIN}/orders", headers=admin_headers).json()
    assert listing["total"] == 2
    assert [item["id"] for item in listing["items"]] == [str(two.order.id), str(one.order.id)]  # newest first
    item = listing["items"][0]
    assert item["user_id"] == str(customer.id)
    assert item["user_email"] == customer.email
    assert item["status"] == "CONFIRMED"
    assert item["total_price"] == {"amount": "123.45", "currency": "USD"}
    assert "address" not in str(item)

    assert (
        client.patch(
            f"{ADMIN}/orders/{one.order.id}/status", json={"status": "IN_PRODUCTION"}, headers=admin_headers
        ).status_code
        == 200
    )
    in_production = client.get(
        f"{ADMIN}/orders", params={"status": "IN_PRODUCTION"}, headers=admin_headers
    ).json()
    assert [i["id"] for i in in_production["items"]] == [str(one.order.id)]
    assert client.get(f"{ADMIN}/orders", params={"status": "NOPE"}, headers=admin_headers).status_code == 422

    detail = client.get(f"{ADMIN}/orders/{two.order.id}", headers=admin_headers)
    assert detail.status_code == 200
    assert detail.json()["id"] == str(two.order.id)
    assert detail.json()["user_email"] == customer.email
    assert client.get(f"{ADMIN}/orders/{uuid.uuid4()}", headers=admin_headers).status_code == 404
    # the customer endpoints are unchanged
    assert (
        client.get(f"{BASE}/orders", headers={"Authorization": admin_headers["Authorization"]}).json()[
            "total"
        ]
        == 0
    )


# ------------------------------------------------------------------- quotation rate limit
def quotation_body(session: Session) -> dict[str, Any]:
    return {
        "product_id": str(product_id(session, "INTERIOR_STUDY")),
        "configuration": {"table_width": 1200, "wood_finish": "oak"},
        "destination": dict(DESTINATION),
    }


def test_quotation_creation_is_limited_to_ten_per_hour_per_user(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    customer_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    ticks = [0.0]
    client.app.state.rate_limiter = RateLimiter(clock=lambda: ticks[0])  # type: ignore[attr-defined]
    body = quotation_body(session)
    for _ in range(10):
        ticks[0] += 1
        assert client.post(f"{BASE}/quotations", json=body, headers=customer_headers).status_code == 202

    ticks[0] += 1
    blocked = client.post(f"{BASE}/quotations", json=body, headers=customer_headers)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert (
        int(blocked.headers["Retry-After"]) == 3600 - 10
    )  # the oldest request (tick 1) leaves the window at 3601
    session.rollback()
    assert (
        len(list(session.scalars(select(Job.id).where(Job.job_type == "CALCULATE_QUOTATION")))) == 10
    )  # nothing created

    # Other users are not affected, and admins are not exempt.
    other = client.post(f"{BASE}/quotations", json=body, headers=admin_headers)
    assert other.status_code == 202
    for _ in range(9):
        assert client.post(f"{BASE}/quotations", json=body, headers=admin_headers).status_code == 202
    assert client.post(f"{BASE}/quotations", json=body, headers=admin_headers).status_code == 429

    # The window slides: an hour after the first request the customer may create again.
    ticks[0] = 3601.5
    assert client.post(f"{BASE}/quotations", json=body, headers=customer_headers).status_code == 202
    # Reads are not limited.
    assert client.get(f"{BASE}/quotations", headers=customer_headers).status_code == 200


def test_malformed_quotation_bodies_do_not_use_up_the_limit(
    client: TestClient, session: Session, customer_headers: dict[str, str]
) -> None:
    for _ in range(15):
        assert (
            client.post(f"{BASE}/quotations", json={"bogus": 1}, headers=customer_headers).status_code == 422
        )
    assert (
        client.post(f"{BASE}/quotations", json=quotation_body(session), headers=customer_headers).status_code
        == 202
    )


def test_rate_limit_can_be_changed_or_disabled(
    session: Session,
    cad_settings: Settings,
    factory: SessionFactory,
    clock: FakeClock,
    customer: Any,
) -> None:
    headers = user_headers(cad_settings, customer)
    body = quotation_body(session)
    tight = cad_settings.model_copy(update={"QUOTATION_RATE_LIMIT_PER_HOUR": 2})
    generator = build_client(tight, factory, clock)
    c = next(generator)
    try:
        assert [c.post(f"{BASE}/quotations", json=body, headers=headers).status_code for _ in range(3)] == [
            202,
            202,
            429,
        ]
    finally:
        generator.close()
    off = cad_settings.model_copy(update={"QUOTATION_RATE_LIMIT_PER_HOUR": 0})
    generator = build_client(off, factory, clock)
    c = next(generator)
    try:
        assert all(
            c.post(f"{BASE}/quotations", json=body, headers=headers).status_code == 202 for _ in range(12)
        )
    finally:
        generator.close()


def test_default_setting_is_ten(cad_settings: Settings) -> None:
    assert cad_settings.QUOTATION_RATE_LIMIT_PER_HOUR == 10
    assert timedelta(hours=1).total_seconds() == 3600
