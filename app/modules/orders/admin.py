"""Admin order lifecycle (docs/phase1/04-state-machines.md).

    CONFIRMED -> IN_PRODUCTION
    IN_PRODUCTION -> COMPLETED               reservations ACTIVE -> CONSUMED, on_hand and reserved decremented
    CONFIRMED | IN_PRODUCTION -> CANCELLED   reservations ACTIVE -> RELEASED, reserved decremented

One transaction per change: the order row is locked first, then (through the inventory service) the
reservations and the material rows in id order, then the audit row is written. Anything else (including
the same status again, RESERVATION_FAILED, or leaving a terminal state) is 409 ``INVALID_STATUS``.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app.modules.inventory import service as inventory
from app.modules.materials import audit
from app.modules.orders import repository
from app.modules.orders.errors import InvalidStatusError, OrderNotFoundError
from app.modules.orders.models import Order
from app.modules.users.models import User

CONFIRMED = "CONFIRMED"
IN_PRODUCTION = "IN_PRODUCTION"
COMPLETED = "COMPLETED"
CANCELLED = "CANCELLED"
RESERVATION_FAILED = "RESERVATION_FAILED"

ORDER_TRANSITIONS: dict[str, frozenset[str]] = {
    CONFIRMED: frozenset({IN_PRODUCTION, CANCELLED}),
    IN_PRODUCTION: frozenset({COMPLETED, CANCELLED}),
    # RESERVATION_FAILED is only entered by the review policy, which is not implemented.
    RESERVATION_FAILED: frozenset(),
    COMPLETED: frozenset(),
    CANCELLED: frozenset(),
}

ACTION_ORDER_STATUS_CHANGED = "ORDER_STATUS_CHANGED"
ENTITY_ORDER = "ORDER"


def change_status(
    session: Session, *, actor: User, order_id: uuid.UUID, new_status: str, now: datetime
) -> Order:
    """Apply one lifecycle transition with its stock effects and audit row. Commits or rolls back."""
    try:
        order = repository.lock_order(session, order_id)
        if order is None:
            raise OrderNotFoundError()
        old_status = order.status
        if new_status not in ORDER_TRANSITIONS.get(old_status, frozenset()):
            raise InvalidStatusError(f"An order in status {old_status} cannot move to {new_status}.")
        if new_status == COMPLETED:
            inventory.consume_order(session, order.id, now)
            order.completed_at = now
        elif new_status == CANCELLED:
            inventory.release_order(session, order.id, now)
            order.cancelled_at = now
        order.status = new_status
        audit.record(
            session,
            actor_user_id=actor.id,
            action=ACTION_ORDER_STATUS_CHANGED,
            entity_type=ENTITY_ORDER,
            entity_id=order.id,
            before={"status": old_status},
            after={"status": new_status},
            now=now,
        )
        session.commit()
        return order
    except BaseException:
        session.rollback()
        raise
