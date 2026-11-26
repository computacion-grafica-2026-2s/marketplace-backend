"""Request and response models of the confirmation and order endpoints (docs/phase3/openapi-draft.yaml)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.modules.orders.models import Order
from app.modules.products.models import Product
from app.modules.quotations.models import Quotation
from app.modules.quotations.schemas import Money, QuotationResponse, money_text

OrderStatusValue = Literal["CONFIRMED", "RESERVATION_FAILED", "IN_PRODUCTION", "COMPLETED", "CANCELLED"]
AdminOrderStatusValue = Literal["IN_PRODUCTION", "COMPLETED", "CANCELLED"]

REASON_ALREADY_CONFIRMED = "ALREADY_CONFIRMED"


class OrderResponse(BaseModel):
    """The order of the OpenAPI draft plus a few safe summary fields taken from the quotation."""

    id: uuid.UUID
    quotation_id: uuid.UUID
    status: OrderStatusValue
    confirmed_at: datetime
    product_name: str | None
    total_price: Money | None
    estimated_delivery_date: date | None

    @classmethod
    def from_rows(cls, order: Order, quotation: Quotation | None, product: Product | None) -> OrderResponse:
        total = None
        if quotation is not None and quotation.total_price is not None:
            total = Money(amount=money_text(quotation.total_price), currency=quotation.currency)
        return cls(
            id=order.id,
            quotation_id=order.quotation_id,
            status=order.status,
            confirmed_at=order.confirmed_at,
            product_name=None if product is None else product.name,
            total_price=total,
            estimated_delivery_date=None if quotation is None else quotation.estimated_delivery_date,
        )


class AdminOrderResponse(OrderResponse):
    """The order as an admin sees it: adds the customer id and email (no other personal data)."""

    user_id: uuid.UUID
    user_email: str | None


class AdminOrderPage(BaseModel):
    items: list[AdminOrderResponse]
    page: int
    page_size: int
    total: int


class OrderPage(BaseModel):
    items: list[OrderResponse]
    page: int
    page_size: int
    total: int


class ConfirmationPreview(BaseModel):
    quotation: QuotationResponse
    can_confirm: bool
    reason: str | None


class OrderStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: AdminOrderStatusValue
