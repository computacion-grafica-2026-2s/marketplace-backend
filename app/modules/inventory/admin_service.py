"""Admin inventory use cases: manual stock adjustment and the reconciliation report.

The adjustment locks the material row ``FOR UPDATE`` (through ``lock_materials``, the same function the
confirmation uses), so a concurrent confirmation either runs before it (the adjustment sees the larger
``reserved_quantity``) or after it (the confirmation sees the new ``on_hand_quantity``). The new value can
never be below ``reserved_quantity`` (409 ``STOCK_BELOW_RESERVED``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.decimals import Quantity, decimal_text
from app.core.exceptions import ConflictError, ErrorDetail
from app.modules.inventory import service as inventory
from app.modules.materials import audit
from app.modules.materials.admin_service import MaterialNotFoundError
from app.modules.materials.models import Material
from app.modules.users.models import User

ENTITY_INVENTORY = "INVENTORY"
ACTION_STOCK_ADJUSTED = "STOCK_ADJUSTED"


class InventoryAdjust(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_on_hand_quantity: Quantity
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class InventoryResponse(BaseModel):
    material_id: uuid.UUID
    code: str
    on_hand_quantity: str
    reserved_quantity: str
    available_quantity: str


class StockDiscrepancyResponse(BaseModel):
    material_id: uuid.UUID
    code: str
    reserved_quantity: str
    active_reservations_quantity: str


class StockReconciliationReport(BaseModel):
    ok: bool = Field(
        description="true when reserved_quantity equals the sum of ACTIVE reservations everywhere"
    )
    checked_at: datetime
    discrepancies: list[StockDiscrepancyResponse]


class StockBelowReservedError(ConflictError):
    code = "STOCK_BELOW_RESERVED"

    def __init__(self, reserved: Decimal) -> None:
        super().__init__(
            "The on-hand quantity cannot be below the reserved quantity.",
            details=[ErrorDetail("new_on_hand_quantity", f"must be at least {decimal_text(reserved)}")],
        )


def _response(material_id: uuid.UUID, code: str, on_hand: Decimal, reserved: Decimal) -> InventoryResponse:
    return InventoryResponse(
        material_id=material_id,
        code=code,
        on_hand_quantity=decimal_text(on_hand) or "0",
        reserved_quantity=decimal_text(reserved) or "0",
        available_quantity=decimal_text(on_hand - reserved) or "0",
    )


def adjust_on_hand(
    session: Session, actor: User, material_id: uuid.UUID, body: InventoryAdjust, now: datetime
) -> InventoryResponse:
    try:
        stock = inventory.lock_materials(session, [material_id]).get(material_id)
        if stock is None:
            raise MaterialNotFoundError()
        if body.new_on_hand_quantity < stock.reserved:
            raise StockBelowReservedError(stock.reserved)
        session.execute(
            update(Material)
            .where(Material.id == material_id)
            .values(on_hand_quantity=body.new_on_hand_quantity)
        )
        audit.record(
            session,
            actor_user_id=actor.id,
            action=ACTION_STOCK_ADJUSTED,
            entity_type=ENTITY_INVENTORY,
            entity_id=material_id,
            before={
                "on_hand_quantity": decimal_text(stock.on_hand),
                "reserved_quantity": decimal_text(stock.reserved),
            },
            after={
                "on_hand_quantity": decimal_text(body.new_on_hand_quantity),
                "reserved_quantity": decimal_text(stock.reserved),
                "reason": body.reason,
            },
            now=now,
        )
        session.commit()
        return _response(material_id, stock.code, body.new_on_hand_quantity, stock.reserved)
    except BaseException:
        session.rollback()
        raise


def reconciliation_report(session: Session, now: datetime) -> StockReconciliationReport:
    rows = inventory.find_discrepancies(session)
    return StockReconciliationReport(
        ok=not rows,
        checked_at=now,
        discrepancies=[
            StockDiscrepancyResponse(
                material_id=row.material_id,
                code=row.code,
                reserved_quantity=decimal_text(row.reserved_quantity) or "0",
                active_reservations_quantity=decimal_text(row.active_reservations) or "0",
            )
            for row in rows
        ],
    )
