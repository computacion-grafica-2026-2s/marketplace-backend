"""Admin routes: stock adjustment and the stock reconciliation report (role ADMIN only)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.clock import Clock, get_clock
from app.core.database import get_session
from app.modules.authentication.dependencies import require_admin
from app.modules.inventory import admin_service as service
from app.modules.inventory.admin_service import InventoryAdjust, InventoryResponse, StockReconciliationReport
from app.modules.users.models import User

router = APIRouter(prefix="/admin", tags=["admin"])

SessionDep = Annotated[Session, Depends(get_session)]
ClockDep = Annotated[Clock, Depends(get_clock)]
AdminDep = Annotated[User, Depends(require_admin)]


@router.patch(
    "/inventory/{material_id}",
    response_model=InventoryResponse,
    summary="Set the on-hand stock of a material with a reason. Cannot go below the reserved quantity",
)
def adjust_inventory(
    material_id: uuid.UUID, body: InventoryAdjust, admin: AdminDep, session: SessionDep, clock: ClockDep
) -> InventoryResponse:
    return service.adjust_on_hand(session, admin, material_id, body, clock())


@router.get(
    "/reports/stock-reconciliation",
    response_model=StockReconciliationReport,
    summary="Reconciliation: reserved_quantity against the sum of ACTIVE reservations per material",
)
def stock_reconciliation(_admin: AdminDep, session: SessionDep, clock: ClockDep) -> StockReconciliationReport:
    return service.reconciliation_report(session, clock())
