"""Queries on ``confirmation_tokens`` and ``orders``. Only the orders module uses this.

Customer reads filter on ``user_id`` here, so a foreign order id is indistinguishable from an unknown one.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.orders.models import ConfirmationToken, Order


def lock_token(session: Session, token_hash: bytes) -> ConfirmationToken | None:
    """Step 1 of the confirmation: the token row ``FOR UPDATE`` with fresh values."""
    return session.scalar(
        select(ConfirmationToken)
        .where(ConfirmationToken.token_hash == token_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def lock_tokens_of_quotation(session: Session, quotation_id: uuid.UUID) -> list[ConfirmationToken]:
    """Every token row of the quotation ``FOR UPDATE`` (web confirmation), in id order, with fresh values."""
    return list(
        session.scalars(
            select(ConfirmationToken)
            .where(ConfirmationToken.quotation_id == quotation_id)
            .order_by(ConfirmationToken.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def find_token(session: Session, token_hash: bytes) -> ConfirmationToken | None:
    return session.scalar(select(ConfirmationToken).where(ConfirmationToken.token_hash == token_hash))


def order_for_quotation(session: Session, quotation_id: uuid.UUID) -> Order | None:
    return session.scalar(
        select(Order).where(Order.quotation_id == quotation_id).execution_options(populate_existing=True)
    )


def lock_order(session: Session, order_id: uuid.UUID) -> Order | None:
    return session.scalar(
        select(Order).where(Order.id == order_id).with_for_update().execution_options(populate_existing=True)
    )


def get_owned(session: Session, order_id: uuid.UUID, user_id: uuid.UUID) -> Order | None:
    return session.scalar(select(Order).where(Order.id == order_id, Order.user_id == user_id))


def get_by_id(session: Session, order_id: uuid.UUID) -> Order | None:
    return session.get(Order, order_id)


def list_all(session: Session, status: str | None, page: int, page_size: int) -> tuple[list[Order], int]:
    """Every order (admin overview), newest first, optionally of one status."""
    conditions = [] if status is None else [Order.status == status]
    total = session.scalar(select(func.count()).select_from(Order).where(*conditions)) or 0
    rows = session.scalars(
        select(Order)
        .where(*conditions)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return list(rows), total


def list_owned(session: Session, user_id: uuid.UUID, page: int, page_size: int) -> tuple[list[Order], int]:
    total = session.scalar(select(func.count()).select_from(Order).where(Order.user_id == user_id)) or 0
    rows = session.scalars(
        select(Order)
        .where(Order.user_id == user_id)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return list(rows), total
