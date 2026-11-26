"""Persistence models owned by the orders module: confirmation_tokens and orders."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, LargeBinary, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.persistence.base import (
    TIMESTAMPTZ,
    Base,
    created_at_column,
    updated_at_column,
    uuid_pk,
)


class ConfirmationToken(Base):
    __tablename__ = "confirmation_tokens"
    __table_args__ = (
        CheckConstraint(
            "last_outcome IN ('CONFIRMED', 'REJECTED_EXPIRED', 'REJECTED_STOCK', 'REJECTED_STATUS')",
            name="confirmation_tokens_last_outcome_check",
        ),
        Index("ix_confirmation_tokens_quotation", "quotation_id"),
        # At most one live token per quotation.
        Index(
            "ux_confirmation_tokens_live",
            "quotation_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("quotations.id", ondelete="CASCADE"), nullable=False
    )
    # SHA-256 of a >=256-bit random token. The raw token only appears in the email.
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    revoked_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    last_outcome: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('CONFIRMED', 'RESERVATION_FAILED', 'IN_PRODUCTION', 'COMPLETED', 'CANCELLED')",
            name="orders_status_check",
        ),
        Index("ix_orders_user_history", "user_id", text("created_at DESC")),
        Index("ix_orders_status", "status"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    # unique: idempotency guard (one order per quotation).
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("quotations.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'CONFIRMED'"))
    confirmed_at: Mapped[datetime] = created_at_column()
    cancelled_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
