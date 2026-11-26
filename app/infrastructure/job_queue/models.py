"""Persistence model owned by infrastructure/job_queue: the ``jobs`` table (PostgreSQL queue)."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.persistence.base import (
    TIMESTAMPTZ,
    Base,
    created_at_column,
    updated_at_column,
    uuid_pk,
)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(
            "job_type IN ('CALCULATE_QUOTATION', 'GENERATE_CAD_PDF', 'SEND_QUOTATION_EMAIL', "
            "'CLEANUP_TEMP_PDF', 'EXPIRE_QUOTATIONS', 'SEND_ORDER_CONFIRMATION_EMAIL')",
            name="jobs_job_type_check",
        ),
        CheckConstraint("worker_type IN ('BACKEND', 'CAD')", name="jobs_worker_type_check"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'SUCCEEDED', 'FAILED', 'DEAD')",
            name="jobs_status_check",
        ),
        CheckConstraint("attempts >= 0", name="jobs_attempts_check"),
        CheckConstraint("max_attempts > 0", name="jobs_max_attempts_check"),
        CheckConstraint(
            "status <> 'PROCESSING' OR (locked_at IS NOT NULL AND locked_by IS NOT NULL)",
            name="jobs_check",
        ),
        Index("ix_jobs_claim", "worker_type", "available_at", postgresql_where=text("status = 'PENDING'")),
        Index("ix_jobs_stuck", "locked_at", postgresql_where=text("status = 'PROCESSING'")),
        Index("ix_jobs_quotation", "quotation_id"),
        Index("ix_jobs_order", "order_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    job_type: Mapped[str] = mapped_column(Text, nullable=False)
    worker_type: Mapped[str] = mapped_column(Text, nullable=False)
    quotation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("quotations.id", ondelete="CASCADE")
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("orders.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'PENDING'"))
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    result: Mapped[Any | None] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("5"))
    available_at: Mapped[datetime] = created_at_column()
    locked_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    locked_by: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
