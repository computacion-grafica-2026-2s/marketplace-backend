"""Inventory service: reservations and the stock counters (``materials.reserved_quantity`` and
``materials.on_hand_quantity``).

Every function works in the CALLER's session and transaction and never commits, so the order, the
reservation rows and the counters change together or not at all.

Lock order (docs/phase2/03-confirmation-and-reservation.md): material rows are always locked
``ORDER BY id FOR UPDATE``. ``lock_materials`` is the only place that does it. The confirmation locks the
token and the quotation before calling it, the admin order transitions lock the order first.

Rejection paths must call nothing from the "write" group (``reserve``, ``release_order``,
``consume_order``): the write functions assume the rows are locked and the check passed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.modules.inventory.models import InventoryReservation
from app.modules.materials.models import Material

ACTIVE = "ACTIVE"
RELEASED = "RELEASED"
CONSUMED = "CONSUMED"


@dataclass(frozen=True)
class Requirement:
    """A quantity of one material that an order needs."""

    material_id: uuid.UUID
    quantity: Decimal


@dataclass(frozen=True)
class StockRow:
    """Counters of a locked material row."""

    id: uuid.UUID
    code: str
    on_hand: Decimal
    reserved: Decimal

    @property
    def available(self) -> Decimal:
        return self.on_hand - self.reserved


@dataclass(frozen=True)
class Shortfall:
    material_id: uuid.UUID
    code: str
    required: Decimal
    available: Decimal

    @property
    def missing(self) -> Decimal:
        return self.required - self.available


@dataclass(frozen=True)
class StockDiscrepancy:
    """A material whose ``reserved_quantity`` differs from the sum of its ACTIVE reservations."""

    material_id: uuid.UUID
    code: str
    reserved_quantity: Decimal
    active_reservations: Decimal


# ---------------------------------------------------------------------------------------- locking


def lock_materials(session: Session, material_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, StockRow]:
    """Lock the material rows ``ORDER BY id FOR UPDATE`` and return their current counters.

    Plain column values are returned (not ORM objects), so nothing stale comes from the identity map.
    """
    ids = sorted(set(material_ids))
    if not ids:
        return {}
    rows = session.execute(
        select(Material.id, Material.code, Material.on_hand_quantity, Material.reserved_quantity)
        .where(Material.id.in_(ids))
        .order_by(Material.id)
        .with_for_update()
    )
    return {row.id: StockRow(row.id, row.code, row.on_hand_quantity, row.reserved_quantity) for row in rows}


def find_shortfalls(stock: dict[uuid.UUID, StockRow], requirements: Sequence[Requirement]) -> list[Shortfall]:
    """Requirements that exceed ``on_hand - reserved`` of the locked rows (a missing row counts as 0)."""
    shortfalls: list[Shortfall] = []
    for need in requirements:
        row = stock.get(need.material_id)
        available = row.available if row is not None else Decimal(0)
        if available < need.quantity:
            code = row.code if row is not None else str(need.material_id)
            shortfalls.append(Shortfall(need.material_id, code, need.quantity, available))
    return shortfalls


# ---------------------------------------------------------------------------------------- writes


def reserve(
    session: Session, order_id: uuid.UUID, requirements: Sequence[Requirement], now: datetime
) -> None:
    """``reserved_quantity += quantity`` and one ACTIVE reservation row per material.

    Call only after ``lock_materials`` and ``find_shortfalls`` returned no shortfall, in the same
    transaction. Requirements with a quantity of zero are skipped.
    """
    for need in sorted(requirements, key=lambda item: item.material_id):
        if need.quantity <= 0:
            continue
        session.execute(
            update(Material)
            .where(Material.id == need.material_id)
            .values(reserved_quantity=Material.reserved_quantity + need.quantity)
        )
        session.add(
            InventoryReservation(
                order_id=order_id,
                material_id=need.material_id,
                quantity=need.quantity,
                status=ACTIVE,
                reserved_at=now,
            )
        )
    session.flush()


def _lock_active_reservations(session: Session, order_id: uuid.UUID) -> list[InventoryReservation]:
    return list(
        session.scalars(
            select(InventoryReservation)
            .where(InventoryReservation.order_id == order_id, InventoryReservation.status == ACTIVE)
            .order_by(InventoryReservation.material_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def release_order(session: Session, order_id: uuid.UUID, now: datetime) -> int:
    """ACTIVE reservations of the order become RELEASED and ``reserved_quantity`` is decremented.

    Material rows are locked in id order first. Returns the number of reservations released.
    """
    reservations = _lock_active_reservations(session, order_id)
    lock_materials(session, [r.material_id for r in reservations])
    for reservation in reservations:  # already ordered by material id
        session.execute(
            update(Material)
            .where(Material.id == reservation.material_id)
            .values(reserved_quantity=Material.reserved_quantity - reservation.quantity)
        )
        reservation.status = RELEASED
        reservation.released_at = now
    session.flush()
    return len(reservations)


def consume_order(session: Session, order_id: uuid.UUID, now: datetime) -> int:
    """ACTIVE reservations of the order become CONSUMED: ``reserved_quantity`` and ``on_hand_quantity``
    both go down by the quantity. Returns the number of reservations consumed."""
    reservations = _lock_active_reservations(session, order_id)
    lock_materials(session, [r.material_id for r in reservations])
    for reservation in reservations:
        session.execute(
            update(Material)
            .where(Material.id == reservation.material_id)
            .values(
                reserved_quantity=Material.reserved_quantity - reservation.quantity,
                on_hand_quantity=Material.on_hand_quantity - reservation.quantity,
            )
        )
        reservation.status = CONSUMED
        reservation.consumed_at = now
    session.flush()
    return len(reservations)


# ---------------------------------------------------------------------------------------- reports


def find_discrepancies(session: Session) -> list[StockDiscrepancy]:
    """Materials whose ``reserved_quantity`` differs from the sum of their ACTIVE reservations.

    Read-only. An empty list means the invariant holds. Backs the admin reconciliation report (task B9).
    """
    active = func.coalesce(
        func.sum(InventoryReservation.quantity).filter(InventoryReservation.status == ACTIVE), 0
    )
    rows = session.execute(
        select(Material.id, Material.code, Material.reserved_quantity, active.label("active"))
        .outerjoin(InventoryReservation, InventoryReservation.material_id == Material.id)
        .group_by(Material.id, Material.code, Material.reserved_quantity)
        .having(Material.reserved_quantity != active)
        .order_by(Material.code)
    )
    return [StockDiscrepancy(row.id, row.code, row.reserved_quantity, row.active) for row in rows]
