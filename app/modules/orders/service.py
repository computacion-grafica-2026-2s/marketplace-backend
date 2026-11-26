"""Orders service interface used by other parts of the application (read-only so far).

The order creation and confirmation endpoints arrive with task B8.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.modules.orders.models import Order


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
