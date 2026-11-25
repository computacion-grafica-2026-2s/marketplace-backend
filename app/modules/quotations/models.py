"""Persistence models owned by the quotations module: quotations and quotation_materials.

Snapshot columns are immutable once the status passes CALCULATING. The database enforces this
with the quotation_snapshot_guard and quotation_materials_guard triggers (see the migration).
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.persistence.base import (
    TIMESTAMPTZ,
    Base,
    created_at_column,
    updated_at_column,
    uuid_pk,
)


class Quotation(Base):
    __tablename__ = "quotations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'CALCULATING', 'GENERATING_CAD', 'GENERATING_PDF', "
            "'SENDING_EMAIL', 'SENT', 'ACCEPTED', 'EXPIRED', 'FAILED', 'REQUIRES_REVIEW')",
            name="quotations_status_check",
        ),
        CheckConstraint(
            "destination_country_code ~ '^[A-Z]{2}$'",
            name="quotations_destination_country_code_check",
        ),
        CheckConstraint(
            "estimate_status IN ('PENDING', 'AVAILABLE', 'UNAVAILABLE')",
            name="quotations_estimate_status_check",
        ),
        CheckConstraint("total_price IS NULL OR total_price >= 0", name="quotations_total_price_check"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="quotations_currency_check"),
        CheckConstraint("validity_days > 0", name="quotations_validity_days_check"),
        CheckConstraint("expires_at > created_at", name="quotations_check"),
        CheckConstraint(
            "estimate_status <> 'AVAILABLE' OR estimated_delivery_date IS NOT NULL",
            name="quotations_check1",
        ),
        Index("ix_quotations_user_history", "user_id", text("created_at DESC")),
        Index("ix_quotations_product", "product_id"),
        Index("ix_quotations_status", "status"),
        Index(
            "ix_quotations_expiry_open",
            "expires_at",
            postgresql_where=text("status IN ('SENT', 'SENDING_EMAIL')"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("products.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'PENDING'"))
    # Snapshots (immutable once status passes CALCULATING).
    configuration: Mapped[Any] = mapped_column(JSONB, nullable=False)
    destination: Mapped[Any] = mapped_column(JSONB, nullable=False)
    destination_country_code: Mapped[str] = mapped_column(CHAR(2), nullable=False)
    destination_region_code: Mapped[str | None] = mapped_column(Text)
    production_schedule_snapshot: Mapped[Any | None] = mapped_column(JSONB)
    pricing_snapshot: Mapped[Any | None] = mapped_column(JSONB)
    assumptions_snapshot: Mapped[Any | None] = mapped_column(JSONB)
    # Derived summary columns (stage durations in working days).
    procurement_duration: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    fabrication_duration: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    assembly_duration: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    packaging_duration: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    transportation_duration: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    estimated_total_duration: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    estimate_status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'PENDING'"))
    estimated_delivery_date: Mapped[date | None] = mapped_column(Date)
    total_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    validity_days: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    failure_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
    sent_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class QuotationMaterial(Base):
    __tablename__ = "quotation_materials"
    __table_args__ = (
        UniqueConstraint(
            "quotation_id", "material_id", name="quotation_materials_quotation_id_material_id_key"
        ),
        CheckConstraint("required_quantity >= 0", name="quotation_materials_required_quantity_check"),
        CheckConstraint(
            "stock_available_quantity >= 0",
            name="quotation_materials_stock_available_quantity_check",
        ),
        CheckConstraint(
            "planned_stock_quantity >= 0", name="quotation_materials_planned_stock_quantity_check"
        ),
        CheckConstraint("missing_quantity >= 0", name="quotation_materials_missing_quantity_check"),
        CheckConstraint(
            "procurement_lead_time_days IS NULL OR procurement_lead_time_days >= 0",
            name="quotation_materials_procurement_lead_time_days_check",
        ),
        CheckConstraint("unit_price >= 0", name="quotation_materials_unit_price_check"),
        CheckConstraint("subtotal >= 0", name="quotation_materials_subtotal_check"),
        CheckConstraint(
            "planned_stock_quantity + missing_quantity = required_quantity",
            name="quotation_materials_check",
        ),
        Index("ix_quotation_materials_material", "material_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("quotations.id", ondelete="CASCADE"), nullable=False
    )
    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("materials.id", ondelete="RESTRICT"), nullable=False
    )
    # Snapshot columns.
    material_code: Mapped[str] = mapped_column(Text, nullable=False)
    material_name: Mapped[str] = mapped_column(Text, nullable=False)
    unit: Mapped[str] = mapped_column(Text, nullable=False)
    required_quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    # Assumed at quote time.
    stock_available_quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    # min(required, available).
    planned_stock_quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    missing_quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    procurement_lead_time_days: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
