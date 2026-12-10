"""Confirmation from the quotation page (``POST /quotations/{id}/confirm``, owner session instead of token).

It runs the same transaction as the emailed link, so these tests mirror the token scenarios: one order, exact
stock, idempotency, expiry, foreign user, and the interplay with the link in both orders.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import SEND_ORDER_CONFIRMATION_EMAIL
from app.modules.orders import confirmation
from app.modules.orders.errors import QuotationExpiredError
from app.modules.users.models import User
from tests.cad.conftest import user_headers
from tests.orders.conftest import (
    BASE,
    SessionFactory,
    database_state,
    make_confirmable,
    make_material,
    orders_of,
    post_confirm,
    quotation_status,
    stock_of,
    token_row,
)
from tests.orders.test_concurrency import ITERATIONS, count, run_parallel
from tests.quotations.conftest import FakeClock, make_user


def web_url(quotation_id: Any) -> str:
    return f"{BASE}/quotations/{quotation_id}/confirm"


def post_web(client: TestClient, quotation_id: Any, headers: dict[str, str]) -> Any:
    return client.post(web_url(quotation_id), headers=headers)


def email_jobs(session: Session) -> list[Job]:
    session.rollback()
    return list(session.scalars(select(Job).where(Job.job_type == SEND_ORDER_CONFIRMATION_EMAIL)))


def test_web_confirmation_creates_one_order_and_the_email_job(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])

    response = post_web(client, q.quotation_id, owner_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "CONFIRMED" and body["quotation_id"] == str(q.quotation_id)
    (order,) = orders_of(session, q.quotation_id)
    assert str(order.id) == body["id"] and order.user_id == owner.id
    assert stock_of(session, wood) == (Decimal("10"), Decimal("4"))
    assert quotation_status(session, q.quotation_id) == "ACCEPTED"
    (job,) = email_jobs(session)
    assert job.payload == {"order_id": body["id"]}
    token = token_row(session, q.quotation_id)
    assert token.revoked_at is not None and token.used_at is not None and token.last_outcome == "CONFIRMED"


def test_repeating_the_web_confirmation_returns_the_same_order(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])

    first = post_web(client, q.quotation_id, owner_headers)
    second = post_web(client, q.quotation_id, owner_headers)

    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert len(orders_of(session, q.quotation_id)) == 1
    assert stock_of(session, wood) == (Decimal("10"), Decimal("4"))
    assert len(email_jobs(session)) == 1


def test_link_after_web_confirmation_answers_already_confirmed(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])
    web = post_web(client, q.quotation_id, owner_headers)

    link = post_confirm(client, q.token, owner_headers)
    preview = client.get(f"{BASE}/confirmations/{q.token}")

    assert link.status_code == 200 and link.json()["id"] == web.json()["id"]
    assert preview.status_code == 200
    assert preview.json()["can_confirm"] is False and preview.json()["reason"] == "ALREADY_CONFIRMED"
    assert preview.json()["quotation"]["order_id"] == web.json()["id"]
    assert len(orders_of(session, q.quotation_id)) == 1
    assert len(email_jobs(session)) == 1
    assert stock_of(session, wood) == (Decimal("10"), Decimal("4"))


def test_web_confirmation_after_the_link_returns_the_same_order(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")])
    link = post_confirm(client, q.token, owner_headers)

    web = post_web(client, q.quotation_id, owner_headers)

    assert web.status_code == 200 and web.json()["id"] == link.json()["id"]
    assert len(orders_of(session, q.quotation_id)) == 1
    assert len(email_jobs(session)) == 1


def test_web_confirmation_works_when_the_token_was_already_revoked(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")], with_token=False)

    response = post_web(client, q.quotation_id, owner_headers)

    assert response.status_code == 200, response.text
    assert len(orders_of(session, q.quotation_id)) == 1


def test_foreign_user_and_unknown_quotation_are_404_and_change_nothing(
    client: TestClient, session: Session, clock: FakeClock, cad_settings: Settings, owner: User
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "4")])
    stranger = user_headers(cad_settings, make_user(session, "Stranger"))
    before = database_state(session)

    foreign = post_web(client, q.quotation_id, stranger)
    unknown = post_web(client, "00000000-0000-4000-8000-000000000000", stranger)

    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json()["error"]["code"] == unknown.json()["error"]["code"] == "NOT_FOUND"
    assert database_state(session) == before


def test_web_confirmation_requires_a_session(
    client: TestClient, session: Session, clock: FakeClock, owner: User
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    assert client.post(web_url(q.quotation_id)).status_code == 401


def test_expired_quotation_is_410_and_marked_expired(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, owner, [(wood, "4")], validity_days=7)
    clock.advance(days=7)  # now >= expires_at

    response = post_web(client, q.quotation_id, owner_headers)

    assert response.status_code == 410 and response.json()["error"]["code"] == "QUOTATION_EXPIRED"
    assert quotation_status(session, q.quotation_id) == "EXPIRED"
    assert token_row(session, q.quotation_id).revoked_at is not None
    assert orders_of(session, q.quotation_id) == []
    assert stock_of(session, wood) == (Decimal("10"), Decimal("0"))
    assert post_web(client, q.quotation_id, owner_headers).status_code == 410  # stays 410 once marked


def test_quotation_not_sent_is_invalid_status(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")], status="PENDING")

    response = post_web(client, q.quotation_id, owner_headers)

    assert response.status_code == 409 and response.json()["error"]["code"] == "INVALID_STATUS"
    assert orders_of(session, q.quotation_id) == []


def test_insufficient_stock_is_409_and_reserves_nothing(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    wood = make_material(session, on_hand="3")
    q = make_confirmable(session, clock, owner, [(wood, "4")])

    response = post_web(client, q.quotation_id, owner_headers)

    assert response.status_code == 409 and response.json()["error"]["code"] == "INSUFFICIENT_STOCK"
    assert orders_of(session, q.quotation_id) == []
    assert stock_of(session, wood) == (Decimal("3"), Decimal("0"))
    assert token_row(session, q.quotation_id).last_outcome == "REJECTED_STOCK"


def test_quotation_detail_exposes_can_confirm_and_expires_at(
    client: TestClient, session: Session, clock: FakeClock, owner: User, owner_headers: dict[str, str]
) -> None:
    sent = make_confirmable(session, clock, owner, [(make_material(session), "1")])
    pending = make_confirmable(session, clock, owner, [(make_material(session), "1")], status="PENDING")

    body = client.get(f"{BASE}/quotations/{sent.quotation_id}", headers=owner_headers).json()
    assert body["can_confirm"] is True and body["expires_at"] and body["order_id"] is None
    assert (
        client.get(f"{BASE}/quotations/{pending.quotation_id}", headers=owner_headers).json()["can_confirm"]
        is False
    )
    listed = client.get(f"{BASE}/quotations", headers=owner_headers).json()["items"]
    assert {item["id"]: item["can_confirm"] for item in listed} == {
        str(sent.quotation_id): True,
        str(pending.quotation_id): False,
    }

    post_web(client, sent.quotation_id, owner_headers)
    confirmed = client.get(f"{BASE}/quotations/{sent.quotation_id}", headers=owner_headers).json()
    assert confirmed["can_confirm"] is False and confirmed["order_id"] is not None

    clock.advance(days=8)
    other = make_confirmable(session, clock, owner, [(make_material(session), "1")], validity_days=1)
    clock.advance(days=1)
    expired = client.get(f"{BASE}/quotations/{other.quotation_id}", headers=owner_headers).json()
    assert expired["can_confirm"] is False


def test_web_confirmation_expiry_raises_the_domain_error(
    session: Session, clock: FakeClock, owner: User
) -> None:
    q = make_confirmable(session, clock, owner, [(make_material(session), "1")], validity_days=1)
    clock.advance(days=2)
    try:
        confirmation.confirm_quotation(session, user_id=owner.id, quotation_id=q.quotation_id, now=clock())
    except QuotationExpiredError:
        pass
    else:
        raise AssertionError("expected QuotationExpiredError")


# ------------------------------------------------------------------------------------ concurrency


def web_call(clock: FakeClock, user_id: Any, quotation_id: Any) -> Any:
    def call(session: Session) -> Any:
        return confirmation.confirm_quotation(
            session, user_id=user_id, quotation_id=quotation_id, now=clock()
        )

    return call


def link_call(clock: FakeClock, user_id: Any, token: str) -> Any:
    def call(session: Session) -> Any:
        return confirmation.confirm(session, user_id=user_id, raw_token=token, now=clock())

    return call


def test_simultaneous_web_confirmations_create_one_order(
    factory: SessionFactory, session: Session, clock: FakeClock
) -> None:
    user = make_user(session, "Racer")
    for _ in range(ITERATIONS):
        a = make_material(session, on_hand="10")
        q = make_confirmable(session, clock, user, [(a, "4")])
        results = run_parallel(factory, [web_call(clock, user.id, q.quotation_id)] * 4)
        assert all(isinstance(r, confirmation.ConfirmationResult) for r in results), results
        assert len({r.order.id for r in results}) == 1
        assert len(orders_of(session, q.quotation_id)) == 1
        assert stock_of(session, a) == (Decimal("10"), Decimal("4"))
    assert count(session, Job) >= ITERATIONS


def test_web_and_link_at_the_same_time_create_one_order(
    factory: SessionFactory, session: Session, clock: FakeClock
) -> None:
    user = make_user(session, "Racer")
    for _ in range(ITERATIONS):
        a = make_material(session, on_hand="10")
        q = make_confirmable(session, clock, user, [(a, "4")])
        results = run_parallel(
            factory,
            [
                web_call(clock, user.id, q.quotation_id),
                link_call(clock, user.id, q.token),
                web_call(clock, user.id, q.quotation_id),
                link_call(clock, user.id, q.token),
            ],
        )
        assert all(isinstance(r, confirmation.ConfirmationResult) for r in results), results
        assert len({r.order.id for r in results}) == 1
        assert len(orders_of(session, q.quotation_id)) == 1
        assert stock_of(session, a) == (Decimal("10"), Decimal("4"))
        jobs = [j for j in email_jobs(session) if j.quotation_id == q.quotation_id]
        assert len(jobs) == 1
