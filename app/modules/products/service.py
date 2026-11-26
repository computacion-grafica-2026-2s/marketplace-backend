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


def list_parameters(session: Session, product_id: uuid.UUID) -> tuple[Product, list[ProductParameter]]:
    """The catalog product and its parameter definitions ordered by ``display_order``."""
    product = get_catalog_product(session, product_id)
    return product, repository.list_parameters(session, product.id)
