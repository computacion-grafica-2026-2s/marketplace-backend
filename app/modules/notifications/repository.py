"""Persistence of ``email_logs`` (the notifications module owns the table).

One row per send attempt: ``PENDING`` before the sender is called, then ``ACCEPTED`` (the provider took the
message, not proof of inbox delivery) or ``FAILED`` with a safe short error text. The recipient address may be
stored here; it must not appear in application logs.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.notifications.models import EmailLog

MESSAGE_QUOTATION = "QUOTATION"
MESSAGE_ORDER_CONFIRMATION = "ORDER_CONFIRMATION"
MAX_ERROR_LENGTH = 500


def insert_pending(
    session: Session,
    *,
    quotation_id: uuid.UUID | None,
    order_id: uuid.UUID | None,
    job_id: uuid.UUID,
    recipient: str,
    message_type: str,
    delivery_mode: str,
    attempt: int,
    now: datetime,
) -> uuid.UUID:
    row = EmailLog(
        quotation_id=quotation_id,
        order_id=order_id,
        job_id=job_id,
        recipient=recipient,
        message_type=message_type,
        delivery_mode=delivery_mode,
        status="PENDING",
        attempt=attempt,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row.id


def mark_accepted(
    session: Session, log_id: uuid.UUID, provider_message_id: str | None, now: datetime
) -> None:
    row = session.get(EmailLog, log_id)
    if row is not None:
        row.status = "ACCEPTED"
        row.provider_message_id = provider_message_id
        row.accepted_at = now
        row.error_details = None


def mark_failed(session: Session, log_id: uuid.UUID, error: str | None) -> None:
    row = session.get(EmailLog, log_id)
    if row is not None:
        row.status = "FAILED"
        row.error_details = (error or "send failed")[:MAX_ERROR_LENGTH]


def find_accepted(
    session: Session,
    *,
    message_type: str,
    quotation_id: uuid.UUID | None = None,
    order_id: uuid.UUID | None = None,
) -> EmailLog | None:
    statement = select(EmailLog).where(EmailLog.message_type == message_type, EmailLog.status == "ACCEPTED")
    if quotation_id is not None:
        statement = statement.where(EmailLog.quotation_id == quotation_id)
    if order_id is not None:
        statement = statement.where(EmailLog.order_id == order_id)
    return session.scalars(statement.order_by(EmailLog.created_at).limit(1)).first()
