"""Confirmation scenarios C1 to C13 of docs/phase2/03-confirmation-and-reservation.md, through the API."""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue import queue as job_queue_module
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import SEND_ORDER_CONFIRMATION_EMAIL
from app.modules.inventory import service as inventory_service
from app.modules.inventory.models import InventoryReservation
from app.modules.orders import confirmation
from app.modules.users.models import User
from tests.cad.conftest import user_headers
from tests.orders.conftest import (
    BASE,
    confirm_url,
    database_state,
    make_confirmable,
    make_material,
    orders_of,
    post_confirm,
    quotation_status,
    reserve_existing,
    stock_of,
    token_row,
)
from tests.quotations.conftest import FakeClock, make_user


def reservations_of(session: Session, order_id: uuid.UUID) -> list[InventoryReservation]:
    session.rollback()
    return list(
        session.scalars(
            select(InventoryReservation)
            .where(InventoryReservation.order_id == order_id)
            .order_by(InventoryReservation.material_id)
        )
    )


def without_correlation(body: dict[str, Any]) -> dict[str, Any]:
    body = {"error": dict(body["error"])}
    body["error"].pop("correlation_id")
    return body


# C1
def test_happy_path_exact_numbers(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    reserve_existing(session, clock, wood, "2")
    steel = make_material(session, on_hand="5.5")
    spare = make_material(session, on_hand="7")
    q = make_confirmable(session, clock, owner, [(wood, "3.25"), (steel, "5.5"), (spare, "0")])

    response = post_confirm(client, q.token, owner_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "CONFIRMED" and body["quotation_id"] == str(q.quotation_id)
    assert body["product_name"] and body["total_price"] == {"amount": "123.45", "currency": "USD"}
    assert stock_of(session, wood) == (Decimal("10"), Decimal("5.25"))
    assert stock_of(session, steel) == (Decimal("5.5"), Decimal("5.5"))
    assert stock_of(session, spare) == (Decimal("7"), Decimal("0"))  # required 0: untouched, no row
    (order,) = orders_of(session, q.quotation_id)
    assert str(order.id) == body["id"] and order.status == "CONFIRMED" and order.user_id == owner.id
    rows = reservations_of(session, order.id)
    assert {(r.material_id, r.quantity, r.status) for r in rows} == {
        (wood.id, Decimal("3.25"), "ACTIVE"),
        (steel.id, Decimal("5.5"), "ACTIVE"),
    }
    assert quotation_status(session, q.quotation_id) == "ACCEPTED"
    token = token_row(session, q.quotation_id)
    assert token.used_at is not None and token.last_outcome == "CONFIRMED" and token.revoked_at is None
    session.rollback()
    (job,) = session.scalars(select(Job).where(Job.job_type == SEND_ORDER_CONFIRMATION_EMAIL)).all()
    assert job.idempotency_key == f"order-email:{order.id}" and job.order_id == order.id
    assert job.payload == {"order_id": str(order.id)} and job.status == "PENDING"


# C2
def test_sequential_double_post_changes_stock_once(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])

    first = post_confirm(client, q.token, owner_headers)
    after_first = database_state(session)
    second = post_confirm(client, q.token, owner_headers)
    third = post_confirm(client, q.token, owner_headers)

    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 200)
    assert first.json() == second.json() == third.json()
    assert database_state(session) == after_first  # not even updated_at moved
    assert stock_of(session, wood) == (Decimal("10"), Decimal("4"))
    assert len(orders_of(session, q.quotation_id)) == 1


# C5
def test_expired_quotation_is_rejected_and_marked(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])
    clock.advance(days=7, seconds=1)

    response = post_confirm(client, q.token, owner_headers)

    assert response.status_code == 410 and response.json()["error"]["code"] == "QUOTATION_EXPIRED"
    assert orders_of(session, q.quotation_id) == []
    assert stock_of(session, wood) == (Decimal("10"), Decimal("0"))
    assert quotation_status(session, q.quotation_id) == "EXPIRED"  # committed although rejected
    token = token_row(session, q.quotation_id)
    assert token.last_outcome == "REJECTED_EXPIRED" and token.used_at is None and token.revoked_at is not None
    again = post_confirm(client, q.token, owner_headers)
    assert again.status_code == 410 and again.json()["error"]["code"] == "QUOTATION_EXPIRED"


def test_expired_while_sending_email_is_marked_expired(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")], status="SENDING_EMAIL")
    clock.advance(days=8)
    assert post_confirm(client, q.token, owner_headers).status_code == 410
    assert quotation_status(session, q.quotation_id) == "EXPIRED"


# C6
@pytest.mark.parametrize(
    ("offset", "expected"),
    [(timedelta(microseconds=-1), 200), (timedelta(0), 410), (timedelta(microseconds=1), 410)],
)
def test_expiry_boundary_follows_the_injected_clock(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    offset: timedelta,
    expected: int,
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    clock.advance(days=7)
    clock.now += offset
    assert post_confirm(client, q.token, owner_headers).status_code == expected


def test_token_expiry_is_checked_too(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    token = token_row(session, q.quotation_id)
    token.expires_at = clock() + timedelta(hours=1)
    session.commit()
    clock.advance(hours=2)
    response = post_confirm(client, q.token, owner_headers)
    assert response.status_code == 410 and response.json()["error"]["code"] == "QUOTATION_EXPIRED"


# C7
def test_stock_reduced_after_the_quotation(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "6")])
    wood.on_hand_quantity = Decimal("4")  # an admin adjustment
    session.commit()

    response = post_confirm(client, q.token, owner_headers)

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "INSUFFICIENT_STOCK"
    assert error["details"] == [{"field": wood.code, "issue": "missing 2.0000"}]
    assert stock_of(session, wood) == (Decimal("4"), Decimal("0"))
    assert orders_of(session, q.quotation_id) == []
    assert quotation_status(session, q.quotation_id) == "SENT"
    assert token_row(session, q.quotation_id).last_outcome == "REJECTED_STOCK"
    assert token_row(session, q.quotation_id).used_at is None


def test_available_is_on_hand_minus_reserved(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    reserve_existing(session, clock, wood, "8")
    q = make_confirmable(session, clock, owner, [(wood, "2.0001")])
    assert post_confirm(client, q.token, owner_headers).status_code == 409
    exact = make_confirmable(session, clock, owner, [(wood, "2")])
    assert post_confirm(client, exact.token, owner_headers).status_code == 200
    assert stock_of(session, wood) == (Decimal("10"), Decimal("10"))


# C8
def test_shortfall_on_one_of_several_materials_reserves_nothing(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    a = make_material(session, on_hand="10")
    b = make_material(session, on_hand="1")
    c = make_material(session, on_hand="10")
    d = make_material(session, on_hand="0.5")
    q = make_confirmable(session, clock, owner, [(a, "5"), (b, "2"), (c, "5"), (d, "1")])
    before = database_state(session)

    response = post_confirm(client, q.token, owner_headers)

    assert response.status_code == 409
    details = response.json()["error"]["details"]
    assert {item["field"]: item["issue"] for item in details} == {
        b.code: "missing 1.0000",
        d.code: "missing 0.5000",
    }
    after = database_state(session)
    # Only the token row (last_outcome) differs. Every other table is identical.
    for table in (
        "materials",
        "orders",
        "inventory_reservations",
        "quotations",
        "jobs",
        "quotation_materials",
    ):
        assert after[table] == before[table], table
    assert after["confirmation_tokens"] != before["confirmation_tokens"]
    assert token_row(session, q.quotation_id).last_outcome == "REJECTED_STOCK"


# C9
def test_wrong_user_gets_the_same_404_as_an_unknown_token(
    client: TestClient, session: Session, clock: FakeClock, cad_settings: Settings, owner: User
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])
    stranger = user_headers(cad_settings, make_user(session, "Stranger"))
    before = database_state(session)

    wrong_user = post_confirm(client, q.token, stranger)
    unknown = post_confirm(client, "x" * 43, stranger)

    assert wrong_user.status_code == unknown.status_code == 404
    assert without_correlation(wrong_user.json()) == without_correlation(unknown.json())
    assert wrong_user.json()["error"]["code"] == "NOT_FOUND"
    assert database_state(session) == before


def test_post_requires_a_session(client: TestClient, session: Session, clock: FakeClock, owner: User) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    response = client.post(confirm_url(q.token))
    assert response.status_code == 401
    assert client.post(confirm_url(q.token), headers={"Authorization": "Bearer nope"}).status_code == 401


# C10
def test_revoked_token_is_410_and_unknown_is_404(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])
    row = token_row(session, q.quotation_id)
    row.revoked_at = clock()
    session.commit()

    revoked = post_confirm(client, q.token, owner_headers)
    unknown = post_confirm(client, "A" * 43, owner_headers)
    malformed = post_confirm(client, "short", owner_headers)

    assert revoked.status_code == 410 and revoked.json()["error"]["code"] == "TOKEN_REVOKED"
    assert unknown.status_code == 404 and malformed.status_code == 404
    assert without_correlation(unknown.json()) == without_correlation(malformed.json())
    assert stock_of(session, wood) == (Decimal("10"), Decimal("0"))
    assert orders_of(session, q.quotation_id) == []


def test_reissued_token_revokes_the_old_one(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    from app.modules.orders.tokens import revoke_and_issue

    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    new_token = revoke_and_issue(session, q.quotation_id, clock() + timedelta(days=7), clock())
    session.commit()
    assert post_confirm(client, q.token, owner_headers).status_code == 410
    assert post_confirm(client, new_token, owner_headers).status_code == 200


# C11
def test_preview_many_times_changes_nothing(
    client: TestClient, session: Session, clock: FakeClock, owner: User
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])
    before = database_state(session)

    for _ in range(15):  # below the rate limit of 20 per minute
        response = client.get(confirm_url(q.token))
        assert response.status_code == 200
    body = response.json()
    assert body["can_confirm"] is True and body["reason"] is None
    assert body["quotation"]["id"] == str(q.quotation_id) and body["quotation"]["status"] == "SENT"
    assert body["quotation"]["total_price"] == {"amount": "123.45", "currency": "USD"}
    assert body["quotation"]["order_id"] is None
    assert database_state(session) == before  # rows and updated_at


def test_preview_needs_no_login_and_handles_each_state(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    assert client.get(confirm_url("Z" * 43)).status_code == 404
    assert client.get(confirm_url("short")).status_code == 404
    assert post_confirm(client, q.token, owner_headers).status_code == 200
    accepted = client.get(confirm_url(q.token))  # token was used, not revoked
    assert accepted.status_code == 200
    assert accepted.json()["can_confirm"] is False and accepted.json()["reason"] == "ALREADY_CONFIRMED"
    assert accepted.json()["quotation"]["status"] == "ACCEPTED" and accepted.json()["quotation"]["order_id"]

    failed = make_confirmable(session, clock, owner, [(make_material(session), "1")], status="FAILED")
    assert client.get(confirm_url(failed.token)).status_code == 404  # other states are not shown


def test_preview_expired_and_revoked(
    client: TestClient, session: Session, clock: FakeClock, owner: User
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    revoked = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    row = token_row(session, revoked.quotation_id)
    row.revoked_at = clock()
    session.commit()
    before = database_state(session)

    clock.advance(days=1)
    assert client.get(confirm_url(revoked.token)).json()["error"]["code"] == "TOKEN_REVOKED"
    clock.advance(days=7)
    expired = client.get(confirm_url(q.token))
    assert expired.status_code == 410 and expired.json()["error"]["code"] == "QUOTATION_EXPIRED"
    # The preview never marks the quotation EXPIRED and never touches the token.
    assert quotation_status(session, q.quotation_id) == "SENT"
    assert database_state(session) == before


# C12
def test_failure_after_the_reservation_inserts_rolls_everything_back(
    session: Session,
    factory: Any,
    clock: FakeClock,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = make_material(session, on_hand="10")
    reserve_existing(session, clock, a, "1")
    b = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(a, "3"), (b, "4")])
    before = database_state(session)
    seen: list[int] = []

    def boom(*_args: object, **_kwargs: object) -> None:
        # Called after the order, the reservations and the counters were written (and flushed).
        with factory() as other:
            seen.append(len(other.scalars(select(InventoryReservation)).all()))
        raise RuntimeError("injected failure")

    monkeypatch.setattr(job_queue_module, "enqueue", boom)
    with factory() as work, pytest.raises(RuntimeError, match="injected failure"):
        confirmation.confirm(work, user_id=owner.id, raw_token=q.token, now=clock())

    assert seen == [1]  # only the earlier order is visible: the uncommitted new rows are not
    assert database_state(session) == before
    assert stock_of(session, a) == (Decimal("10"), Decimal("1"))
    assert orders_of(session, q.quotation_id) == [] and quotation_status(session, q.quotation_id) == "SENT"
    # and a later, healthy confirmation still works
    monkeypatch.undo()
    with factory() as work:
        confirmation.confirm(work, user_id=owner.id, raw_token=q.token, now=clock())
    assert stock_of(session, a) == (Decimal("10"), Decimal("4"))


def test_failure_in_the_api_returns_500_and_changes_nothing(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "3")])
    before = database_state(session)

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("injected failure")

    monkeypatch.setattr(inventory_service, "reserve", boom)
    response = post_confirm(client, q.token, owner_headers)
    assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert database_state(session) == before


# C13
@pytest.mark.parametrize("status", ["FAILED", "SENDING_EMAIL", "GENERATING_PDF", "REQUIRES_REVIEW"])
def test_quotation_not_sent_is_invalid_status(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    status: str,
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")], status=status)
    response = post_confirm(client, q.token, owner_headers)
    assert response.status_code == 409 and response.json()["error"]["code"] == "INVALID_STATUS"
    assert token_row(session, q.quotation_id).last_outcome == "REJECTED_STATUS"
    assert stock_of(session, wood) == (Decimal("10"), Decimal("0"))
    assert orders_of(session, q.quotation_id) == [] and quotation_status(session, q.quotation_id) == status


def test_existing_order_is_returned_even_when_stock_is_gone(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "10")])
    first = post_confirm(client, q.token, owner_headers)
    clock.advance(days=30)  # long after expiry, the order still answers
    second = post_confirm(client, q.token, owner_headers)
    assert second.status_code == 200 and second.json() == first.json()
    assert stock_of(session, wood) == (Decimal("10"), Decimal("10"))


# ------------------------------------------------------------------------------- HTTP hygiene


def test_confirmation_responses_carry_privacy_headers(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    responses = [
        client.get(confirm_url(q.token)),
        client.get(confirm_url("Q" * 43)),  # 404
        client.post(confirm_url(q.token)),  # 401
        post_confirm(client, q.token, owner_headers),  # 200
    ]
    assert [r.status_code for r in responses] == [200, 404, 401, 200]
    for response in responses:
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["Cache-Control"] == "no-store"
    assert "Referrer-Policy" not in client.get(f"{BASE}/health").headers


def test_rate_limit_returns_429_with_retry_after(
    client: TestClient, session: Session, clock: FakeClock, owner: User
) -> None:
    statuses = [client.get(confirm_url("R" * 43)).status_code for _ in range(20)]
    assert set(statuses) == {404}
    limited = client.get(confirm_url("R" * 43))
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "RATE_LIMITED"
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.headers["Referrer-Policy"] == "no-referrer"
    assert client.post(confirm_url("R" * 43)).status_code == 429  # POST shares the bucket


def test_token_never_appears_in_logs(
    client: TestClient,
    session: Session,
    clock: FakeClock,
    owner: User,
    owner_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    ok = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    short = make_confirmable(session, clock, owner, [(make_material(session, on_hand="0"), "1")])
    caplog.set_level(logging.DEBUG)
    client.get(confirm_url(ok.token))
    post_confirm(client, ok.token, owner_headers)
    post_confirm(client, short.token, owner_headers)  # INSUFFICIENT_STOCK
    client.get(confirm_url("Unknown" + "x" * 40))

    text = caplog.text + "\n".join(str(vars(record)) for record in caplog.records)
    for secret in (ok.token, short.token, "Unknown" + "x" * 40):
        assert secret not in text
    access = [r for r in caplog.records if r.name == "app.access"]
    assert access, "the access log must have run"
    assert {getattr(r, "path", None) for r in access} >= {"/confirmations/{token}"}
