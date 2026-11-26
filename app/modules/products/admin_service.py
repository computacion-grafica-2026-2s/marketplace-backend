"""Data access of the admin product endpoints (products module). No commit and no audit here: the admin
orchestration (``app.modules.admin.products``) validates, audits and commits in one transaction."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.products.models import Product, ProductParameter


def list_products(
    session: Session, product_type: str | None, is_active: bool | None, page: int, page_size: int
) -> tuple[list[Product], int]:
    conditions = []
    if product_type is not None:
        conditions.append(Product.product_type == product_type)
    if is_active is not None:
        conditions.append(Product.is_active.is_(is_active))
    total = session.scalar(select(func.count()).select_from(Product).where(*conditions)) or 0
    rows = session.scalars(
        select(Product)
        .where(*conditions)
        .order_by(Product.code)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return list(rows), total


def find_by_code(session: Session, code: str) -> Product | None:
    return session.scalar(select(Product).where(Product.code == code))


def lock_product(session: Session, product_id: uuid.UUID) -> Product | None:
    """The product row ``FOR UPDATE`` (serializes admin edits of one product)."""
    return session.scalar(
        select(Product)
        .where(Product.id == product_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def add_product(session: Session, row: Product) -> Product:
    session.add(row)
    session.flush()
    return row


def find_parameter(
    session: Session, product_id: uuid.UUID, parameter_id: uuid.UUID
) -> ProductParameter | None:
    return session.scalar(
        select(ProductParameter).where(
            ProductParameter.id == parameter_id, ProductParameter.product_id == product_id
        )
    )


def find_parameter_by_name(session: Session, product_id: uuid.UUID, name: str) -> ProductParameter | None:
    return session.scalar(
        select(ProductParameter).where(
            ProductParameter.product_id == product_id, ProductParameter.name == name
        )
    )


def add_parameter(session: Session, row: ProductParameter) -> ProductParameter:
    session.add(row)
    session.flush()
    return row


def delete_parameter(session: Session, row: ProductParameter) -> None:
    session.delete(row)
    session.flush()
