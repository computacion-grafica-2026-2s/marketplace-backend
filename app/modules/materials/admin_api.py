"""Admin routes for materials, prices, pricing parameters and transport rates (role ADMIN only).

Routers hold no business logic: ``admin_service`` owns the transactions and the audit rows.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.clock import Clock, get_clock
from app.core.config import Settings
from app.core.database import get_session
from app.core.pagination import Page, PageQuery, PageSizeQuery
from app.modules.authentication.dependencies import get_app_settings, require_admin
from app.modules.materials import admin_service as service
from app.modules.materials.admin_schemas import (
    MaterialAdminResponse,
    MaterialCreate,
    MaterialUpdate,
    PriceCreate,
    PriceResponse,
    PricingParameterCreate,
    PricingParameterList,
    PricingParameterResponse,
    TransportRatePut,
    TransportRateResponse,
)
from app.modules.users.models import User

router = APIRouter(prefix="/admin", tags=["admin"])

SessionDep = Annotated[Session, Depends(get_session)]
ClockDep = Annotated[Clock, Depends(get_clock)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
AdminDep = Annotated[User, Depends(require_admin)]


@router.get(
    "/materials",
    response_model=Page[MaterialAdminResponse],
    summary="List materials with stock and current price",
)
def list_materials(
    _admin: AdminDep,
    session: SessionDep,
    clock: ClockDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    is_active: bool | None = None,
) -> Page[MaterialAdminResponse]:
    return service.list_materials(session, clock(), page, page_size, is_active)


@router.post("/materials", status_code=201, response_model=MaterialAdminResponse, summary="Create a material")
def create_material(
    body: MaterialCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> MaterialAdminResponse:
    return service.create_material(session, admin, body, clock())


@router.patch(
    "/materials/{material_id}",
    response_model=MaterialAdminResponse,
    summary="Update material fields (name, description, unit, lead time, active flag). Not stock, not price",
)
def update_material(
    material_id: uuid.UUID, body: MaterialUpdate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> MaterialAdminResponse:
    return service.update_material(session, admin, material_id, body, clock())


@router.get(
    "/materials/{material_id}/prices",
    response_model=Page[PriceResponse],
    summary="Price history of a material, newest first",
)
def list_material_prices(
    material_id: uuid.UUID,
    _admin: AdminDep,
    session: SessionDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
) -> Page[PriceResponse]:
    return service.list_prices(session, material_id, page, page_size)


@router.post(
    "/prices",
    status_code=201,
    response_model=PriceResponse,
    summary="Append a new effective-dated material price (never edits history)",
)
def create_price(
    body: PriceCreate, admin: AdminDep, session: SessionDep, clock: ClockDep, settings: SettingsDep
) -> PriceResponse:
    return service.create_price(session, admin, body, clock(), settings.DEFAULT_CURRENCY)


@router.get(
    "/pricing-parameters",
    response_model=PricingParameterList,
    summary="Pricing parameters: current value and history of every key",
)
def list_pricing_parameters(_admin: AdminDep, session: SessionDep, clock: ClockDep) -> PricingParameterList:
    return service.list_pricing_parameters(session, clock())


@router.post(
    "/pricing-parameters",
    status_code=201,
    response_model=PricingParameterResponse,
    summary="Append a new effective-dated pricing parameter value (never edits history)",
)
def create_pricing_parameter(
    body: PricingParameterCreate, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> PricingParameterResponse:
    return service.create_pricing_parameter(session, admin, body, clock())


@router.get("/transport-rates", response_model=list[TransportRateResponse], summary="List transport rates")
def list_transport_rates(_admin: AdminDep, session: SessionDep) -> list[TransportRateResponse]:
    return service.list_transport_rates(session)


@router.put(
    "/transport-rates",
    response_model=TransportRateResponse,
    summary="Create or replace the transport rate of a destination (country and optional region)",
)
def put_transport_rate(
    body: TransportRatePut, admin: AdminDep, session: SessionDep, clock: ClockDep, settings: SettingsDep
) -> TransportRateResponse:
    return service.put_transport_rate(session, admin, body, clock(), settings.DEFAULT_CURRENCY)
