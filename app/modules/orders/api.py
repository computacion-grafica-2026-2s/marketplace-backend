"""Confirmation, order and admin-order routes (docs/phase3/openapi-draft.yaml).

Routers hold no business logic.

Both confirmation endpoints share one rate limit per client IP (``CONFIRMATION_RATE_LIMIT_PER_MINUTE``,
default 20). The limiter is the in-process one of the authentication module: it is valid for a single
backend process only. The headers ``Referrer-Policy: no-referrer`` and ``Cache-Control: no-store`` are added
by ``ConfirmationHeadersMiddleware`` to every response under ``/confirmations/``, errors included.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.clock import Clock, get_clock
from app.core.config import Settings
from app.core.database import get_session
from app.core.pagination import PageQuery, PageSizeQuery
from app.modules.authentication.dependencies import (
    client_ip,
    enforce,
    get_app_settings,
    get_rate_limiter,
    require_admin,
    require_user,
)
from app.modules.authentication.rate_limit import RateLimiter, Rule
from app.modules.orders import admin, confirmation, service
from app.modules.orders.schemas import (
    AdminOrderPage,
    AdminOrderResponse,
    ConfirmationPreview,
    OrderPage,
    OrderResponse,
    OrderStatusUpdate,
    OrderStatusValue,
)
from app.modules.users.models import User

CONFIRMATIONS_PATH = "/confirmations/"
RATE_WINDOW_SECONDS = 60

SecuritySettings = Annotated[Settings, Depends(get_app_settings)]
SessionDep = Annotated[Session, Depends(get_session)]
ClockDep = Annotated[Clock, Depends(get_clock)]


def limit_confirmations(
    request: Request,
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
    settings: SecuritySettings,
) -> None:
    enforce(
        limiter,
        Rule(
            f"confirmation:ip:{client_ip(request)}",
            settings.CONFIRMATION_RATE_LIMIT_PER_MINUTE,
            RATE_WINDOW_SECONDS,
        ),
    )


confirmations_router = APIRouter(
    prefix="/confirmations", tags=["confirmations"], dependencies=[Depends(limit_confirmations)]
)
quotation_confirm_router = APIRouter(
    prefix="/quotations", tags=["confirmations"], dependencies=[Depends(limit_confirmations)]
)
orders_router = APIRouter(prefix="/orders", tags=["orders"])
admin_router = APIRouter(prefix="/admin/orders", tags=["admin"])


@confirmations_router.get("/{token}", response_model=ConfirmationPreview)
def preview_confirmation(token: str, session: SessionDep, clock: ClockDep) -> ConfirmationPreview:
    return confirmation.preview(session, token, clock())


@confirmations_router.post("/{token}", response_model=OrderResponse)
def confirm_order(
    token: str,
    user: Annotated[User, Depends(require_user)],
    session: SessionDep,
    clock: ClockDep,
) -> OrderResponse:
    result = confirmation.confirm_with_retry(session, user_id=user.id, raw_token=token, now=clock())
    return service.order_response(session, result.order)


@quotation_confirm_router.post(
    "/{quotation_id}/confirm",
    response_model=OrderResponse,
    summary="Confirm the order of one's own quotation from the web (same transaction as the emailed link)",
)
def confirm_quotation_order(
    quotation_id: uuid.UUID,
    user: Annotated[User, Depends(require_user)],
    session: SessionDep,
    clock: ClockDep,
) -> OrderResponse:
    result = confirmation.confirm_quotation_with_retry(
        session, user_id=user.id, quotation_id=quotation_id, now=clock()
    )
    return service.order_response(session, result.order)


@orders_router.get("", response_model=OrderPage)
def list_orders(
    user: Annotated[User, Depends(require_user)],
    session: SessionDep,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> OrderPage:
    return service.list_page(session, user, page, page_size)


@orders_router.get("/{order_id}", response_model=OrderResponse)
def get_order(
    order_id: uuid.UUID, user: Annotated[User, Depends(require_user)], session: SessionDep
) -> OrderResponse:
    return service.get_owned_order(session, user, order_id)


@admin_router.get("", response_model=AdminOrderPage, summary="All orders with an optional status filter")
def admin_list_orders(
    _admin: Annotated[User, Depends(require_admin)],
    session: SessionDep,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    status: OrderStatusValue | None = None,
) -> AdminOrderPage:
    return service.admin_list_page(session, status, page, page_size)


@admin_router.get("/{order_id}", response_model=AdminOrderResponse, summary="One order (any customer)")
def admin_get_order(
    order_id: uuid.UUID, _admin: Annotated[User, Depends(require_admin)], session: SessionDep
) -> AdminOrderResponse:
    return service.admin_get_order(session, order_id)


@admin_router.patch(
    "/{order_id}/status",
    response_model=OrderResponse,
    summary="Move an order along its lifecycle (IN_PRODUCTION, COMPLETED, CANCELLED)",
)
def update_order_status(
    order_id: uuid.UUID,
    body: OrderStatusUpdate,
    actor: Annotated[User, Depends(require_admin)],
    session: SessionDep,
    clock: ClockDep,
) -> OrderResponse:
    order = admin.change_status(session, actor=actor, order_id=order_id, new_status=body.status, now=clock())
    return service.order_response(session, order)


class ConfirmationHeadersMiddleware:
    """Adds ``Referrer-Policy: no-referrer`` and ``Cache-Control: no-store`` to responses under
    ``{api_prefix}/confirmations/``. A pure ASGI middleware, so error responses are covered too."""

    def __init__(self, app: ASGIApp, api_prefix: str) -> None:
        self.app = app
        self.prefix = f"{api_prefix}{CONFIRMATIONS_PATH}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path", "")).startswith(self.prefix):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"referrer-policy", b"no-referrer"))
                headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)
