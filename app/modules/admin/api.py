"""Admin routes that combine several modules: products and parameters, job monitoring and the audit log.

Role ADMIN only (``require_admin``: 401 without a token, 403 for customers). Routers hold no business logic.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.clock import Clock, get_clock
from app.core.database import get_session
from app.core.pagination import Page, PageQuery, PageSizeQuery
from app.modules.admin import operations, products
from app.modules.admin.operations import (
    AuditLogEntry,
    JobResponse,
    JobStatusValue,
    JobTypeValue,
    WorkerTypeValue,
)
from app.modules.authentication.dependencies import require_admin
from app.modules.products.admin_schemas import (
    AdminParameterResponse,
    AdminProductDetail,
    AdminProductResponse,
    ParameterCreate,
    ParameterUpdate,
    ProductCreate,
    ProductType,
    ProductUpdate,
)
from app.modules.users.models import User

router = APIRouter(prefix="/admin", tags=["admin"])

SessionDep = Annotated[Session, Depends(get_session)]
ClockDep = Annotated[Clock, Depends(get_clock)]
AdminDep = Annotated[User, Depends(require_admin)]


# --------------------------------------------------------------------------------- products
@router.get(
    "/products",
    response_model=Page[AdminProductResponse],
    summary="All products, COMPONENT and inactive ones included",
)
def list_products(
    _admin: AdminDep,
    session: SessionDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    product_type: ProductType | None = None,
    is_active: bool | None = None,
) -> Page[AdminProductResponse]:
    return products.list_products(session, product_type, is_active, page, page_size)


@router.post(
    "/products",
    status_code=201,
    response_model=AdminProductDetail,
    summary="Create a product or component (inactive by default)",
)
def create_product(
    body: ProductCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> AdminProductDetail:
    return products.create_product(session, admin, body, clock())


@router.get(
    "/products/{product_id}", response_model=AdminProductDetail, summary="One product with its parameters"
)
def get_product(product_id: uuid.UUID, _admin: AdminDep, session: SessionDep) -> AdminProductDetail:
    return products.get_product(session, product_id)


@router.patch(
    "/products/{product_id}",
    response_model=AdminProductDetail,
    summary="Update product fields. Activating a SELLABLE product validates its production structure",
)
def update_product(
    product_id: uuid.UUID, body: ProductUpdate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> AdminProductDetail:
    return products.update_product(session, admin, product_id, body, clock())


@router.post(
    "/products/{product_id}/parameters",
    status_code=201,
    response_model=AdminParameterResponse,
    summary="Add a parameter definition to a product",
)
def create_parameter(
    product_id: uuid.UUID, body: ParameterCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> AdminParameterResponse:
    return products.create_parameter(session, admin, product_id, body, clock())


@router.patch(
    "/products/{product_id}/parameters/{parameter_id}",
    response_model=AdminParameterResponse,
    summary="Update a parameter definition (the name cannot change)",
)
def update_parameter(
    product_id: uuid.UUID,
    parameter_id: uuid.UUID,
    body: ParameterUpdate,
    admin: AdminDep,
    session: SessionDep,
    clock: ClockDep,
) -> AdminParameterResponse:
    return products.update_parameter(session, admin, product_id, parameter_id, body, clock())


@router.delete(
    "/products/{product_id}/parameters/{parameter_id}",
    status_code=204,
    summary="Delete a parameter definition that no active formula or condition reads",
)
def delete_parameter(
    product_id: uuid.UUID, parameter_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> Response:
    products.delete_parameter(session, admin, product_id, parameter_id, clock())
    return Response(status_code=204)


# ------------------------------------------------------------------------------------ jobs
@router.get(
    "/jobs",
    response_model=Page[JobResponse],
    summary="Job monitoring: status, attempts, last error and timestamps (never payload or result)",
)
def list_jobs(
    _admin: AdminDep,
    session: SessionDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    status: JobStatusValue | None = None,
    job_type: JobTypeValue | None = None,
    worker_type: WorkerTypeValue | None = None,
) -> Page[JobResponse]:
    return operations.list_jobs(
        session, status=status, job_type=job_type, worker_type=worker_type, page=page, page_size=page_size
    )


@router.post(
    "/jobs/{job_id}/retry",
    response_model=JobResponse,
    summary="Retry a DEAD or FAILED job (back to PENDING with attempts 0)",
)
def retry_job(job_id: uuid.UUID, admin: AdminDep, session: SessionDep, clock: ClockDep) -> JobResponse:
    return operations.retry_job(session, admin, job_id, clock())


# ------------------------------------------------------------------------------- audit log
@router.get(
    "/audit-log", response_model=Page[AuditLogEntry], summary="Audit log of admin changes, newest first"
)
def list_audit_log(
    _admin: AdminDep,
    session: SessionDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor: uuid.UUID | None = None,
) -> Page[AuditLogEntry]:
    return operations.list_audit_log(
        session, entity_type=entity_type, entity_id=entity_id, actor=actor, page=page, page_size=page_size
    )
