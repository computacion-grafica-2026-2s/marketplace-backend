"""SEND_ORDER_CONFIRMATION_EMAIL (orders are inserted directly: the order endpoints belong to task B8)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.policy import SEND_ORDER_CONFIRMATION_EMAIL, WORKER_BACKEND
from app.modules.notifications import order_email, rendering
from app.modules.notifications.models import EmailLog
from app.modules.orders.models import Order
from app.modules.quotations.models import Quotation
from app.workers.email_worker import EmailWorker
from tests.cad.conftest import reload_job
from tests.notifications.conftest import Prepared
from tests.quotations.conftest import FakeClock


@pytest.fixture
def prepared(prepared: Prepared, email_worker: EmailWorker, sender: FakeEmailSender) -> Prepared:
    """The quotation email is sent first (as in real life), then the sender starts from a clean slate."""
    assert email_worker.run_once() is True
    sender.sent.clear()
    sender.attempts.clear()
    return prepared


def make_order(session: Session, prepared: Prepared, clock: FakeClock) -> Order:
    quotation = session.scalars(select(Quotation).where(Quotation.id == prepared.quotation_id)).one()
    order = Order(
        quotation_id=quotation.id, user_id=quotation.user_id, status="CONFIRMED", confirmed_at=clock()
    )
    session.add(order)
    session.commit()
    return order


def queue_order_email(
    factory: sessionmaker[Session],
    clock: FakeClock,
    order: Order,
    key: str | None = None,
    *,
    column: bool = True,
) -> uuid.UUID:
    with factory() as s, s.begin():
        return jq.enqueue(
            s,
            job_type=SEND_ORDER_CONFIRMATION_EMAIL,
            worker_type=WORKER_BACKEND,
            idempotency_key=key or f"order-email:{order.id}",
            payload={} if column else {"order_id": str(order.id)},
            order_id=order.id if column else None,
            now=clock(),
        ).job_id


def logs(session: Session, order: Order) -> list[EmailLog]:
    session.rollback()
    return list(
        session.scalars(select(EmailLog).where(EmailLog.order_id == order.id).order_by(EmailLog.attempt))
    )


def test_the_confirmation_email_has_the_order_data(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    order = make_order(session, prepared, clock)
    job_id = queue_order_email(factory, clock, order)
    assert email_worker.run_once() is True
    assert reload_job(session, job_id).status == "SUCCEEDED"
    (message,) = sender.sent
    quotation = session.scalars(select(Quotation).where(Quotation.id == prepared.quotation_id)).one()
    assert message.subject == f"Pedido {str(order.id)[:8]} confirmado"
    assert message.attachments == ()
    for body in (message.text_body, message.html_body):
        assert str(order.id) in body
        assert "Estudio interior" in body
        assert rendering.format_moment(order.confirmed_at) in body
        assert quotation.estimated_delivery_date is not None
        assert rendering.format_date(quotation.estimated_delivery_date) in body
        assert f"{rendering.money_es(quotation.total_price)} USD" in body
        assert "no es un compromiso de la transportadora" in body
        assert f"http://localhost:3000/orders/{order.id}" in body
    (log,) = logs(session, order)
    assert (log.status, log.message_type, log.attempt, log.quotation_id) == (
        "ACCEPTED",
        "ORDER_CONFIRMATION",
        1,
        prepared.quotation_id,
    )
    assert log.provider_message_id is not None and log.recipient == message.to


def test_the_order_id_may_come_from_the_payload(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    order = make_order(session, prepared, clock)
    queue_order_email(factory, clock, order, column=False)
    email_worker.run_once()
    assert len(sender.sent) == 1


def test_a_second_job_for_the_same_order_sends_nothing(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    order = make_order(session, prepared, clock)
    first = queue_order_email(factory, clock, order)
    duplicate = queue_order_email(factory, clock, order, key="order-email:manual-resend")
    assert email_worker.run_once() is True and email_worker.run_once() is True
    assert len(sender.sent) == 1 and len(sender.attempts) == 1
    # Which job runs first is not guaranteed (equal due times): one of them sends, the other finds the log.
    outcomes = sorted(
        (job.status, str((job.result or {}).get("outcome")))
        for job in (reload_job(session, first), reload_job(session, duplicate))
    )
    assert outcomes == [("SUCCEEDED", "ALREADY_SENT"), ("SUCCEEDED", "SENT")]
    assert len(logs(session, order)) == 1


def test_the_same_job_twice_sends_one_email(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    order = make_order(session, prepared, clock)
    job_id = queue_order_email(factory, clock, order)
    claimed = jq.claim_next(
        factory,
        worker_type=WORKER_BACKEND,
        job_types=[SEND_ORDER_CONFIRMATION_EMAIL],
        worker_id="x",
        now=clock(),
    )
    assert claimed is not None and claimed.id == job_id
    first = order_email.send_order_confirmation_email(email_worker.deps, claimed)
    second = order_email.send_order_confirmation_email(email_worker.deps, claimed)
    assert (first["outcome"], second["outcome"]) == ("SENT", "ALREADY_SENT")
    assert len(sender.sent) == 1


def test_a_retryable_failure_is_retried_without_a_duplicate(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    order = make_order(session, prepared, clock)
    job_id = queue_order_email(factory, clock, order)
    sender.fail_next(1, retryable=True, error="SMTP 451")
    email_worker.run_once()
    job = reload_job(session, job_id)
    assert (job.status, job.last_error) == ("PENDING", "retryable: SMTP 451")
    assert job.available_at == clock() + timedelta(minutes=1)
    clock.advance(minutes=2)
    email_worker.run_once()
    assert reload_job(session, job_id).status == "SUCCEEDED"
    assert len(sender.sent) == 1
    assert [log.status for log in logs(session, order)] == ["FAILED", "ACCEPTED"]


def test_a_permanent_failure_fails_the_job_and_leaves_the_order(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    order = make_order(session, prepared, clock)
    job_id = queue_order_email(factory, clock, order)
    sender.fail_next(1, retryable=False, error="SMTP 550 recipient refused")
    caplog.set_level("INFO")
    email_worker.run_once()
    assert reload_job(session, job_id).status == "FAILED"
    session.rollback()
    assert session.get(Order, order.id).status == "CONFIRMED"  # type: ignore[union-attr]
    assert any("resend manually" in record.getMessage() for record in caplog.records)  # the admin alert
    assert str(order.id) in "".join(repr(r.__dict__) for r in caplog.records)  # ids only, no address


def test_retries_end_dead_after_six_attempts(
    session: Session,
    factory: sessionmaker[Session],
    prepared: Prepared,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    order = make_order(session, prepared, clock)
    job_id = queue_order_email(factory, clock, order)
    sender.fail_always(retryable=True)
    for _ in range(6):
        clock.advance(hours=2)
        assert email_worker.run_once() is True
    job = reload_job(session, job_id)
    assert (job.status, job.attempts) == ("DEAD", 6)
    assert [log.attempt for log in logs(session, order)] == [1, 2, 3, 4, 5, 6]
    session.rollback()
    assert session.get(Order, order.id).status == "CONFIRMED"  # type: ignore[union-attr]


def test_a_job_without_a_known_order_fails_at_once(
    factory: sessionmaker[Session],
    session: Session,
    email_worker: EmailWorker,
    sender: FakeEmailSender,
    clock: FakeClock,
) -> None:
    with factory() as s, s.begin():
        job_id = jq.enqueue(
            s,
            job_type=SEND_ORDER_CONFIRMATION_EMAIL,
            worker_type=WORKER_BACKEND,
            idempotency_key="order-email:ghost",
            payload={"order_id": str(uuid.uuid4())},
            now=clock(),
        ).job_id
    email_worker.run_once()
    job = reload_job(session, job_id)
    assert (job.status, job.last_error) == ("FAILED", "order not found")
    assert sender.attempts == []
