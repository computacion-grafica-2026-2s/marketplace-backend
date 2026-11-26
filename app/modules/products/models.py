"""Persistence models for ``products`` and ``product_parameters`` (products module)."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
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

from app.infrastructure.persistence.base import Base, created_at_column, updated_at_column, uuid_pk


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("product_type IN ('SELLABLE', 'COMPONENT')", name="products_product_type_check"),
        CheckConstraint(
            "product_type = 'COMPONENT' OR inventor_template_id IS NOT NULL", name="products_check"
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    code: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    product_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'SELLABLE'"))
    image_reference: Mapped[str | None] = mapped_column(Text)
    # Logical template id resolved by the CAD worker allowlist. Never a path.
    inventor_template_id: Mapped[str | None] = mapped_column(Text)
    inventor_template_version: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class ProductParameter(Base):
    __tablename__ = "product_parameters"
    __table_args__ = (
        UniqueConstraint("product_id", "name", name="product_parameters_product_id_name_key"),
        CheckConstraint(
            "data_type IN ('NUMBER', 'INTEGER', 'ENUM', 'BOOLEAN')",
            name="product_parameters_data_type_check",
        ),
        CheckConstraint("step_value IS NULL OR step_value > 0", name="product_parameters_step_value_check"),
        CheckConstraint("name ~ '^[a-z][a-z0-9_]*$'", name="product_parameters_name_check"),
        CheckConstraint(
            "min_value IS NULL OR max_value IS NULL OR min_value <= max_value",
            name="product_parameters_check",
        ),
        CheckConstraint(
            "data_type <> 'ENUM' OR (options IS NOT NULL AND jsonb_typeof(options) = 'array')",
            name="product_parameters_check1",
        ),
        CheckConstraint(
            "data_type IN ('NUMBER', 'INTEGER') OR "
            "(min_value IS NULL AND max_value IS NULL AND step_value IS NULL)",
            name="product_parameters_check2",
        ),
        Index("ix_product_parameters_product", "product_id", "display_order"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    # Stable key used in configuration JSON and formulas.
    name: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    inventor_parameter_name: Mapped[str | None] = mapped_column(Text)
    data_type: Mapped[str] = mapped_column(Text, nullable=False)
    default_value: Mapped[Any | None] = mapped_column(JSONB)
    min_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    max_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    step_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    unit: Mapped[str | None] = mapped_column(Text)
    # ENUM: array of {value, label}.
    options: Mapped[Any | None] = mapped_column(JSONB)
    is_required: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
