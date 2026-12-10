"""Quotation endpoints: creation, atomicity, idempotency key, ownership, reads and the end-to-end path."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import get_session
from app.infrastructure.job_queue import queue as job_queue_module
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CALCULATE_QUOTATION, WORKER_BACKEND
from app.main import API_PREFIX, create_app
from app.modules.authentication import tokens
from app.modules.quotations import service as quotation_service
from app.modules.quotations.models import Quotation
from app.modules.users.models import User
from app.workers.quotation_worker import QuotationWorker
from tests.quotations.conftest import (
    DESTINATION,
    FakeClock,
    create_request,
    make_user,
    product_by_code,
    set_stock,
    stock_snapshot,
)

QUOTATIONS = f"{API_PREFIX}/quotations"
SessionFactory = sessionmaker[Session]


@pytest.fixture
def client(settings: Settings, factory: SessionFactory, clock: FakeClock) -> Iterator[TestClient]:
    app = create_app(settings)
    app.state.clock = clock

    def override() -> Iterator[Session]:
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def headers_for(settings: Settings, user: User) -> dict[str, str]:
    token, _ = tokens.create_access_token(
        settings.APP_SECRET_KEY.get_secret_value(), user_id=user.id, role=user.role
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def user(session: Session) -> User:
    return make_user(session, "Alice")


@pytest.fixture
def auth(settings: Settings, user: User) -> dict[str, str]:
    return headers_for(settings, user)


def body(session: Session, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "product_id": str(product_by_code(session, "INTERIOR_STUDY").id),
        "configuration": {"table_width": 1200, "wood_finish": "oak"},
        "destination": dict(DESTINATION),
    }
    payload.update(overrides)
    return payload


def counts(factory: SessionFactory) -> tuple[int, int]:
    with factory() as s:
        quotations = s.scalar(select(func.count()).select_from(Quotation)) or 0
        jobs = s.scalar(select(func.count()).select_from(Job)) or 0
    return quotations, jobs


def error(response: Any) -> dict[str, Any]:
    payload: dict[str, Any] = response.json()["error"]
    return payload


# --------------------------------------------------------------------------- POST /quotations


def test_create_returns_202_and_stores_quotation_and_job(
    client: TestClient,
    session: Session,
    factory: SessionFactory,
    auth: dict[str, str],
    user: User,
    clock: FakeClock,
) -> None:
    response = client.post(QUOTATIONS, json=body(session), headers=auth)
    assert response.status_code == 202
    status = response.json()
    assert set(status) == {"id", "status", "progress_step", "failure_reason", "expires_at", "updated_at"}
    assert (status["status"], status["progress_step"], status["failure_reason"]) == ("PENDING", 1, None)

    with factory() as s:
        row = s.scalars(select(Quotation)).one()
        job = s.scalars(select(Job)).one()
    assert str(row.id) == status["id"] and row.user_id == user.id
    assert row.status == "PENDING" and row.estimate_status == "PENDING"
    # Settings are captured at creation: 7 days (QUOTATION_VALIDITY_DAYS) and USD (DEFAULT_CURRENCY).
    assert (row.validity_days, row.currency) == (7, "USD")
    assert row.created_at == clock() and row.expires_at == clock() + timedelta(days=7)
    assert row.configuration == {"has_drawer": False, "table_width": "1200", "wood_finish": "oak"}
    assert row.destination == {**DESTINATION, "region_code": None}
    assert (row.destination_country_code, row.destination_region_code) == ("CO", None)
    assert row.total_price is None and row.pricing_snapshot is None
    assert (job.job_type, job.worker_type, job.status) == (CALCULATE_QUOTATION, WORKER_BACKEND, "PENDING")
    assert job.idempotency_key == f"calc:{row.id}:1" and job.quotation_id == row.id
    assert job.max_attempts == 3
    assert "client_idempotency_key" not in job.payload


def test_create_requires_authentication(client: TestClient, session: Session) -> None:
    response = client.post(QUOTATIONS, json=body(session))
    assert response.status_code == 401 and error(response)["code"] == "UNAUTHENTICATED"
    assert client.get(QUOTATIONS).status_code == 401


@pytest.mark.parametrize(
    "extra",
    [
        {"price": "1.00"},
        {"total_price": 1},
        {"quantity": 3},
        {"status": "SENT"},
        {"estimated_delivery_date": "2026-01-01"},
        {"production_schedule_snapshot": {}},
        {"user_id": str(uuid.uuid4())},
        {"currency": "EUR"},
    ],
)
def test_client_cannot_send_price_quantity_status_or_schedule(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str], extra: dict[str, Any]
) -> None:
    response = client.post(QUOTATIONS, json={**body(session), **extra}, headers=auth)
    assert response.status_code == 422
    assert error(response)["code"] == "VALIDATION_FAILED"
    assert any(next(iter(extra)) in d["field"] for d in error(response)["details"])
    assert counts(factory) == (0, 0)


def test_extra_destination_fields_are_rejected(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    destination = {**DESTINATION, "price": "1"}
    assert (
        client.post(QUOTATIONS, json=body(session, destination=destination), headers=auth).status_code == 422
    )
    assert counts(factory) == (0, 0)


def test_configuration_errors_are_returned_per_parameter(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    configuration = {"table_width": 5000, "wood_finish": "plastic", "bogus": 1}
    response = client.post(QUOTATIONS, json=body(session, configuration=configuration), headers=auth)
    assert response.status_code == 422
    detail = error(response)
    assert detail["code"] == "VALIDATION_FAILED" and detail["correlation_id"]
    issues = {d["field"]: d["issue"] for d in detail["details"]}
    assert issues["body.configuration.table_width"].startswith("OUT_OF_RANGE:")
    assert issues["body.configuration.wood_finish"].startswith("INVALID_OPTION:")
    assert issues["body.configuration.bogus"].startswith("UNKNOWN_PARAMETER:")
    assert counts(factory) == (0, 0)


def test_a_missing_required_parameter_is_reported(
    client: TestClient, session: Session, auth: dict[str, str]
) -> None:
    response = client.post(QUOTATIONS, json=body(session, configuration={"table_width": 1200}), headers=auth)
    assert response.status_code == 422
    assert {d["field"]: d["issue"].split(":")[0] for d in error(response)["details"]} == {
        "body.configuration.wood_finish": "REQUIRED"
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("country_code", "co"),
        ("country_code", "COL"),
        ("country_code", "C1"),
        ("country_code", ""),
        ("city", "c" * 121),
        ("city", ""),
        ("postal_code", "1" * 21),
        ("address_line", "a" * 201),
        ("address_line", "   "),
        ("region_code", "r" * 21),
    ],
)
def test_destination_is_validated(
    client: TestClient,
    session: Session,
    factory: SessionFactory,
    auth: dict[str, str],
    field: str,
    value: str,
) -> None:
    destination = {**DESTINATION, field: value}
    response = client.post(QUOTATIONS, json=body(session, destination=destination), headers=auth)
    assert response.status_code == 422
    assert f"body.destination.{field}" in {d["field"] for d in error(response)["details"]}
    assert counts(factory) == (0, 0)


def test_destination_limits_are_inclusive_and_region_is_optional(
    client: TestClient, session: Session, auth: dict[str, str]
) -> None:
    destination = {
        "country_code": "CO",
        "region_code": "ANT",
        "city": "c" * 120,
        "postal_code": "1" * 20,
        "address_line": "a" * 200,
    }
    assert (
        client.post(QUOTATIONS, json=body(session, destination=destination), headers=auth).status_code == 202
    )
    missing = {k: v for k, v in DESTINATION.items() if k != "city"}
    assert client.post(QUOTATIONS, json=body(session, destination=missing), headers=auth).status_code == 422


def test_unknown_inactive_and_component_products_are_404(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    for product_id in (uuid.uuid4(), product_by_code(session, "TABLE").id):
        response = client.post(
            QUOTATIONS, json=body(session, product_id=str(product_id), configuration={}), headers=auth
        )
        assert response.status_code == 404 and error(response)["code"] == "NOT_FOUND"
    music = product_by_code(session, "MUSIC_BOX_3D")
    music.is_active = False
    session.commit()
    response = client.post(
        QUOTATIONS, json=body(session, product_id=str(music.id), configuration={}), headers=auth
    )
    assert response.status_code == 404
    assert counts(factory) == (0, 0)


def test_malformed_requests_are_422(client: TestClient, session: Session, auth: dict[str, str]) -> None:
    assert client.post(QUOTATIONS, json={}, headers=auth).status_code == 422
    assert (
        client.post(QUOTATIONS, json=body(session, product_id="not-a-uuid"), headers=auth).status_code == 422
    )
    assert client.post(QUOTATIONS, json=body(session, configuration=[1]), headers=auth).status_code == 422


# --------------------------------------------------------------------------- atomic creation


def test_creation_is_atomic_when_the_job_cannot_be_enqueued(
    client: TestClient,
    session: Session,
    factory: SessionFactory,
    auth: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after the quotation insert leaves nothing behind: no quotation without its job."""
    inserted_before_failure: list[int] = []

    def failing_enqueue(db: Session, **_kwargs: Any) -> None:
        inserted_before_failure.append(db.scalar(select(func.count()).select_from(Quotation)) or 0)
        raise RuntimeError("injected failure after the quotation insert")

    monkeypatch.setattr(job_queue_module, "enqueue", failing_enqueue)
    response = client.post(QUOTATIONS, json=body(session), headers=auth)
    assert response.status_code == 500 and error(response)["code"] == "INTERNAL_ERROR"
    assert inserted_before_failure == [1]  # the quotation row existed inside the transaction
    assert counts(factory) == (0, 0)  # and was rolled back


def test_service_rolls_back_on_failure_after_the_insert(
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_enqueue(_db: Session, **_kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(job_queue_module, "enqueue", failing_enqueue)
    with pytest.raises(RuntimeError):
        quotation_service.create_quotation(
            session, user=user, request=create_request(session), settings=settings, now=clock()
        )
    assert counts(factory) == (0, 0)


def test_a_failing_job_insert_in_the_database_also_leaves_nothing(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, user: User
) -> None:
    """A real database error while inserting the job (a job type the CHECK constraint refuses)."""
    from app.infrastructure.job_queue import queue as jq

    original = jq.enqueue

    def bad_type(db: Session, **kwargs: Any) -> Any:
        return original(db, **{**kwargs, "job_type": "NOT_A_JOB_TYPE"})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(job_queue_module, "enqueue", bad_type)
        with pytest.raises(Exception, match="NOT_A_JOB_TYPE|KeyError"):
            quotation_service.create_quotation(
                session, user=user, request=create_request(session), settings=settings, now=clock()
            )
    assert counts(factory) == (0, 0)


# --------------------------------------------------------------------------- Idempotency-Key


def post(
    client: TestClient, session: Session, auth: dict[str, str], key: str | None, **overrides: Any
) -> Any:
    headers = {**auth, **({"Idempotency-Key": key} if key is not None else {})}
    return client.post(QUOTATIONS, json=body(session, **overrides), headers=headers)


def test_the_same_key_returns_the_same_quotation(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    first = post(client, session, auth, "abc-123")
    again = post(client, session, auth, "abc-123")
    assert first.status_code == again.status_code == 202
    assert first.json()["id"] == again.json()["id"]
    assert counts(factory) == (1, 1)
    with factory() as s:
        assert s.scalars(select(Job)).one().payload["client_idempotency_key"] == "abc-123"


def test_without_a_key_every_post_creates_a_quotation(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    assert post(client, session, auth, None).json()["id"] != post(client, session, auth, None).json()["id"]
    assert counts(factory) == (2, 2)


def test_a_different_key_creates_a_new_quotation(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    assert post(client, session, auth, "k1").json()["id"] != post(client, session, auth, "k2").json()["id"]
    assert counts(factory) == (2, 2)


def test_the_same_key_with_another_body_creates_a_new_quotation(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str]
) -> None:
    first = post(client, session, auth, "k1")
    other_config = post(
        client, session, auth, "k1", configuration={"table_width": 1300, "wood_finish": "oak"}
    )
    other_destination = post(client, session, auth, "k1", destination={**DESTINATION, "city": "Medellin"})
    ids = {first.json()["id"], other_config.json()["id"], other_destination.json()["id"]}
    assert len(ids) == 3
    # The numeric forms 1200, 1200.0 and "1200" are the same configuration after normalization.
    same = post(client, session, auth, "k1", configuration={"table_width": "1200.0", "wood_finish": "oak"})
    assert same.json()["id"] == first.json()["id"]


def test_keys_are_scoped_to_the_user(
    client: TestClient, session: Session, factory: SessionFactory, settings: Settings, auth: dict[str, str]
) -> None:
    bob = headers_for(settings, make_user(session, "Bob"))
    assert (
        post(client, session, auth, "shared").json()["id"]
        != post(client, session, bob, "shared").json()["id"]
    )
    assert counts(factory) == (2, 2)


def test_a_key_expires_after_24_hours(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str], clock: FakeClock
) -> None:
    first = post(client, session, auth, "old")
    clock.advance(hours=23, minutes=59)
    assert post(client, session, auth, "old").json()["id"] == first.json()["id"]
    clock.advance(minutes=2)
    assert post(client, session, auth, "old").json()["id"] != first.json()["id"]
    assert counts(factory) == (2, 2)


@pytest.mark.parametrize("key", ["", "   ", "k" * 201])
def test_invalid_keys_are_rejected(
    client: TestClient, session: Session, factory: SessionFactory, auth: dict[str, str], key: str
) -> None:
    response = post(client, session, auth, key)
    assert response.status_code == 422 and error(response)["code"] == "VALIDATION_FAILED"
    assert counts(factory) == (0, 0)


def test_concurrent_requests_with_the_same_key_create_one_quotation(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, user: User
) -> None:
    request = create_request(session)
    barrier = threading.Barrier(6)
    ids: list[uuid.UUID] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            with factory() as s:
                barrier.wait(timeout=10)
                created = quotation_service.create_quotation(
                    s, user=user, request=request, settings=settings, now=clock(), client_key="race"
                )
                ids.append(created.id)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == [] and len(set(ids)) == 1 and len(ids) == 6
    assert counts(factory) == (1, 1)


# --------------------------------------------------------------------------- reads and ownership


def test_status_and_detail_before_the_calculation(
    client: TestClient, session: Session, auth: dict[str, str]
) -> None:
    created = post(client, session, auth, None).json()
    status = client.get(f"{QUOTATIONS}/{created['id']}/status", headers=auth)
    assert status.status_code == 200 and status.json()["status"] == "PENDING"

    detail = client.get(f"{QUOTATIONS}/{created['id']}", headers=auth).json()
    assert set(detail) == {
        "id",
        "product",
        "status",
        "configuration",
        "total_price",
        "price_breakdown",
        "stage_durations",
        "estimate_status",
        "estimated_delivery_date",
        "estimate_disclaimer",
        "created_at",
        "expires_at",
        "order_id",
        "can_confirm",
    }
    assert detail["status"] == "PENDING" and detail["estimate_status"] == "PENDING"
    assert detail["total_price"] is None and detail["stage_durations"] is None
    assert detail["price_breakdown"] == [] and detail["estimated_delivery_date"] is None
    assert detail["order_id"] is None
    assert detail["can_confirm"] is False
    assert "not a carrier commitment" in detail["estimate_disclaimer"]
    assert detail["product"]["code"] == "INTERIOR_STUDY"
    assert detail["configuration"] == {"has_drawer": False, "table_width": "1200", "wood_finish": "oak"}


def test_end_to_end_create_calculate_and_read(
    client: TestClient,
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    auth: dict[str, str],
    clock: FakeClock,
) -> None:
    set_stock(session, "WOOD_CHAIR", "10")
    before = stock_snapshot(session)
    created = post(client, session, auth, "e2e").json()

    worker = QuotationWorker(factory, settings, worker_id="e2e", clock=clock)
    assert worker.run_once() is True  # the CALCULATE_QUOTATION handler, once
    assert worker.run_once() is False

    status = client.get(f"{QUOTATIONS}/{created['id']}/status", headers=auth).json()
    assert (status["status"], status["progress_step"], status["failure_reason"]) == (
        "GENERATING_CAD",
        3,
        None,
    )

    detail = client.get(f"{QUOTATIONS}/{created['id']}", headers=auth).json()
    assert detail["status"] == "GENERATING_CAD"
    assert detail["total_price"] == {"amount": "248.60", "currency": "USD"}
    assert detail["price_breakdown"] == [
        {"label": "Materials", "amount": "43.60"},
        {"label": "Manufacturing", "amount": "160.00"},
        {"label": "Assembly", "amount": "20.00"},
        {"label": "Packaging", "amount": "10.00"},
        {"label": "Transport", "amount": "15.00"},
        {"label": "Overhead", "amount": "0.00"},
        {"label": "Margin", "amount": "0.00"},
        {"label": "Tax", "amount": "0.00"},
    ]
    assert detail["stage_durations"] == {
        "procurement": "0",
        "fabrication": "5",
        "assembly": "1",
        "packaging": "1",
        "transportation": "3",
        "total": "10",
    }
    assert detail["estimate_status"] == "AVAILABLE" and detail["estimated_delivery_date"] == "2026-12-08"
    # Nothing internal leaks: no snapshots, job payloads or destination.
    dumped = str(detail)
    for secret in ("snapshot", "payload", "idempotency", "Calle 1", "110111"):
        assert secret not in dumped
    assert stock_snapshot(session) == before


def test_failed_and_review_states_are_visible_with_a_reason_code(
    client: TestClient,
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    auth: dict[str, str],
    clock: FakeClock,
) -> None:
    created = post(client, session, auth, None, destination={**DESTINATION, "country_code": "ZZ"}).json()
    QuotationWorker(factory, settings, clock=clock).run_once()
    status = client.get(f"{QUOTATIONS}/{created['id']}/status", headers=auth).json()
    assert (status["status"], status["progress_step"], status["failure_reason"]) == (
        "REQUIRES_REVIEW",
        2,
        "ESTIMATE_UNAVAILABLE",
    )
    detail = client.get(f"{QUOTATIONS}/{created['id']}", headers=auth).json()
    assert detail["estimate_status"] == "UNAVAILABLE"
    assert detail["total_price"] is None and detail["stage_durations"] is None


def test_a_customer_cannot_read_another_customers_quotation(
    client: TestClient, session: Session, settings: Settings, auth: dict[str, str]
) -> None:
    mine = post(client, session, auth, None).json()["id"]
    mallory = headers_for(settings, make_user(session, "Mallory"))
    foreign = [
        client.get(f"{QUOTATIONS}/{mine}", headers=mallory),
        client.get(f"{QUOTATIONS}/{mine}/status", headers=mallory),
    ]
    unknown = [
        client.get(f"{QUOTATIONS}/{uuid.uuid4()}", headers=mallory),
        client.get(f"{QUOTATIONS}/{uuid.uuid4()}/status", headers=mallory),
    ]
    for response in (*foreign, *unknown):
        assert response.status_code == 404 and error(response)["code"] == "NOT_FOUND"
    # A foreign id and an unknown id are indistinguishable.
    assert {(r.status_code, error(r)["code"], error(r)["message"]) for r in foreign + unknown} == {
        (404, "NOT_FOUND", "Quotation not found.")
    }
    assert client.get(f"{QUOTATIONS}", headers=mallory).json()["items"] == []
    assert client.get(f"{QUOTATIONS}/{mine}", headers=auth).status_code == 200  # the owner still can


def test_an_admin_does_not_see_other_users_quotations_through_the_customer_endpoints(
    client: TestClient, session: Session, settings: Settings, auth: dict[str, str]
) -> None:
    mine = post(client, session, auth, None).json()["id"]
    admin = User(
        name="Root", email=f"root-{uuid.uuid4().hex[:6]}@example.com", password_hash="x", role="ADMIN"
    )
    session.add(admin)
    session.commit()
    assert client.get(f"{QUOTATIONS}/{mine}", headers=headers_for(settings, admin)).status_code == 404


def test_list_is_paginated_newest_first_and_filterable(
    client: TestClient,
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    auth: dict[str, str],
    clock: FakeClock,
) -> None:
    ids = []
    for _ in range(5):
        clock.advance(minutes=1)
        ids.append(post(client, session, auth, None).json()["id"])
    bob = headers_for(settings, make_user(session, "Bob"))
    post(client, session, bob, None)
    with factory() as s, s.begin():
        s.execute(update(Quotation).where(Quotation.id == uuid.UUID(ids[0])).values(status="CALCULATING"))

    first = client.get(QUOTATIONS, params={"page_size": 2}, headers=auth).json()
    assert [item["id"] for item in first["items"]] == [ids[4], ids[3]]  # newest first
    assert (first["page"], first["page_size"], first["total"]) == (1, 2, 5)  # only my five
    third = client.get(QUOTATIONS, params={"page": 3, "page_size": 2}, headers=auth).json()
    assert [item["id"] for item in third["items"]] == [ids[0]]
    assert client.get(QUOTATIONS, params={"page": 9, "page_size": 2}, headers=auth).json()["items"] == []

    filtered = client.get(QUOTATIONS, params={"status": "CALCULATING"}, headers=auth).json()
    assert [item["id"] for item in filtered["items"]] == [ids[0]] and filtered["total"] == 1
    assert client.get(QUOTATIONS, params={"status": "PENDING"}, headers=auth).json()["total"] == 4


@pytest.mark.parametrize("params", [{"status": "NOPE"}, {"page": 0}, {"page_size": 0}, {"page_size": 101}])
def test_list_validates_its_parameters(
    client: TestClient, auth: dict[str, str], params: dict[str, Any]
) -> None:
    response = client.get(QUOTATIONS, params=params, headers=auth)
    assert response.status_code == 422 and error(response)["code"] == "VALIDATION_FAILED"


def test_list_items_use_the_detail_shape(client: TestClient, session: Session, auth: dict[str, str]) -> None:
    created = post(client, session, auth, None).json()["id"]
    item = client.get(QUOTATIONS, headers=auth).json()["items"][0]
    assert item == client.get(f"{QUOTATIONS}/{created}", headers=auth).json()
