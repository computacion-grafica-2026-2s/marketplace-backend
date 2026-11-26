"""Products service interface. Other modules use these functions, not the repository.

Customers only see active SELLABLE products. Anything else (inactive, COMPONENT, unknown id)
is reported as not found.
"""

import uuid

from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.modules.products import repository
from app.modules.products.models import Product, ProductParameter


class ProductNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Product not found.")


def list_catalog(session: Session) -> list[Product]:
    return repository.list_active_sellable(session)


def get_catalog_product(session: Session, product_id: uuid.UUID) -> Product:
    product = repository.get_active_sellable(session, product_id)
    if product is None:
        raise ProductNotFoundError()
    return product


def get_product_any(session: Session, product_id: uuid.UUID) -> Product | None:
    """A product by id whatever its type or state (for existing quotations). ``None`` when unknown."""
    return repository.get_by_id(session, product_id)


def get_products_by_ids(session: Session, product_ids: set[uuid.UUID]) -> dict[uuid.UUID, Product]:
    return {p.id: p for p in repository.list_by_ids(session, product_ids)}


def list_parameter_rows(session: Session, product_id: uuid.UUID) -> list[ProductParameter]:
    """Parameter definitions of any product (no catalog visibility check)."""
    return repository.list_parameters(session, product_id)


def list_parameters(session: Session, product_id: uuid.UUID) -> tuple[Product, list[ProductParameter]]:
    """The catalog product and its parameter definitions ordered by ``display_order``."""
    product = get_catalog_product(session, product_id)
    return product, repository.list_parameters(session, product.id)
