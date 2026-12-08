"""Routes: POST /products/{id}/validate-configuration (no persistence) and POST /products/{id}/model."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.database import get_session
from app.infrastructure.catalog.service import CatalogService
from app.modules.authentication.dependencies import require_user
from app.modules.configuration import domain, service
from app.modules.configuration.schemas import (
    ConfigurationErrorResponse,
    ConfigurationRequest,
    ConfigurationValidationResponse,
    ModelPartResponse,
    ProductModelResponse,
)
from app.modules.users.models import User

router = APIRouter(prefix="/products", tags=["products"])


def get_catalog(request: Request) -> CatalogService | None:
    """The 3D catalog service of the app, or ``None`` when CATALOG_ENABLED is false."""
    catalog: CatalogService | None = getattr(request.app.state, "catalog", None)
    return catalog


@router.post("/{product_id}/validate-configuration", response_model=ConfigurationValidationResponse)
def validate_configuration(
    product_id: uuid.UUID,
    body: ConfigurationRequest,
    _user: Annotated[User, Depends(require_user)],
    session: Annotated[Session, Depends(get_session)],
) -> ConfigurationValidationResponse:
    result = service.validate_for_product(session, product_id, body.configuration)
    return ConfigurationValidationResponse(
        valid=result.valid,
        normalized_configuration=domain.configuration_to_json(result.normalized) if result.valid else None,
        errors=[
            ConfigurationErrorResponse(parameter=e.parameter, code=e.code, message=e.message)
            for e in result.errors
        ],
    )


@router.post(
    "/{product_id}/model",
    response_model=ProductModelResponse,
    responses={404: {"description": "Unknown product, or no 3D model (code MODEL_NOT_AVAILABLE)"}},
)
def get_product_model(
    product_id: uuid.UUID,
    body: ConfigurationRequest,
    _user: Annotated[User, Depends(require_user)],
    session: Annotated[Session, Depends(get_session)],
    catalog: Annotated[CatalogService | None, Depends(get_catalog)],
) -> ProductModelResponse:
    entry, links, version = service.model_for_configuration(session, catalog, product_id, body.configuration)
    return ProductModelResponse(
        catalog_version=version,
        glb_url=links.glb_url,
        poster_url=links.poster_url,
        expires_at=links.expires_at,
        parts=[ModelPartResponse(name=part.name, label=part.label) for part in entry.parts],
    )
