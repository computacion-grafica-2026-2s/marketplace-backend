"""Route: POST /products/{id}/validate-configuration (no persistence)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_session
from app.modules.authentication.dependencies import require_user
from app.modules.configuration import domain, service
from app.modules.configuration.schemas import (
    ConfigurationErrorResponse,
    ConfigurationRequest,
    ConfigurationValidationResponse,
)
from app.modules.users.models import User

router = APIRouter(prefix="/products", tags=["products"])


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
