"""Order endpoints, the admin lifecycle with its stock effects, the expiry job, reconciliation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import EXPIRE_QUOTATIONS, WORKER_BACKEND
from app.modules.inventory import service as inventory
from app.modules.inventory.models import InventoryReservation
from app.modules.materials.models import AdminAuditLog, Material
from app.modules.orders.models import ConfirmationToken, Order
from app.modules.users.models import User
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import user_headers
from tests.orders.conftest import (
    BASE,
    SessionFactory,
    make_confirmable,
    make_material,
    post_confirm,
    quotation_status,
    stock_of,
    token_row,
)
from tests.quotations.conftest import FakeClock, make_user


def confirmed(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    headers: dict[str, str],
    needs: list[tuple[Material, str]],
) -> str:
    q = make_confirmable(session, clock, owner, needs)
    response = post_confirm(client, q.token, headers)
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def patch_status(client: TestClient, order_id: str, status: str, headers: dict[str, str]) -> Any:
    return client.patch(f"{BASE}/admin/orders/{order_id}/status", json={"status": status}, headers=headers)


@pytest.fixture
def admin_headers(cad_settings: Settings, admin_user: User) -> dict[str, str]:
    return user_headers(cad_settings, admin_user)


# ------------------------------------------------------------------------------------ customer reads


def test_orders_list_and_detail_are_own_only_newest_first(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    cad_settings: Settings,
    owner: User,
    owner_headers: dict[str, str],
) -> None:
    ids = []
    for _ in range(3):
        clock.advance(minutes=1)
        wood = make_material(session)
        q = make_confirmable(session, clock, owner, [(wood, "1")])
        ids.append(post_confirm(client, q.token, owner_headers).json()["id"])
    stranger = make_user(session, "Other")
    other_headers = user_headers(cad_settings, stranger)
    other_order = confirmed(client, session, clock, stranger, other_headers, [(make_material(session), "1")])

    page = client.get(f"{BASE}/orders", headers=owner_headers).json()
    assert page["total"] == 3 and [item["id"] for item in page["items"]] == ids[::-1]
    assert page["page"] == 1 and page["page_size"] == 20
    small = client.get(f"{BASE}/orders?page=2&page_size=2", headers=owner_headers).json()
    assert small["total"] == 3 and [item["id"] for item in small["items"]] == [ids[0]]

    detail = client.get(f"{BASE}/orders/{ids[0]}", headers=owner_headers)
    assert detail.status_code == 200
    assert set(detail.json()) == {
        "id",
        "quotation_id",
        "status",
        "confirmed_at",
        "product_name",
        "total_price",
        "estimated_delivery_date",
    }
    foreign = client.get(f"{BASE}/orders/{other_order}", headers=owner_headers)
    unknown = client.get(f"{BASE}/orders/00000000-0000-4000-8000-000000000000", headers=owner_headers)
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json()["error"]["code"] == "NOT_FOUND"
    assert client.get(f"{BASE}/orders").status_code == 401


def test_order_id_appears_on_the_quotation(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    url = f"{BASE}/quotations/{q.quotation_id}"
    assert client.get(url, headers=owner_headers).json()["order_id"] is None
    order_id = post_confirm(client, q.token, owner_headers).json()["id"]
    assert client.get(url, headers=owner_headers).json()["order_id"] == order_id
    listed = client.get(f"{BASE}/quotations", headers=owner_headers).json()["items"]
    assert [item["order_id"] for item in listed] == [order_id]


# ------------------------------------------------------------------------------------ admin lifecycle


def test_cancel_releases_the_reservations(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
    admin_user: User,
) -> None:
    a, b = make_material(session, on_hand="10"), make_material(session, on_hand="8")
    order_id = confirmed(client, session, clock, owner, owner_headers, [(a, "3"), (b, "8")])
    assert stock_of(session, a) == (Decimal("10"), Decimal("3"))

    response = patch_status(client, order_id, "CANCELLED", admin_headers)

    assert response.status_code == 200 and response.json()["status"] == "CANCELLED"
    assert stock_of(session, a) == (Decimal("10"), Decimal("0"))
    assert stock_of(session, b) == (Decimal("8"), Decimal("0"))
    session.rollback()
    rows = session.scalars(select(InventoryReservation)).all()
    assert {r.status for r in rows} == {"RELEASED"} and all(r.released_at and not r.consumed_at for r in rows)
    order = session.get(Order, response.json()["id"])
    assert order is not None and order.cancelled_at is not None and order.completed_at is None
    audit = session.scalars(select(AdminAuditLog)).one()
    assert (audit.actor_user_id, audit.action, audit.entity_type) == (
        admin_user.id,
        "ORDER_STATUS_CHANGED",
        "ORDER",
    )
    assert audit.entity_id == order_id
    assert audit.before_value == {"status": "CONFIRMED"} and audit.after_value == {"status": "CANCELLED"}
    # the freed stock can be reserved again
    again = make_confirmable(session, clock, owner, [(a, "10")])
    assert post_confirm(client, again.token, owner_headers).status_code == 200


def test_complete_consumes_the_reservations(
    client: TestClient,
    cad_settings: Settings,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    a, b = make_material(session, on_hand="10"), make_material(session, on_hand="4")
    else_user = make_user(session, "Else")
    other = make_confirmable(session, clock, else_user, [(a, "2")])
    assert post_confirm(client, other.token, user_headers(cad_settings, else_user)).status_code == 200
    order_id = confirmed(client, session, clock, owner, owner_headers, [(a, "3.5"), (b, "4")])
    assert stock_of(session, a) == (Decimal("10"), Decimal("5.5"))

    assert patch_status(client, order_id, "IN_PRODUCTION", admin_headers).status_code == 200
    assert stock_of(session, a) == (Decimal("10"), Decimal("5.5"))  # still reserved
    response = patch_status(client, order_id, "COMPLETED", admin_headers)

    assert response.status_code == 200 and response.json()["status"] == "COMPLETED"
    assert stock_of(session, a) == (Decimal("6.5"), Decimal("2"))  # on_hand and reserved both minus 3.5
    assert stock_of(session, b) == (Decimal("0"), Decimal("0"))
    session.rollback()
    mine = session.scalars(
        select(InventoryReservation).where(InventoryReservation.order_id == order_id)
    ).all()
    assert {r.status for r in mine} == {"CONSUMED"} and all(r.consumed_at for r in mine)
    other_rows = session.scalars(
        select(InventoryReservation).where(InventoryReservation.order_id != order_id)
    ).all()
    assert [r.status for r in other_rows] == ["ACTIVE"]
    audits = session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.created_at)).all()
    assert [((x.before_value or {})["status"], (x.after_value or {})["status"]) for x in audits] == [
        ("CONFIRMED", "IN_PRODUCTION"),
        ("IN_PRODUCTION", "COMPLETED"),
    ]


def test_cancel_during_production_releases(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    a = make_material(session, on_hand="10")
    order_id = confirmed(client, session, clock, owner, owner_headers, [(a, "3")])
    assert patch_status(client, order_id, "IN_PRODUCTION", admin_headers).status_code == 200
    assert patch_status(client, order_id, "CANCELLED", admin_headers).status_code == 200
    assert stock_of(session, a) == (Decimal("10"), Decimal("0"))


@pytest.mark.parametrize(
    ("path", "target"),
    [
        (["CONFIRMED"], "COMPLETED"),
        (["IN_PRODUCTION"], "IN_PRODUCTION"),
        (["COMPLETED"], "IN_PRODUCTION"),
        (["COMPLETED"], "CANCELLED"),
        (["CANCELLED"], "IN_PRODUCTION"),
        (["CANCELLED"], "COMPLETED"),
        (["CANCELLED"], "CANCELLED"),
    ],
)
def test_illegal_transitions_are_409_and_change_nothing(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
    path: list[str],
    target: str,
) -> None:
    a = make_material(session, on_hand="10")
    order_id = confirmed(client, session, clock, owner, owner_headers, [(a, "3")])
    route = {
        "CONFIRMED": [],
        "IN_PRODUCTION": ["IN_PRODUCTION"],
        "COMPLETED": ["IN_PRODUCTION", "COMPLETED"],
        "CANCELLED": ["CANCELLED"],
    }[path[0]]
    for step in route:
        assert patch_status(client, order_id, step, admin_headers).status_code == 200
    stock_before = stock_of(session, a)
    audits_before = len(session.scalars(select(AdminAuditLog)).all())

    response = patch_status(client, order_id, target, admin_headers)

    assert response.status_code == 409 and response.json()["error"]["code"] == "INVALID_STATUS"
    assert stock_of(session, a) == stock_before
    session.rollback()
    assert len(session.scalars(select(AdminAuditLog)).all()) == audits_before


def test_admin_endpoint_rules(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    order_id = confirmed(client, session, clock, owner, owner_headers, [(make_material(session), "1")])
    assert patch_status(client, order_id, "CANCELLED", owner_headers).status_code == 403
    assert (
        client.patch(f"{BASE}/admin/orders/{order_id}/status", json={"status": "CANCELLED"}).status_code
        == 401
    )
    assert patch_status(client, order_id, "RESERVATION_FAILED", admin_headers).status_code == 422
    assert patch_status(client, order_id, "CONFIRMED", admin_headers).status_code == 422
    missing = patch_status(client, "00000000-0000-4000-8000-000000000000", "CANCELLED", admin_headers)
    assert missing.status_code == 404
    session.rollback()
    assert session.scalars(select(AdminAuditLog)).all() == []  # nothing was audited


def test_admin_status_change_rolls_back_on_failure(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = make_material(session, on_hand="10")
    order_id = confirmed(client, session, clock, owner, owner_headers, [(a, "3")])

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr("app.modules.orders.admin.audit.record", boom)
    assert patch_status(client, order_id, "CANCELLED", admin_headers).status_code == 500
    assert stock_of(session, a) == (Decimal("10"), Decimal("3"))  # release was rolled back
    session.rollback()
    reloaded = session.get(Order, order_id)
    assert reloaded is not None and reloaded.status == "CONFIRMED"


# ------------------------------------------------------------------------------------------ expiry job


def run_expiry(factory: SessionFactory, settings: Settings, clock: FakeClock) -> None:
    worker = QuotationWorker(factory, settings, worker_id="expiry", clock=clock, jitter=lambda: 0.0)
    assert worker.schedule_periodic() is True
    while worker.run_once():  # the expiry job and the hourly orphan sweep
        pass


def test_expiry_job_revokes_the_live_tokens_of_expired_quotations(
    factory: SessionFactory, session: Session, clock: FakeClock, cad_settings: Settings, owner: User
) -> None:
    due = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    emailing = make_confirmable(
        session, clock, owner, [(make_material(session), "1")], status="SENDING_EMAIL"
    )
    later = make_confirmable(session, clock, owner, [(make_material(session), "1")], validity_days=30)
    clock.advance(days=8)

    run_expiry(factory, cad_settings, clock)

    assert quotation_status(session, due.quotation_id) == "EXPIRED"
    assert quotation_status(session, emailing.quotation_id) == "EXPIRED"
    assert quotation_status(session, later.quotation_id) == "SENT"
    assert token_row(session, due.quotation_id).revoked_at is not None
    assert token_row(session, emailing.quotation_id).revoked_at is not None
    assert token_row(session, later.quotation_id).revoked_at is None
    session.rollback()
    job = session.scalars(select(Job).where(Job.job_type == EXPIRE_QUOTATIONS)).one()
    assert job.status == "SUCCEEDED" and job.worker_type == WORKER_BACKEND and job.result == {"expired": 2}


def test_expiry_job_does_not_wait_for_a_token_held_by_a_confirmation(
    factory: SessionFactory, session: Session, clock: FakeClock, cad_settings: Settings, owner: User
) -> None:
    """A confirmation holds the token row (and will want the quotation). The job must neither block nor
    deadlock, and the confirmation then rejects the (now EXPIRED) quotation by itself."""
    from app.modules.orders import confirmation

    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    clock.advance(days=8)
    holder = factory()
    try:
        row = holder.scalars(
            select(ConfirmationToken).where(ConfirmationToken.quotation_id == q.quotation_id)
        ).one()
        holder.execute(text("SELECT 1 FROM confirmation_tokens WHERE id = :id FOR UPDATE"), {"id": row.id})

        run_expiry(factory, cad_settings, clock)  # returns: SKIP LOCKED, no wait

        assert quotation_status(session, q.quotation_id) == "EXPIRED"
        holder.rollback()
        assert token_row(session, q.quotation_id).revoked_at is None  # it was skipped
        with pytest.raises(Exception) as caught:
            confirmation.confirm(holder, user_id=owner.id, raw_token=q.token, now=clock())
        assert getattr(caught.value, "code", None) == "QUOTATION_EXPIRED"
        assert token_row(session, q.quotation_id).revoked_at is not None  # the confirmation revoked it
    finally:
        holder.close()


def test_confirmation_does_not_depend_on_the_expiry_job(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    clock.advance(days=8)  # no job ran
    assert quotation_status(session, q.quotation_id) == "SENT"
    assert post_confirm(client, q.token, owner_headers).status_code == 410


# --------------------------------------------------------------------------------------- reconciliation


def test_reconciliation_reports_a_drifted_counter(session: Session, clock: FakeClock, owner: User) -> None:
    from tests.orders.conftest import reserve_existing

    a, b = make_material(session, on_hand="10"), make_material(session, on_hand="10")
    reserve_existing(session, clock, a, "3")
    assert inventory.find_discrepancies(session) == []

    a.reserved_quantity = Decimal("4")  # counter drifts from the reservation rows
    b.reserved_quantity = Decimal("1")  # reserved without any reservation row
    session.commit()
    found = {
        d.code: (d.reserved_quantity, d.active_reservations) for d in inventory.find_discrepancies(session)
    }
    assert found == {a.code: (Decimal("4"), Decimal("3")), b.code: (Decimal("1"), Decimal("0"))}

    a.reserved_quantity = Decimal("3")  # repair, so the autouse reconciliation passes
    b.reserved_quantity = Decimal("0")
    session.commit()
    assert inventory.find_discrepancies(session) == []


def test_reconciliation_ignores_released_and_consumed_rows(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    a = make_material(session, on_hand="10")
    first = confirmed(client, session, clock, owner, owner_headers, [(a, "3")])
    second = confirmed(client, session, clock, owner, owner_headers, [(a, "2")])
    patch_status(client, first, "CANCELLED", admin_headers)
    patch_status(client, second, "IN_PRODUCTION", admin_headers)
    patch_status(client, second, "COMPLETED", admin_headers)
    assert inventory.find_discrepancies(session) == []
    assert stock_of(session, a) == (Decimal("8"), Decimal("0"))
