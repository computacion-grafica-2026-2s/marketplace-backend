"""Handler of the ``SEND_ORDER_CONFIRMATION_EMAIL`` job.

A short plain-text and HTML confirmation: order id, product, confirmed date, the delivery estimate with its
disclaimer, and a link to ``APP_BASE_URL/orders/{order_id}``. The order comes from the job's ``order_id``
column (or ``order_id`` in the payload). The content is rendered from the order, the quotation snapshot and
the user.

Idempotent: when an ``ACCEPTED`` ``email_logs`` row of type ``ORDER_CONFIRMATION`` exists for the
order, nothing
is sent. Retry behavior is the same as for the quotation email: a retryable failure raises
``EmailRetryableError``; a permanent failure is a non-retryable error. The order stays
``CONFIRMED`` either way
(the policy asks for an admin alert: the final hook writes an ERROR log line with the order id).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.infrastructure.email.base import EmailMessage
from app.infrastructure.job_queue.queue import ClaimedJob, FinalHook, NonRetryableJobError
from app.modules.notifications import rendering, repository
from app.modules.notifications.errors import EmailRetryableError
from app.modules.notifications.ports import EmailDependencies
from app.modules.notifications.quotation_email import send_safely
from app.modules.products import service as products_service
from app.modules.quotations.models import Quotation
from app.modules.users.models import User

logger = logging.getLogger("app.notifications.order_email")

OUTCOME_SENT = "SENT"
OUTCOME_ALREADY_SENT = "ALREADY_SENT"


def _order_id(job: ClaimedJob) -> uuid.UUID | None:
    if job.order_id is not None:
        return job.order_id
    value = job.payload.get("order_id")
    try:
        return uuid.UUID(str(value)) if value is not None else None
    except ValueError:
        return None


def alert_hook() -> FinalHook:
    """The job is final without a delivered email: leave an alert for the operators (ids only)."""

    def hook(_session: Session, job: ClaimedJob) -> None:
        logger.error(
            "order confirmation email was not delivered, resend manually",
            extra={"job_id": str(job.id), "order_id": None if job.order_id is None else str(job.order_id)},
        )

    return hook


def send_order_confirmation_email(deps: EmailDependencies, job: ClaimedJob) -> dict[str, Any]:
    order_id = _order_id(job)
    if order_id is None:
        raise NonRetryableJobError("the job has no order")
    extra = {"job_id": str(job.id), "order_id": str(order_id)}

    with deps.factory() as session:
        if (
            repository.find_accepted(
                session, message_type=repository.MESSAGE_ORDER_CONFIRMATION, order_id=order_id
            )
            is not None
        ):
            logger.info("order confirmation skipped, already sent", extra=extra)
            return {"outcome": OUTCOME_ALREADY_SENT}
        order = deps.lookup_order(session, order_id)
        if order is None:
            raise NonRetryableJobError("order not found")
        quotation = session.get(Quotation, order.quotation_id)
        user = session.get(User, order.user_id)
        product = (
            None if quotation is None else products_service.get_product_any(session, quotation.product_id)
        )
        if quotation is None or user is None or product is None:
            raise NonRetryableJobError("order data incomplete")
        quotation_id = quotation.id
        recipient = user.email
        content = rendering.OrderEmailInput(
            order_id=str(order.id),
            product_name=product.name,
            confirmed_at=order.confirmed_at,
            estimate_status=quotation.estimate_status,
            estimated_delivery_date=quotation.estimated_delivery_date,
            order_url=f"{str(deps.settings.APP_BASE_URL).rstrip('/')}/orders/{order.id}",
            logo_url=rendering.logo_link(str(deps.settings.APP_BASE_URL)),
            customer_name=user.name,
            total_price=quotation.total_price,
            currency=quotation.currency,
        )

    rendered = rendering.render_order_confirmation_email(content)
    message = EmailMessage(
        to=recipient,
        subject=rendered.subject,
        text_body=rendered.text_body,
        html_body=rendered.html_body,
    )
    with deps.factory() as session, session.begin():
        log_id = repository.insert_pending(
            session,
            quotation_id=quotation_id,
            order_id=order_id,
            job_id=job.id,
            recipient=recipient,
            message_type=repository.MESSAGE_ORDER_CONFIRMATION,
            delivery_mode="ATTACHMENT",  # the column is NOT NULL; this email has no attachment or link
            attempt=job.attempts,
            now=deps.clock(),
        )
    result = send_safely(deps, message)
    with deps.factory() as session, session.begin():
        if result.accepted:
            repository.mark_accepted(session, log_id, result.provider_message_id, deps.clock())
        else:
            repository.mark_failed(session, log_id, result.error)
    if result.accepted:
        logger.info("order confirmation email accepted", extra=extra)
        return {"outcome": OUTCOME_SENT}
    logger.warning(f"order confirmation send failed, retryable={result.retryable}", extra=extra)
    if result.retryable:
        raise EmailRetryableError(result.error or "send failed")
    raise NonRetryableJobError(f"permanent send failure: {result.error or 'send failed'}")
