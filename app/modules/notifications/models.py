"""Persistence model owned by the notifications module: email_logs (email send audit)."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.persistence.base import TIMESTAMPTZ, Base, created_at_column, uuid_pk


class EmailLog(Base):
    __tablename__ = "email_logs"
    __table_args__ = (
        CheckConstraint(
            "message_type IN ('QUOTATION', 'ORDER_CONFIRMATION')",
            name="email_logs_message_type_check",
        ),
        CheckConstraint(
            "delivery_mode IN ('ATTACHMENT', 'DOWNLOAD_LINK')", name="email_logs_delivery_mode_check"
        ),
        CheckConstraint("status IN ('PENDING', 'ACCEPTED', 'FAILED')", name="email_logs_status_check"),
        CheckConstraint("attempt > 0", name="email_logs_attempt_check"),
        Index("ix_email_logs_quotation", "quotation_id"),
        Index("ix_email_logs_order", "order_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    quotation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("quotations.id", ondelete="SET NULL")
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("orders.id", ondelete="SET NULL"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("jobs.id", ondelete="SET NULL"))
    recipient: Mapped[str] = mapped_column(Text, nullable=False)
    message_type: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_mode: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'ATTACHMENT'"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'PENDING'"))
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    provider_message_id: Mapped[str | None] = mapped_column(Text)
    accepted_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    error_details: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()
