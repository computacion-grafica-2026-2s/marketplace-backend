"""Admin routes for quotation review (role ADMIN only): list, detail and recalculation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.clock import Clock, get_clock
from app.core.database import get_session
from app.core.pagination import Page, PageQuery, PageSizeQuery
from app.modules.authentication.dependencies import require_admin
from app.modules.quotations import admin_service as service
from app.modules.quotations.admin_schemas import AdminQuotationDetail, AdminQuotationItem
from app.modules.quotations.schemas import QuotationStatusResponse, QuotationStatusValue
from app.modules.users.models import User

router = APIRouter(prefix="/admin/quotations", tags=["admin"])

SessionDep = Annotated[Session, Depends(get_session)]
ClockDep = Annotated[Clock, Depends(get_clock)]
AdminDep = Annotated[User, Depends(require_admin)]


def _aware(value: datetime | None) -> datetime | None:
    """A date or time without a zone is read as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@router.get("", response_model=Page[AdminQuotationItem], summary="All quotations with filters (review queue)")
def list_quotations(
    _admin: AdminDep,
    session: SessionDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    status: QuotationStatusValue | None = None,
    user_id: uuid.UUID | None = None,
    product_id: uuid.UUID | None = None,
    created_from: Annotated[
        datetime | None, Query(description="Created at or after (UTC when no zone)")
    ] = None,
    created_to: Annotated[datetime | None, Query(description="Created before (UTC when no zone)")] = None,
) -> Page[AdminQuotationItem]:
    return service.list_page(
        session,
        status=status,
        user_id=user_id,
        product_id=product_id,
        created_from=_aware(created_from),
        created_to=_aware(created_to),
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{quotation_id}",
    response_model=AdminQuotationDetail,
    summary="Quotation detail: failure reason, schedule summary and job states",
)
def get_quotation(quotation_id: uuid.UUID, _admin: AdminDep, session: SessionDep) -> AdminQuotationDetail:
    return service.detail(session, quotation_id)


@router.post(
    "/{quotation_id}/recalculate",
    status_code=202,
    response_model=QuotationStatusResponse,
    summary="Re-run the calculation of a REQUIRES_REVIEW quotation after the data was fixed",
)
def recalculate_quotation(
    quotation_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> QuotationStatusResponse:
    return service.recalculate(session, admin, quotation_id, clock())
