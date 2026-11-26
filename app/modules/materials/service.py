"""Read-only master-data lookups of the materials module, used by the quotation calculation.

Everything is read at a given instant (``at``), so a calculation sees one consistent view and
tests can inject the clock. These functions never write.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from app.modules.materials.models import Material, MaterialPrice, PricingParameter, TransportRate

MATCH_REGION = "REGION"
MATCH_COUNTRY_DEFAULT = "COUNTRY_DEFAULT"
MATCH_NONE = "NONE"


@dataclass(frozen=True)
class MaterialPriceInfo:
    material_id: uuid.UUID
    unit_price: Decimal
    currency: str
    effective_from: datetime


@dataclass(frozen=True)
class MaterialDetails:
    id: uuid.UUID
    code: str
    name: str
    unit: str


@dataclass(frozen=True)
class ParameterInfo:
    key: str
    value: Decimal
    effective_from: datetime


@dataclass(frozen=True)
class TransportInfo:
    """Result of the transport lookup. ``match`` is ``NONE`` when no active row applies."""

    match: str
    country_code: str
    region_code: str | None
    duration_days: Decimal | None
    price: Decimal | None
    currency: str | None


def material_details(session: Session, material_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, MaterialDetails]:
    ids = set(material_ids)
    if not ids:
        return {}
    rows = session.execute(
        select(Material.id, Material.code, Material.name, Material.unit).where(Material.id.in_(ids))
    )
    return {row.id: MaterialDetails(row.id, row.code, row.name, row.unit) for row in rows}


def current_material_prices(
    session: Session, material_ids: Iterable[uuid.UUID], at: datetime
) -> dict[uuid.UUID, MaterialPriceInfo]:
    """The latest price row of each material with ``effective_from <= at`` (absent: no price)."""
    ids = set(material_ids)
    if not ids:
        return {}
    stmt = (
        select(MaterialPrice)
        .where(MaterialPrice.material_id.in_(ids), MaterialPrice.effective_from <= at)
        .ext(distinct_on(MaterialPrice.material_id))
        .order_by(MaterialPrice.material_id, MaterialPrice.effective_from.desc())
    )
    return {
        row.material_id: MaterialPriceInfo(row.material_id, row.unit_price, row.currency, row.effective_from)
        for row in session.scalars(stmt)
    }


def current_pricing_parameters(
    session: Session, keys: Iterable[str], at: datetime
) -> dict[str, ParameterInfo]:
    """The latest value of each key with ``effective_from <= at``."""
    wanted = set(keys)
    if not wanted:
        return {}
    stmt = (
        select(PricingParameter)
        .where(PricingParameter.key.in_(wanted), PricingParameter.effective_from <= at)
        .ext(distinct_on(PricingParameter.key))
        .order_by(PricingParameter.key, PricingParameter.effective_from.desc())
    )
    return {row.key: ParameterInfo(row.key, row.value, row.effective_from) for row in session.scalars(stmt)}


def find_transport(session: Session, country_code: str, region_code: str | None) -> TransportInfo:
    """Active rate for the destination: the exact region row, else the country default row.

    A region row that exists wins even when its duration or price is unknown (NULL): the country
    default is used only when there is no active row for the region.
    """
    if region_code:
        row = session.scalar(
            select(TransportRate).where(
                TransportRate.country_code == country_code,
                TransportRate.region_code == region_code,
                TransportRate.is_active.is_(True),
            )
        )
        if row is not None:
            return _transport(MATCH_REGION, country_code, region_code, row)
    row = session.scalar(
        select(TransportRate).where(
            TransportRate.country_code == country_code,
            TransportRate.region_code.is_(None),
            TransportRate.is_active.is_(True),
        )
    )
    if row is not None:
        return _transport(MATCH_COUNTRY_DEFAULT, country_code, region_code, row)
    return TransportInfo(MATCH_NONE, country_code, region_code, None, None, None)


def _transport(match: str, country_code: str, region_code: str | None, row: TransportRate) -> TransportInfo:
    return TransportInfo(match, country_code, region_code, row.duration_days, row.price, row.currency)
