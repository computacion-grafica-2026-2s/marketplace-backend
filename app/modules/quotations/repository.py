"""Queries on ``quotations``. Only the quotations module uses this.

Every customer read filters on ``user_id`` here, so a foreign id is indistinguishable from an
unknown one (the caller reports 404).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Text, cast, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CALCULATE_QUOTATION
from app.modules.quotations.models import Quotation


def get_owned(session: Session, quotation_id: uuid.UUID, user_id: uuid.UUID) -> Quotation | None:
    return session.scalar(select(Quotation).where(Quotation.id == quotation_id, Quotation.user_id == user_id))


def list_owned(
    session: Session, user_id: uuid.UUID, status: str | None, page: int, page_size: int
) -> tuple[list[Quotation], int]:
    conditions = [Quotation.user_id == user_id]
    if status is not None:
        conditions.append(Quotation.status == status)
    total = session.scalar(select(func.count()).select_from(Quotation).where(*conditions)) or 0
    rows = session.scalars(
        select(Quotation)
        .where(*conditions)
        .order_by(Quotation.created_at.desc(), Quotation.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return list(rows), total


def lock_idempotency_key(session: Session, user_id: uuid.UUID, key: str) -> None:
    """Serialize concurrent creations with the same user and client key until the transaction ends."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"),
        {"name": f"quotation-create:{user_id}:{key}"},
    )


def find_by_client_key(
    session: Session,
    *,
    user_id: uuid.UUID,
    client_key: str,
    product_id: uuid.UUID,
    configuration: dict[str, Any],
    destination: dict[str, Any],
    since: datetime,
) -> Quotation | None:
    """A quotation of this user, created since ``since``, with the same product, configuration and
    destination, whose first calculation job carries ``client_key`` in its payload."""
    statement = (
        select(Quotation)
        .join(Job, Job.quotation_id == Quotation.id)
        .where(
            Quotation.user_id == user_id,
            Quotation.product_id == product_id,
            Quotation.created_at >= since,
            Quotation.configuration == cast(configuration, JSONB),
            Quotation.destination == cast(destination, JSONB),
            Job.job_type == CALCULATE_QUOTATION,
            Job.idempotency_key == func.concat("calc:", cast(Quotation.id, Text), ":1"),
            Job.payload["client_idempotency_key"].astext == client_key,
        )
        .order_by(Quotation.created_at, Quotation.id)
        .limit(1)
    )
    return session.scalar(statement)
