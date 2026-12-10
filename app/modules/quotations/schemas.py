"""Request and response models of the quotation endpoints (docs/phase3/openapi-draft.yaml).

Requests reject unknown fields, so a client cannot send a price, a quantity, a status or a schedule.
Money and durations are decimal strings, never floats.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.modules.products.constants import canonical_decimal
from app.modules.products.models import Product
from app.modules.products.schemas import ProductResponse
from app.modules.quotations import state_machine as sm
from app.modules.quotations.models import Quotation
from app.modules.quotations.pricing import round_money
from app.modules.quotations.snapshots import ESTIMATE_DISCLAIMER

QuotationStatusValue = Literal[
    "PENDING",
    "CALCULATING",
    "GENERATING_CAD",
    "GENERATING_PDF",
    "SENDING_EMAIL",
    "SENT",
    "ACCEPTED",
    "EXPIRED",
    "FAILED",
    "REQUIRES_REVIEW",
]

_Text = StringConstraints(strip_whitespace=True, min_length=1)

PROGRESS_STEP: dict[str, int | None] = {
    sm.PENDING: 1,
    sm.CALCULATING: 2,
    sm.REQUIRES_REVIEW: 2,
    sm.GENERATING_CAD: 3,
    sm.GENERATING_PDF: 4,
    sm.SENDING_EMAIL: 5,
    sm.SENT: 6,
    sm.ACCEPTED: 6,
    sm.EXPIRED: 6,
    sm.FAILED: None,
}


class DestinationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country_code: Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
    region_code: Annotated[str, _Text, Field(max_length=20)] | None = None
    city: Annotated[str, _Text, Field(max_length=120)]
    postal_code: Annotated[str, _Text, Field(max_length=20)]
    address_line: Annotated[str, _Text, Field(max_length=200)]


class QuotationCreate(BaseModel):
    """No price, quantity, status or schedule fields exist on purpose. Extra fields give 422."""

    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    configuration: dict[str, Any]
    destination: DestinationInput


FAILURE_REASON_DESCRIPTION = (
    "Stable code of why the quotation failed (null when it did not). Calculation: MATERIAL_PRICE_MISSING, "
    "INVALID_FORMULA, INVALID_PRODUCT_STRUCTURE, PLANNING_DATA_INVALID, CURRENCY_MISMATCH, DURATION_UNKNOWN, "
    "CAD_MAPPING_INVALID, ESTIMATE_UNAVAILABLE, CALCULATION_FAILED. 3D catalog: MODEL_NOT_FOUND, "
    "CATALOG_NOT_PUBLISHED, CATALOG_ACCESS_DENIED, CATALOG_MISCONFIGURED, CATALOG_MANIFEST_INVALID. "
    "PDF: CAD_GENERATION_FAILED, CAD_PAYLOAD_INVALID, CAD_<category>."
)


class QuotationStatusResponse(BaseModel):
    id: uuid.UUID
    status: QuotationStatusValue
    progress_step: int | None
    failure_reason: str | None = Field(default=..., description=FAILURE_REASON_DESCRIPTION)
    expires_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, row: Quotation) -> QuotationStatusResponse:
        return cls(
            id=row.id,
            status=row.status,
            progress_step=PROGRESS_STEP.get(row.status),
            failure_reason=row.failure_reason,
            expires_at=row.expires_at,
            updated_at=row.updated_at,
        )


class Money(BaseModel):
    amount: str
    currency: str


class StageDurations(BaseModel):
    procurement: str
    fabrication: str
    assembly: str
    packaging: str
    transportation: str
    total: str


class PriceLineResponse(BaseModel):
    label: str
    amount: str


class QuotationResponse(BaseModel):
    id: uuid.UUID
    product: ProductResponse | None
    status: QuotationStatusValue
    configuration: dict[str, Any]
    total_price: Money | None
    price_breakdown: list[PriceLineResponse]
    stage_durations: StageDurations | None
    estimate_status: Literal["PENDING", "AVAILABLE", "UNAVAILABLE"]
    estimated_delivery_date: date | None
    estimate_disclaimer: str
    created_at: datetime
    expires_at: datetime
    order_id: uuid.UUID | None
    can_confirm: bool = Field(
        description="True when the owner can confirm now: status SENT, not expired and no order yet."
    )

    @classmethod
    def from_model(
        cls,
        row: Quotation,
        product: Product | None,
        order_id: uuid.UUID | None,
        now: datetime,
    ) -> QuotationResponse:
        return cls(
            id=row.id,
            product=None if product is None else ProductResponse.model_validate(product),
            status=row.status,
            configuration=dict(row.configuration),
            total_price=_money(row),
            price_breakdown=_breakdown(row),
            stage_durations=_stage_durations(row),
            estimate_status=row.estimate_status,
            estimated_delivery_date=row.estimated_delivery_date,
            estimate_disclaimer=ESTIMATE_DISCLAIMER,
            created_at=row.created_at,
            expires_at=row.expires_at,
            order_id=order_id,
            can_confirm=(row.status == sm.SENT and order_id is None and now < row.expires_at),
        )


class QuotationPage(BaseModel):
    items: list[QuotationResponse]
    page: int
    page_size: int
    total: int


def money_text(value: Decimal) -> str:
    return format(round_money(value), "f")


def _money(row: Quotation) -> Money | None:
    if row.total_price is None:
        return None
    return Money(amount=money_text(row.total_price), currency=row.currency)


def _breakdown(row: Quotation) -> list[PriceLineResponse]:
    """Lines of the pricing snapshot. Amounts are shown rounded to 2 decimals (display only: the
    total is rounded once, from the unrounded lines)."""
    snapshot = row.pricing_snapshot
    if not snapshot:
        return []
    return [
        PriceLineResponse(label=line["label"], amount=money_text(Decimal(line["amount"])))
        for line in snapshot["lines"]
    ]


def _stage_durations(row: Quotation) -> StageDurations | None:
    if row.estimate_status != "AVAILABLE" or row.estimated_total_duration is None:
        return None

    def text(value: Decimal | None) -> str:
        return canonical_decimal(value if value is not None else Decimal(0))

    return StageDurations(
        procurement=text(row.procurement_duration),
        fabrication=text(row.fabrication_duration),
        assembly=text(row.assembly_duration),
        packaging=text(row.packaging_duration),
        transportation=text(row.transportation_duration),
        total=text(row.estimated_total_duration),
    )
