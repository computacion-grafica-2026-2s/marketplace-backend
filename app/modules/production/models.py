"""Persistence models owned by the production module.

Tables: product_components, production_operations, operation_dependencies,
operation_component_inputs, operation_materials.
"""

import uuid
from decimal import Decimal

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
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.persistence.base import Base, uuid_pk


class ProductComponent(Base):
    __tablename__ = "product_components"
    __table_args__ = (
        UniqueConstraint("parent_product_id", "name", name="product_components_parent_product_id_name_key"),
        CheckConstraint(
            "component_product_id IS NULL OR component_product_id <> parent_product_id",
            name="product_components_check",
        ),
        Index("ix_product_components_parent", "parent_product_id"),
        Index("ix_product_components_component", "component_product_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    parent_product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    # Reusable catalog component, or NULL for an internal (non-catalog) component.
    component_product_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("products.id", ondelete="RESTRICT")
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # Restricted expression, see docs/phase1/02.
    quantity_formula: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'1'"))
    is_active: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))


class ProductionOperation(Base):
    __tablename__ = "production_operations"
    __table_args__ = (
        CheckConstraint(
            "operation_type IN ('FABRICATION', 'ASSEMBLY', 'PACKAGING', 'TRANSPORTATION')",
            name="production_operations_operation_type_check",
        ),
        CheckConstraint(
            "duration_source IN ('FIXED', 'TRANSPORT_RATE')",
            name="production_operations_duration_source_check",
        ),
        CheckConstraint(
            "duration_days IS NULL OR duration_days >= 0",
            name="production_operations_duration_days_check",
        ),
        CheckConstraint(
            "duration_source <> 'TRANSPORT_RATE' OR "
            "(operation_type = 'TRANSPORTATION' AND duration_days IS NULL)",
            name="production_operations_check",
        ),
        Index("ix_operations_product", "product_id"),
        Index("ix_operations_component", "product_component_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    # Product that owns the operation. For an operation of a reusable component this is the
    # component product.
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    # Only for operations of an internal component (component_product_id IS NULL on that row).
    product_component_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("product_components.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    operation_type: Mapped[str] = mapped_column(Text, nullable=False)
    # FIXED uses duration_days. TRANSPORT_RATE takes the duration from transport_rates.
    duration_source: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'FIXED'"))
    # NULL = unknown.
    duration_days: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    # Optional boolean expression over parameters.
    condition_expr: Mapped[str | None] = mapped_column(Text)
    # Presentation only, never used for scheduling.
    sequence_hint: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))


class OperationDependency(Base):
    __tablename__ = "operation_dependencies"
    __table_args__ = (
        UniqueConstraint(
            "predecessor_operation_id",
            "successor_operation_id",
            name="operation_dependencies_predecessor_operation_id_successor_o_key",
        ),
        CheckConstraint(
            "predecessor_operation_id <> successor_operation_id", name="operation_dependencies_check"
        ),
        Index("ix_op_deps_successor", "successor_operation_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    predecessor_operation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("production_operations.id", ondelete="CASCADE"), nullable=False
    )
    successor_operation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("production_operations.id", ondelete="CASCADE"), nullable=False
    )


class OperationComponentInput(Base):
    """An operation may require a whole component to be finished (all its terminal operations)."""

    __tablename__ = "operation_component_inputs"
    __table_args__ = (
        UniqueConstraint(
            "operation_id",
            "product_component_id",
            name="operation_component_inputs_operation_id_product_component_i_key",
        ),
        Index("ix_op_comp_inputs_component", "product_component_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    operation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("production_operations.id", ondelete="CASCADE"), nullable=False
    )
    product_component_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("product_components.id", ondelete="CASCADE"), nullable=False
    )


class OperationMaterial(Base):
    __tablename__ = "operation_materials"
    __table_args__ = (
        UniqueConstraint(
            "operation_id", "material_id", name="operation_materials_operation_id_material_id_key"
        ),
        Index("ix_operation_materials_material", "material_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    operation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("production_operations.id", ondelete="CASCADE"), nullable=False
    )
    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("materials.id", ondelete="RESTRICT"), nullable=False
    )
    # Restricted expression, in the material's unit.
    quantity_formula: Mapped[str] = mapped_column(Text, nullable=False)
