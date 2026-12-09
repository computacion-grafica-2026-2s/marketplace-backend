"""Response models of the admin quotation endpoints.

No personal data beyond the customer's email: the destination address, the customer name and the job payloads
are never returned (job payloads can hold the destination and tokens).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field

from app.modules.quotations.schemas import FAILURE_REASON_DESCRIPTION, Money, QuotationStatusValue


class AdminQuotationItem(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    user_email: str | None
    product_id: uuid.UUID
    product_code: str | None
    product_name: str | None
    status: QuotationStatusValue
    estimate_status: str
    total_price: Money | None
    estimated_delivery_date: date | None
    destination_country_code: str
    failure_reason: str | None = Field(default=..., description=FAILURE_REASON_DESCRIPTION)
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


class QuotationJobState(BaseModel):
    id: uuid.UUID
    job_type: str
    worker_type: str
    status: str
    attempts: int
    max_attempts: int
    last_error: str | None
    available_at: datetime
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class ScheduleSummary(BaseModel):
    """A short view of ``production_schedule_snapshot``: the figures, not the whole graph."""

    estimate_status: str | None
    total_days: str | None
    known_lower_bound_days: str | None = Field(
        description="A lower bound of the known durations only, never a delivery time."
    )
    delivery_date: str | None
    unknown_nodes: list[str] = Field(description="Names of the operations whose duration is unknown")
    fallback_nodes: list[str]
    node_count: int
    transport_match: str | None = Field(
        description="REGION, COUNTRY_DEFAULT or NONE (from the assumptions snapshot)"
    )


class AdminQuotationDetail(AdminQuotationItem):
    configuration: dict[str, Any]
    price_breakdown: list[dict[str, str]]
    schedule: ScheduleSummary | None
    jobs: list[QuotationJobState]
    order_id: uuid.UUID | None
    sent_at: datetime | None
    completed_at: datetime | None
