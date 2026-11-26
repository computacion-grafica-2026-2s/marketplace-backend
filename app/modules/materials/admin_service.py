"""Admin use cases of the materials module: materials, append-only prices, pricing parameters and
transport rates.

Every function owns its transaction: the change and its ``admin_audit_log`` row are committed together
or rolled back together. Prices and pricing parameters are append-only: nothing here updates or deletes a
row of ``material_prices`` or ``pricing_parameters``. Stock (``on_hand_quantity``, ``reserved_quantity``)
is never written here (see ``inventory.admin_api``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.decimals import decimal_text
from app.core.exceptions import ConflictError, ErrorDetail, NotFoundError, UnprocessableError
from app.core.pagination import Page
from app.modules.materials import audit
from app.modules.materials.admin_schemas import (
    CurrentPrice,
    MaterialAdminResponse,
    MaterialCreate,
    MaterialUpdate,
    PriceCreate,
    PriceResponse,
    PricingParameterCreate,
    PricingParameterHistory,
    PricingParameterList,
    PricingParameterResponse,
    TransportRatePut,
    TransportRateResponse,
)
from app.modules.materials.models import Material, MaterialPrice, PricingParameter, TransportRate
from app.modules.users.models import User

ENTITY_MATERIAL = "MATERIAL"
ENTITY_MATERIAL_PRICE = "MATERIAL_PRICE"
ENTITY_PRICING_PARAMETER = "PRICING_PARAMETER"
ENTITY_TRANSPORT_RATE = "TRANSPORT_RATE"

# Keys the pricing and calculation code reads (``quotations.pricing.PRICING_KEYS`` and
# ``quotations.calculation.FALLBACK_KEYS``). Materials sits below quotations in the layering contract,
# so the list is repeated here; a test compares both lists.
PERCENT_KEYS = ("overhead_percent", "margin_percent", "tax_percent")
LABOR_KEYS = (
    "labor_rate_per_day.FABRICATION",
    "labor_rate_per_day.ASSEMBLY",
    "labor_rate_per_day.PACKAGING",
)
FALLBACK_KEYS = ("fallback_duration_days.PROCUREMENT", "fallback_duration_days.TRANSPORTATION")
KNOWN_PRICING_KEYS: tuple[str, ...] = (*LABOR_KEYS, *PERCENT_KEYS, *FALLBACK_KEYS)
MAX_PERCENT = Decimal(1000)


class MaterialNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Material not found.")


def _already_exists(message: str, code: str = "ALREADY_EXISTS") -> ConflictError:
    return ConflictError(message, code=code)


def _transaction[T](session: Session, work: Callable[[], T]) -> T:
    """Run ``work`` and commit; roll back on any error."""
    try:
        result = work()
        session.commit()
        return result
    except IntegrityError:
        # A unique or check constraint that a pre-check could not see (a concurrent writer).
        session.rollback()
        raise ConflictError("The change conflicts with existing data.") from None
    except BaseException:
        session.rollback()
        raise


# ------------------------------------------------------------------------------------ materials
def _material_state(row: Material) -> dict[str, Any]:
    """Audit value of a material. Stock is included for reading only; this module never changes it."""
    return {
        "code": row.code,
        "name": row.name,
        "description": row.description,
        "unit": row.unit,
        "procurement_lead_time_days": decimal_text(row.procurement_lead_time_days),
        "is_active": row.is_active,
    }


def _current_prices(
    session: Session, material_ids: list[uuid.UUID], now: datetime
) -> dict[uuid.UUID, MaterialPrice]:
    if not material_ids:
        return {}
    statement = (
        select(MaterialPrice)
        .where(MaterialPrice.material_id.in_(material_ids), MaterialPrice.effective_from <= now)
        .ext(distinct_on(MaterialPrice.material_id))
        .order_by(MaterialPrice.material_id, MaterialPrice.effective_from.desc())
    )
    return {row.material_id: row for row in session.scalars(statement)}


def material_response(row: Material, price: MaterialPrice | None) -> MaterialAdminResponse:
    return MaterialAdminResponse(
        id=row.id,
        code=row.code,
        name=row.name,
        description=row.description,
        unit=row.unit,
        on_hand_quantity=decimal_text(row.on_hand_quantity) or "0",
        reserved_quantity=decimal_text(row.reserved_quantity) or "0",
        available_quantity=decimal_text(row.on_hand_quantity - row.reserved_quantity) or "0",
        procurement_lead_time_days=decimal_text(row.procurement_lead_time_days),
        is_active=row.is_active,
        current_price=None
        if price is None
        else CurrentPrice(
            unit_price=decimal_text(price.unit_price) or "0",
            currency=price.currency,
            effective_from=price.effective_from,
        ),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def list_materials(
    session: Session, now: datetime, page: int, page_size: int, is_active: bool | None = None
) -> Page[MaterialAdminResponse]:
    conditions = [] if is_active is None else [Material.is_active.is_(is_active)]
    total = session.scalar(select(func.count()).select_from(Material).where(*conditions)) or 0
    rows = list(
        session.scalars(
            select(Material)
            .where(*conditions)
            .order_by(Material.code)
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
    )
    prices = _current_prices(session, [row.id for row in rows], now)
    return Page[MaterialAdminResponse](
        items=[material_response(row, prices.get(row.id)) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
    )


def get_material(session: Session, material_id: uuid.UUID) -> Material:
    row = session.get(Material, material_id)
    if row is None:
        raise MaterialNotFoundError()
    return row


def create_material(
    session: Session, actor: User, body: MaterialCreate, now: datetime
) -> MaterialAdminResponse:
    def work() -> MaterialAdminResponse:
        if session.scalar(select(Material.id).where(Material.code == body.code)) is not None:
            raise _already_exists("A material with this code already exists.")
        row = Material(
            code=body.code,
            name=body.name,
            description=body.description,
            unit=body.unit,
            procurement_lead_time_days=body.procurement_lead_time_days,
            is_active=body.is_active,
            on_hand_quantity=Decimal(0),
            reserved_quantity=Decimal(0),
        )
        session.add(row)
        session.flush()
        audit.record(
            session,
            actor_user_id=actor.id,
            action="MATERIAL_CREATED",
            entity_type=ENTITY_MATERIAL,
            entity_id=row.id,
            before=None,
            after=_material_state(row),
            now=now,
        )
        session.refresh(row)
        return material_response(row, None)

    return _transaction(session, work)


def update_material(
    session: Session, actor: User, material_id: uuid.UUID, body: MaterialUpdate, now: datetime
) -> MaterialAdminResponse:
    def work() -> MaterialAdminResponse:
        row = session.scalar(select(Material).where(Material.id == material_id).with_for_update())
        if row is None:
            raise MaterialNotFoundError()
        before = _material_state(row)
        sent = body.model_fields_set
        for field in ("name", "unit", "is_active"):
            if field in sent:
                if getattr(body, field) is None:
                    raise UnprocessableError(
                        "The request is not valid.",
                        details=[ErrorDetail(f"body.{field}", "must not be null")],
                    )
                setattr(row, field, getattr(body, field))
        if "description" in sent:
            row.description = body.description
        if "procurement_lead_time_days" in sent:
            row.procurement_lead_time_days = body.procurement_lead_time_days
        session.flush()
        audit.record(
            session,
            actor_user_id=actor.id,
            action="MATERIAL_UPDATED",
            entity_type=ENTITY_MATERIAL,
            entity_id=row.id,
            before=before,
            after=_material_state(row),
            now=now,
        )
        session.refresh(row)
        price = _current_prices(session, [row.id], now).get(row.id)
        return material_response(row, price)

    return _transaction(session, work)


# -------------------------------------------------------------------------------------- prices
def _price_response(row: MaterialPrice) -> PriceResponse:
    return PriceResponse(
        id=row.id,
        material_id=row.material_id,
        unit_price=decimal_text(row.unit_price) or "0",
        currency=row.currency,
        effective_from=row.effective_from,
        created_by=row.created_by,
        note=row.note,
        created_at=row.created_at,
    )


def _require_default_currency(currency: str, default_currency: str, field: str) -> None:
    if currency != default_currency:
        raise UnprocessableError(
            f"The currency must be {default_currency}: quotations reject mixed currencies.",
            code="CURRENCY_MISMATCH",
            details=[ErrorDetail(field, f"must be {default_currency}")],
        )


def create_price(
    session: Session, actor: User, body: PriceCreate, now: datetime, default_currency: str
) -> PriceResponse:
    """Append one price row. History is never edited: a repeated (material, effective_from) is 409."""
    _require_default_currency(body.currency, default_currency, "body.currency")
    effective_from = body.effective_from or now

    def work() -> PriceResponse:
        material = session.scalar(select(Material).where(Material.id == body.material_id).with_for_update())
        if material is None:
            raise MaterialNotFoundError()
        duplicate = session.scalar(
            select(MaterialPrice.id).where(
                MaterialPrice.material_id == body.material_id, MaterialPrice.effective_from == effective_from
            )
        )
        if duplicate is not None:
            raise _already_exists(
                "A price with this effective_from already exists for the material.",
                "DUPLICATE_EFFECTIVE_FROM",
            )
        row = MaterialPrice(
            material_id=body.material_id,
            unit_price=body.unit_price,
            currency=body.currency,
            effective_from=effective_from,
            created_by=actor.id,
            note=body.note,
            created_at=now,
        )
        session.add(row)
        session.flush()
        audit.record(
            session,
            actor_user_id=actor.id,
            action="MATERIAL_PRICE_ADDED",
            entity_type=ENTITY_MATERIAL_PRICE,
            entity_id=row.id,
            before=None,
            after={
                "material_id": str(row.material_id),
                "unit_price": decimal_text(row.unit_price),
                "currency": row.currency,
                "effective_from": row.effective_from.isoformat(),
                "note": row.note,
            },
            now=now,
        )
        return _price_response(row)

    return _transaction(session, work)


def list_prices(session: Session, material_id: uuid.UUID, page: int, page_size: int) -> Page[PriceResponse]:
    get_material(session, material_id)
    condition = MaterialPrice.material_id == material_id
    total = session.scalar(select(func.count()).select_from(MaterialPrice).where(condition)) or 0
    rows = session.scalars(
        select(MaterialPrice)
        .where(condition)
        .order_by(MaterialPrice.effective_from.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return Page[PriceResponse](
        items=[_price_response(row) for row in rows], page=page, page_size=page_size, total=total
    )


# ------------------------------------------------------------------- pricing parameters
def _parameter_response(row: PricingParameter) -> PricingParameterResponse:
    return PricingParameterResponse(
        id=row.id,
        key=row.key,
        value=decimal_text(row.value) or "0",
        unit=row.unit,
        description=row.description,
        effective_from=row.effective_from,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _validate_pricing_value(key: str, value: Decimal) -> None:
    if key not in KNOWN_PRICING_KEYS:
        raise UnprocessableError(
            "The pricing parameter key is not known.",
            code="UNKNOWN_PRICING_KEY",
            details=[ErrorDetail("body.key", f"must be one of: {', '.join(KNOWN_PRICING_KEYS)}")],
        )
    if key in PERCENT_KEYS and value > MAX_PERCENT:
        raise UnprocessableError(
            "The value is out of range.",
            code="VALIDATION_FAILED",
            details=[ErrorDetail("body.value", f"a percentage must not be above {MAX_PERCENT}")],
        )


def create_pricing_parameter(
    session: Session, actor: User, body: PricingParameterCreate, now: datetime
) -> PricingParameterResponse:
    _validate_pricing_value(body.key, body.value)
    effective_from = body.effective_from or now

    def work() -> PricingParameterResponse:
        # Serialize writers of one key so the duplicate check and the insert cannot interleave.
        session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"pricing:{body.key}", 0))))
        duplicate = session.scalar(
            select(PricingParameter.id).where(
                PricingParameter.key == body.key, PricingParameter.effective_from == effective_from
            )
        )
        if duplicate is not None:
            raise _already_exists(
                "A value with this effective_from already exists for the key.", "DUPLICATE_EFFECTIVE_FROM"
            )
        row = PricingParameter(
            key=body.key,
            value=body.value,
            unit=body.unit,
            description=body.description,
            effective_from=effective_from,
            created_by=actor.id,
            created_at=now,
        )
        session.add(row)
        session.flush()
        audit.record(
            session,
            actor_user_id=actor.id,
            action="PRICING_PARAMETER_ADDED",
            entity_type=ENTITY_PRICING_PARAMETER,
            entity_id=row.id,
            before=None,
            after={
                "key": row.key,
                "value": decimal_text(row.value),
                "unit": row.unit,
                "effective_from": row.effective_from.isoformat(),
            },
            now=now,
        )
        return _parameter_response(row)

    return _transaction(session, work)


def list_pricing_parameters(session: Session, now: datetime) -> PricingParameterList:
    """Every known key (and any other key found in the table) with its current value and its history."""
    rows = list(
        session.scalars(
            select(PricingParameter).order_by(PricingParameter.key, PricingParameter.effective_from.desc())
        )
    )
    by_key: dict[str, list[PricingParameter]] = {key: [] for key in KNOWN_PRICING_KEYS}
    for row in rows:
        by_key.setdefault(row.key, []).append(row)
    items: list[PricingParameterHistory] = []
    for key in sorted(by_key):
        history = by_key[key]
        current = next((row for row in history if row.effective_from <= now), None)
        items.append(
            PricingParameterHistory(
                key=key,
                current=None if current is None else _parameter_response(current),
                history=[_parameter_response(row) for row in history],
            )
        )
    return PricingParameterList(items=items)


# ------------------------------------------------------------------------- transport rates
def _rate_state(row: TransportRate) -> dict[str, Any]:
    return {
        "country_code": row.country_code,
        "region_code": row.region_code,
        "duration_days": decimal_text(row.duration_days),
        "price": decimal_text(row.price),
        "currency": row.currency,
        "is_active": row.is_active,
    }


def _rate_response(row: TransportRate) -> TransportRateResponse:
    return TransportRateResponse(
        id=row.id,
        country_code=row.country_code,
        region_code=row.region_code,
        duration_days=decimal_text(row.duration_days),
        price=decimal_text(row.price),
        currency=row.currency,
        is_active=row.is_active,
        updated_at=row.updated_at,
    )


def list_transport_rates(session: Session) -> list[TransportRateResponse]:
    rows = session.scalars(
        select(TransportRate).order_by(
            TransportRate.country_code, func.coalesce(TransportRate.region_code, "")
        )
    )
    return [_rate_response(row) for row in rows]


def put_transport_rate(
    session: Session, actor: User, body: TransportRatePut, now: datetime, default_currency: str
) -> TransportRateResponse:
    """Upsert by (country_code, region_code). The currency must be the configured one."""
    _require_default_currency(body.currency, default_currency, "body.currency")

    def work() -> TransportRateResponse:
        session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"transport:{body.country_code}:{body.region_code or ''}", 0)
                )
            )
        )
        row = session.scalar(
            select(TransportRate)
            .where(
                TransportRate.country_code == body.country_code,
                func.coalesce(TransportRate.region_code, "") == (body.region_code or ""),
            )
            .with_for_update()
        )
        before = None if row is None else _rate_state(row)
        if row is None:
            row = TransportRate(country_code=body.country_code, region_code=body.region_code)
            session.add(row)
        row.duration_days = body.duration_days
        row.price = body.price
        row.currency = body.currency
        row.is_active = body.is_active
        row.updated_at = now
        session.flush()
        audit.record(
            session,
            actor_user_id=actor.id,
            action="TRANSPORT_RATE_CREATED" if before is None else "TRANSPORT_RATE_UPDATED",
            entity_type=ENTITY_TRANSPORT_RATE,
            entity_id=row.id,
            before=before,
            after=_rate_state(row),
            now=now,
        )
        return _rate_response(row)

    return _transaction(session, work)
