"""Persistence models owned by the materials module.

Tables: materials, material_prices, pricing_parameters, transport_rates, admin_audit_log.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKey,
    Index,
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


class Material(Base):
    __tablename__ = "materials"
    __table_args__ = (
        CheckConstraint("on_hand_quantity >= 0", name="materials_on_hand_quantity_check"),
        CheckConstraint("reserved_quantity >= 0", name="materials_reserved_quantity_check"),
        CheckConstraint(
            "procurement_lead_time_days IS NULL OR procurement_lead_time_days >= 0",
            name="materials_procurement_lead_time_days_check",
        ),
        CheckConstraint("reserved_quantity <= on_hand_quantity", name="materials_check"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    code: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    unit: Mapped[str] = mapped_column(Text, nullable=False)
    on_hand_quantity: Mapped[Decimal] = mapped_column(
        Numeric(18, 4), nullable=False, server_default=text("0")
    )
    reserved_quantity: Mapped[Decimal] = mapped_column(
        Numeric(18, 4), nullable=False, server_default=text("0")
    )
    # NULL = unknown lead time (never treated as zero). Working days.
    procurement_lead_time_days: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    is_active: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class MaterialPrice(Base):
    """Append-only price history. Current price = greatest effective_from <= now()."""

    __tablename__ = "material_prices"
    __table_args__ = (
        UniqueConstraint(
            "material_id", "effective_from", name="material_prices_material_id_effective_from_key"
        ),
        CheckConstraint("unit_price >= 0", name="material_prices_unit_price_check"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="material_prices_currency_check"),
        Index("ix_material_prices_lookup", "material_id", text("effective_from DESC")),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("materials.id", ondelete="RESTRICT"), nullable=False
    )
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    effective_from: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()


class PricingParameter(Base):
    __tablename__ = "pricing_parameters"
    __table_args__ = (
        UniqueConstraint("key", "effective_from", name="pricing_parameters_key_effective_from_key"),
        Index("ix_pricing_parameters_lookup", "key", text("effective_from DESC")),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    # e.g. 'labor_rate_per_day.FABRICATION'
    key: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    unit: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    effective_from: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at_column()


class TransportRate(Base):
    __tablename__ = "transport_rates"
    __table_args__ = (
        CheckConstraint("country_code ~ '^[A-Z]{2}$'", name="transport_rates_country_code_check"),
        CheckConstraint(
            "duration_days IS NULL OR duration_days >= 0", name="transport_rates_duration_days_check"
        ),
        CheckConstraint("price IS NULL OR price >= 0", name="transport_rates_price_check"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="transport_rates_currency_check"),
        Index(
            "ux_transport_rates_dest",
            "country_code",
            text("COALESCE(region_code, '')"),
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    country_code: Mapped[str] = mapped_column(CHAR(2), nullable=False)
    region_code: Mapped[str | None] = mapped_column(Text)
    # NULL = unknown, which yields "estimate unavailable".
    duration_days: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))
    updated_at: Mapped[datetime] = updated_at_column()


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"
    __table_args__ = (Index("ix_audit_entity", "entity_type", "entity_id", text("created_at DESC")),)

    id: Mapped[uuid.UUID] = uuid_pk()
    actor_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    before_value: Mapped[Any | None] = mapped_column(JSONB)
    after_value: Mapped[Any | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_at_column()
