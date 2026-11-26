"""Quotation routes (docs/phase3/openapi-draft.yaml). Routers hold no business logic."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.orm import Session

from app.core.clock import Clock, utc_now
from app.core.config import Settings
from app.core.database import get_session
from app.modules.authentication.dependencies import get_app_settings, require_user
from app.modules.quotations import service
from app.modules.quotations.schemas import (
    QuotationCreate,
    QuotationPage,
    QuotationResponse,
    QuotationStatusResponse,
    QuotationStatusValue,
)
from app.modules.users.models import User

router = APIRouter(prefix="/quotations", tags=["quotations"])


def get_clock(request: Request) -> Clock:
    """The clock of the app (``app.state.clock`` when set, for tests), else the system clock."""
    clock: Clock = getattr(request.app.state, "clock", utc_now)
    return clock


@router.post("", status_code=202, response_model=QuotationStatusResponse)
def create_quotation(
    body: QuotationCreate,
    user: Annotated[User, Depends(require_user)],
    session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> QuotationStatusResponse:
    key = service.validate_idempotency_key(idempotency_key)
    quotation = service.create_quotation(
        session, user=user, request=body, settings=settings, now=clock(), client_key=key
    )
    return QuotationStatusResponse.from_model(quotation)


@router.get("", response_model=QuotationPage)
def list_quotations(
    user: Annotated[User, Depends(require_user)],
    session: Annotated[Session, Depends(get_session)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    status: QuotationStatusValue | None = None,
) -> QuotationPage:
    return service.list_page(session, user, status, page, page_size)


@router.get("/{quotation_id}", response_model=QuotationResponse)
def get_quotation(
    quotation_id: uuid.UUID,
    user: Annotated[User, Depends(require_user)],
    session: Annotated[Session, Depends(get_session)],
) -> QuotationResponse:
    return service.detail(session, user, quotation_id)


@router.get("/{quotation_id}/status", response_model=QuotationStatusResponse)
def get_quotation_status(
    quotation_id: uuid.UUID,
    user: Annotated[User, Depends(require_user)],
    session: Annotated[Session, Depends(get_session)],
) -> QuotationStatusResponse:
    return QuotationStatusResponse.from_model(service.get_owned_quotation(session, user, quotation_id))
