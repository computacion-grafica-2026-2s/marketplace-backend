"""Routes: POST /products/{id}/validate-configuration (no persistence) and POST /products/{id}/model.

Both are public. The model route signs storage URLs, so it is limited per client IP
(``MODEL_RATE_LIMIT_PER_MINUTE``).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import get_session
from app.infrastructure.catalog.ondemand import OnDemandClient
from app.infrastructure.catalog.service import CatalogService
from app.modules.authentication.dependencies import client_ip, enforce, get_app_settings, get_rate_limiter
from app.modules.authentication.rate_limit import RateLimiter, Rule
from app.modules.configuration import domain, service
from app.modules.configuration.schemas import (
    ConfigurationErrorResponse,
    ConfigurationRequest,
    ConfigurationValidationResponse,
    ModelPartResponse,
    ProductModelResponse,
)

router = APIRouter(prefix="/products", tags=["products"])

RATE_WINDOW_SECONDS = 60


def limit_model_requests(
    request: Request,
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    enforce(
        limiter,
        Rule(f"model:ip:{client_ip(request)}", settings.MODEL_RATE_LIMIT_PER_MINUTE, RATE_WINDOW_SECONDS),
    )


def get_catalog(request: Request) -> CatalogService | None:
    """The 3D catalog service of the app, or ``None`` when CATALOG_ENABLED is false."""
    catalog: CatalogService | None = getattr(request.app.state, "catalog", None)
    return catalog


def get_ondemand(request: Request) -> OnDemandClient | None:
    """The on-demand build client of the app, or ``None`` when CAD_ONDEMAND_ENABLED is false."""
    ondemand: OnDemandClient | None = getattr(request.app.state, "ondemand", None)
    return ondemand


@router.post("/{product_id}/validate-configuration", response_model=ConfigurationValidationResponse)
def validate_configuration(
    product_id: uuid.UUID,
    body: ConfigurationRequest,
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
    dependencies=[Depends(limit_model_requests)],
    responses={404: {"description": "Unknown product, or no 3D model (code MODEL_NOT_AVAILABLE)"}},
)
def get_product_model(
    product_id: uuid.UUID,
    body: ConfigurationRequest,
    session: Annotated[Session, Depends(get_session)],
    catalog: Annotated[CatalogService | None, Depends(get_catalog)],
    ondemand: Annotated[OnDemandClient | None, Depends(get_ondemand)],
) -> ProductModelResponse:
    entry, links, version = service.model_for_configuration(
        session, catalog, product_id, body.configuration, ondemand
    )
    return ProductModelResponse(
        catalog_version=version,
        glb_url=links.glb_url,
        poster_url=links.poster_url,
        expires_at=links.expires_at,
        parts=[ModelPartResponse(name=part.name, label=part.label) for part in entry.parts],
    )
