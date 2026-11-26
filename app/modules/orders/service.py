"""Orders service interface.

Customer reads (own orders only, a foreign id is a 404) and the small read-only lookup used by the
notifications module. Confirmation lives in ``confirmation.py`` and the admin lifecycle in ``admin.py``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.modules.orders import repository
from app.modules.orders.errors import OrderNotFoundError
from app.modules.orders.models import Order
from app.modules.orders.schemas import AdminOrderPage, AdminOrderResponse, OrderPage, OrderResponse
from app.modules.products import service as products_service
from app.modules.quotations import service as quotations_service
from app.modules.users import service as users_service
from app.modules.users.models import User


@dataclass(frozen=True)
class OrderSummary:
    id: uuid.UUID
    quotation_id: uuid.UUID
    user_id: uuid.UUID
    status: str
    confirmed_at: datetime


def get_order_summary(session: Session, order_id: uuid.UUID) -> OrderSummary | None:
    order = session.get(Order, order_id)
    if order is None:
        return None
    return OrderSummary(order.id, order.quotation_id, order.user_id, order.status, order.confirmed_at)


def build_responses(session: Session, orders: list[Order]) -> list[OrderResponse]:
    quotations = quotations_service.get_quotations_by_ids(session, {order.quotation_id for order in orders})
    products = products_service.get_products_by_ids(session, {q.product_id for q in quotations.values()})
    result: list[OrderResponse] = []
    for order in orders:
        quotation = quotations.get(order.quotation_id)
        product = None if quotation is None else products.get(quotation.product_id)
        result.append(OrderResponse.from_rows(order, quotation, product))
    return result


def order_response(session: Session, order: Order) -> OrderResponse:
    return build_responses(session, [order])[0]


def admin_responses(session: Session, orders: list[Order]) -> list[AdminOrderResponse]:
    emails = users_service.emails_by_ids(session, {order.user_id for order in orders})
    return [
        AdminOrderResponse(**base.model_dump(), user_id=order.user_id, user_email=emails.get(order.user_id))
        for order, base in zip(orders, build_responses(session, orders), strict=True)
    ]


def admin_list_page(session: Session, status: str | None, page: int, page_size: int) -> AdminOrderPage:
    rows, total = repository.list_all(session, status, page, page_size)
    return AdminOrderPage(items=admin_responses(session, rows), page=page, page_size=page_size, total=total)


def admin_get_order(session: Session, order_id: uuid.UUID) -> AdminOrderResponse:
    order = repository.get_by_id(session, order_id)
    if order is None:
        raise OrderNotFoundError()
    return admin_responses(session, [order])[0]


def get_owned_order(session: Session, user: User, order_id: uuid.UUID) -> OrderResponse:
    order = repository.get_owned(session, order_id, user.id)
    if order is None:
        raise OrderNotFoundError()
    return order_response(session, order)


def list_page(session: Session, user: User, page: int, page_size: int) -> OrderPage:
    rows, total = repository.list_owned(session, user.id, page, page_size)
    return OrderPage(items=build_responses(session, rows), page=page, page_size=page_size, total=total)
