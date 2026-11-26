"""Queries on ``quotations``. Only the quotations module uses this.

Every customer read filters on ``user_id`` here, so a foreign id is indistinguishable from an
unknown one (the caller reports 404).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import Text, Uuid, cast, column, func, select, table, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CALCULATE_QUOTATION
from app.modules.quotations.models import Quotation, QuotationMaterial

# Read-only handle on ``orders`` (owned by the orders module, which sits ABOVE quotations in the layering
# contract and so cannot be imported here). Only used to show ``order_id`` on a quotation.
_orders = table("orders", column("id", Uuid), column("quotation_id", Uuid))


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


def any_configuration_has_key(session: Session, product_id: uuid.UUID, name: str) -> bool:
    """Whether some quotation of the product stores a value for the parameter ``name`` (``LIMIT 1`` on the
    product index, so it is cheap)."""
    found = session.scalar(
        select(Quotation.id)
        .where(Quotation.product_id == product_id, Quotation.configuration.has_key(name))
        .limit(1)
    )
    return found is not None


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


def order_ids_for(session: Session, quotation_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """``{quotation_id: order_id}`` for the quotations that have an order (read-only)."""
    ids = list(quotation_ids)
    if not ids:
        return {}
    rows = session.execute(
        select(_orders.c.quotation_id, _orders.c.id).where(_orders.c.quotation_id.in_(ids))
    )
    return {row.quotation_id: row.id for row in rows}


def get_for_update(session: Session, quotation_id: uuid.UUID) -> Quotation | None:
    """The quotation row locked ``FOR UPDATE`` with fresh column values (no ownership filter)."""
    return session.scalar(
        select(Quotation)
        .where(Quotation.id == quotation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def get_by_id(session: Session, quotation_id: uuid.UUID) -> Quotation | None:
    return session.get(Quotation, quotation_id)


def get_many(session: Session, quotation_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Quotation]:
    ids = set(quotation_ids)
    if not ids:
        return {}
    return {row.id: row for row in session.scalars(select(Quotation).where(Quotation.id.in_(ids)))}


def required_materials(session: Session, quotation_id: uuid.UUID) -> list[QuotationMaterial]:
    """Snapshot material rows with ``required_quantity > 0`` (ordered by material id)."""
    return list(
        session.scalars(
            select(QuotationMaterial)
            .where(QuotationMaterial.quotation_id == quotation_id, QuotationMaterial.required_quantity > 0)
            .order_by(QuotationMaterial.material_id)
        )
    )
