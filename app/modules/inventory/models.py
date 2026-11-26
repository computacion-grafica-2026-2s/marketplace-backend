"""Persistence model owned by the inventory module: inventory_reservations."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, Index, Numeric, Text, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.persistence.base import TIMESTAMPTZ, Base, created_at_column, uuid_pk


class InventoryReservation(Base):
    __tablename__ = "inventory_reservations"
    __table_args__ = (
        UniqueConstraint("order_id", "material_id", name="inventory_reservations_order_id_material_id_key"),
        CheckConstraint("quantity > 0", name="inventory_reservations_quantity_check"),
        CheckConstraint(
            "status IN ('ACTIVE', 'RELEASED', 'CONSUMED', 'EXPIRED')",
            name="inventory_reservations_status_check",
        ),
        Index(
            "ix_reservations_material_active",
            "material_id",
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False
    )
    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("materials.id", ondelete="RESTRICT"), nullable=False
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'ACTIVE'"))
    reserved_at: Mapped[datetime] = created_at_column()
    released_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
