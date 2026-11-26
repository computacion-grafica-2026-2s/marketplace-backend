"""Queries on ``products`` and ``product_parameters``. Only the products module uses this."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.products.models import Product, ProductParameter

SELLABLE = "SELLABLE"


def list_active_sellable(session: Session) -> list[Product]:
    stmt = (
        select(Product)
        .where(Product.is_active.is_(True), Product.product_type == SELLABLE)
        .order_by(Product.name, Product.code)
    )
    return list(session.scalars(stmt))


def get_active_sellable(session: Session, product_id: uuid.UUID) -> Product | None:
    stmt = select(Product).where(
        Product.id == product_id, Product.is_active.is_(True), Product.product_type == SELLABLE
    )
    return session.scalar(stmt)


def get_by_id(session: Session, product_id: uuid.UUID) -> Product | None:
    return session.get(Product, product_id)


def list_by_ids(session: Session, product_ids: set[uuid.UUID]) -> list[Product]:
    if not product_ids:
        return []
    return list(session.scalars(select(Product).where(Product.id.in_(product_ids))))


def list_parameters(session: Session, product_id: uuid.UUID) -> list[ProductParameter]:
    stmt = (
        select(ProductParameter)
        .where(ProductParameter.product_id == product_id)
        .order_by(ProductParameter.display_order, ProductParameter.name)
    )
    return list(session.scalars(stmt))
