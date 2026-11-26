"""Routes: GET /products, /products/{id}, /products/{id}/parameters (any authenticated user)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_session
from app.modules.authentication.dependencies import require_user
from app.modules.products import service
from app.modules.products.schemas import ProductParameterResponse, ProductResponse, product_response
from app.modules.users.models import User

router = APIRouter(prefix="/products", tags=["products"])

SessionDep = Annotated[Session, Depends(get_session)]
UserDep = Annotated[User, Depends(require_user)]


@router.get("", response_model=list[ProductResponse])
def list_products(_user: UserDep, session: SessionDep) -> list[ProductResponse]:
    return [product_response(p) for p in service.list_catalog(session)]


@router.get("/{product_id}", response_model=ProductResponse)
def get_product(product_id: uuid.UUID, _user: UserDep, session: SessionDep) -> ProductResponse:
    return product_response(service.get_catalog_product(session, product_id))


@router.get("/{product_id}/parameters", response_model=list[ProductParameterResponse])
def list_product_parameters(
    product_id: uuid.UUID, _user: UserDep, session: SessionDep
) -> list[ProductParameterResponse]:
    _product, rows = service.list_parameters(session, product_id)
    return [ProductParameterResponse.from_model(r) for r in rows]
