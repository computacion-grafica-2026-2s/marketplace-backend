"""Admin product and parameter use cases (orchestration across several modules).

This package sits above every feature module in the layering contract, so it may combine them: the product
rows are written through ``products.admin_service``, the parameter rules come from
``configuration.admin_validation``, a parameter that a formula reads is found by
``production.structure_check`` and a parameter that existing quotations carry through ``quotations.service``.

Each function is ONE transaction: change, validation, audit row, commit (any error rolls everything back).

Documented risks:
* Changing the ``data_type`` of a parameter is refused when an existing quotation stores a value for it
  (``PARAMETER_IN_USE``, one indexed ``LIMIT 1`` query). Other edits (limits, options, defaults) do not touch
  stored quotations, because quotations keep their own snapshot of the configuration.
* Changing the template id or version of a product affects quotations calculated AFTER the change only; a CAD
  job that was already queued carries the template it was created with.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.decimals import decimal_text
from app.core.exceptions import ConflictError, ErrorDetail, NotFoundError, UnprocessableError
from app.core.pagination import Page
from app.modules.configuration.admin_validation import check_definition, normalized_default
from app.modules.configuration.domain import ParameterDefinition
from app.modules.materials import audit
from app.modules.production import structure_check
from app.modules.production.domain.formula import find_flag_collisions
from app.modules.products import admin_service as data
from app.modules.products import service as products_service
from app.modules.products.admin_schemas import (
    AdminParameterResponse,
    AdminProductDetail,
    AdminProductResponse,
    ParameterCreate,
    ParameterUpdate,
    ProductCreate,
    ProductUpdate,
)
from app.modules.products.models import Product, ProductParameter
from app.modules.quotations import service as quotations_service
from app.modules.users.models import User

ENTITY_PRODUCT = "PRODUCT"
ENTITY_PARAMETER = "PRODUCT_PARAMETER"
SELLABLE = "SELLABLE"


class ParameterInUseError(ConflictError):
    code = "PARAMETER_IN_USE"


def _transaction[T](session: Session, work: Callable[[], T]) -> T:
    try:
        result = work()
        session.commit()
        return result
    except IntegrityError:
        session.rollback()
        raise ConflictError("The change conflicts with existing data.") from None
    except BaseException:
        session.rollback()
        raise


def _invalid(details: list[ErrorDetail]) -> UnprocessableError:
    return UnprocessableError("The request is not valid.", details=details)


def _get_product(session: Session, product_id: uuid.UUID) -> Product:
    row = products_service.get_product_any(session, product_id)
    if row is None:
        raise NotFoundError("Product not found.")
    return row


# ------------------------------------------------------------------------------ products
def _product_state(row: Product) -> dict[str, Any]:
    return {
        "code": row.code,
        "name": row.name,
        "description": row.description,
        "category": row.category,
        "product_type": row.product_type,
        "image_reference": row.image_reference,
        "inventor_template_id": row.inventor_template_id,
        "inventor_template_version": row.inventor_template_version,
        "is_active": row.is_active,
    }


def _check_template(product_type: str, template_id: str | None, version: str | None) -> None:
    if product_type != SELLABLE:
        return
    details = []
    if not template_id:
        details.append(ErrorDetail("inventor_template_id", "required for a SELLABLE product"))
    if not version:
        details.append(ErrorDetail("inventor_template_version", "required for a SELLABLE product"))
    if details:
        raise _invalid(details)


def _detail(session: Session, row: Product) -> AdminProductDetail:
    parameters = products_service.list_parameter_rows(session, row.id)
    return AdminProductDetail(
        **AdminProductResponse.from_model(row).model_dump(),
        parameters=[AdminParameterResponse.from_model(p) for p in parameters],
    )


def list_products(
    session: Session, product_type: str | None, is_active: bool | None, page: int, page_size: int
) -> Page[AdminProductResponse]:
    rows, total = data.list_products(session, product_type, is_active, page, page_size)
    return Page[AdminProductResponse](
        items=[AdminProductResponse.from_model(row) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
    )


def get_product(session: Session, product_id: uuid.UUID) -> AdminProductDetail:
    return _detail(session, _get_product(session, product_id))


def create_product(session: Session, actor: User, body: ProductCreate, now: datetime) -> AdminProductDetail:
    _check_template(body.product_type, body.inventor_template_id, body.inventor_template_version)

    def work() -> AdminProductDetail:
        if data.find_by_code(session, body.code) is not None:
            raise ConflictError("A product with this code already exists.", code="ALREADY_EXISTS")
        row = data.add_product(
            session,
            Product(
                code=body.code,
                name=body.name,
                description=body.description,
                category=body.category,
                product_type=body.product_type,
                image_reference=body.image_reference,
                inventor_template_id=body.inventor_template_id,
                inventor_template_version=body.inventor_template_version,
                is_active=body.is_active,
            ),
        )
        if row.product_type == SELLABLE and row.is_active:
            structure_check.validate_products(session, [row.id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="PRODUCT_CREATED",
            entity_type=ENTITY_PRODUCT,
            entity_id=row.id,
            before=None,
            after=_product_state(row),
            now=now,
        )
        session.refresh(row)
        return _detail(session, row)

    return _transaction(session, work)


def update_product(
    session: Session, actor: User, product_id: uuid.UUID, body: ProductUpdate, now: datetime
) -> AdminProductDetail:
    def work() -> AdminProductDetail:
        row = data.lock_product(session, product_id)
        if row is None:
            raise NotFoundError("Product not found.")
        before = _product_state(row)
        sent = body.model_fields_set
        for field in ("name", "is_active"):
            if field in sent:
                if getattr(body, field) is None:
                    raise _invalid([ErrorDetail(field, "must not be null")])
                setattr(row, field, getattr(body, field))
        for field in (
            "description",
            "category",
            "image_reference",
            "inventor_template_id",
            "inventor_template_version",
        ):
            if field in sent:
                setattr(row, field, getattr(body, field))
        _check_template(row.product_type, row.inventor_template_id, row.inventor_template_version)
        session.flush()
        if row.product_type == SELLABLE and row.is_active:
            structure_check.validate_products(session, [row.id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="PRODUCT_UPDATED",
            entity_type=ENTITY_PRODUCT,
            entity_id=row.id,
            before=before,
            after=_product_state(row),
            now=now,
        )
        session.refresh(row)
        return _detail(session, row)

    return _transaction(session, work)


# ---------------------------------------------------------------------------- parameters
def _parameter_state(row: ProductParameter) -> dict[str, Any]:
    return {
        "name": row.name,
        "display_name": row.display_name,
        "inventor_parameter_name": row.inventor_parameter_name,
        "data_type": row.data_type,
        "default_value": row.default_value,
        "min_value": decimal_text(row.min_value),
        "max_value": decimal_text(row.max_value),
        "step_value": decimal_text(row.step_value),
        "unit": row.unit,
        "options": row.options,
        "is_required": row.is_required,
        "display_order": row.display_order,
    }


def _definition(
    name: str,
    *,
    data_type: str,
    default_value: Any,
    min_value: Decimal | None,
    max_value: Decimal | None,
    step_value: Decimal | None,
    options: list[dict[str, str]] | None,
    is_required: bool,
    unit: str | None = None,
    display_order: int = 0,
    inventor_parameter_name: str | None = None,
) -> ParameterDefinition:
    return ParameterDefinition(
        name=name,
        data_type=data_type,
        display_order=display_order,
        is_required=is_required,
        default_value=default_value,
        min_value=min_value,
        max_value=max_value,
        step_value=step_value,
        unit=unit,
        options=None if options is None else tuple(o["value"] for o in options),
        inventor_parameter_name=inventor_parameter_name,
    )


def _check_spec(definition: ParameterDefinition) -> None:
    issues = check_definition(definition)
    if issues:
        raise _invalid([ErrorDetail(f"body.{i.field}", i.message) for i in issues])
    if definition.data_type == "ENUM" and definition.options:
        # Each option is a formula boolean (p.<name>_<option>): options that give the same name are refused.
        collisions = find_flag_collisions({definition.name: definition.options})
        if collisions:
            raise _invalid(
                [
                    ErrorDetail(
                        "body.options",
                        f"formula name 'p.{name}' is defined by {' and '.join(sources)}: option values must "
                        "differ in their letters, digits or '_'",
                    )
                    for name, sources in sorted(collisions.items())
                ]
            )


def _options_json(options: list[Any] | None) -> list[dict[str, str]] | None:
    if options is None:
        return None
    return [{"value": o.value, "label": o.label} for o in options]


def create_parameter(
    session: Session, actor: User, product_id: uuid.UUID, body: ParameterCreate, now: datetime
) -> AdminParameterResponse:
    options = _options_json(body.options)
    definition = _definition(
        body.name,
        data_type=body.data_type,
        default_value=body.default_value,
        min_value=body.min_value,
        max_value=body.max_value,
        step_value=body.step_value,
        options=options,
        is_required=body.is_required,
        unit=body.unit,
        display_order=body.display_order,
        inventor_parameter_name=body.inventor_parameter_name,
    )
    _check_spec(definition)

    def work() -> AdminParameterResponse:
        product = data.lock_product(session, product_id)
        if product is None:
            raise NotFoundError("Product not found.")
        if data.find_parameter_by_name(session, product_id, body.name) is not None:
            raise ConflictError("The product already has a parameter with this name.", code="ALREADY_EXISTS")
        row = data.add_parameter(
            session,
            ProductParameter(
                product_id=product_id,
                name=body.name,
                display_name=body.display_name,
                inventor_parameter_name=body.inventor_parameter_name,
                data_type=body.data_type,
                default_value=normalized_default(definition),
                min_value=body.min_value,
                max_value=body.max_value,
                step_value=body.step_value,
                unit=body.unit,
                options=options,
                is_required=body.is_required,
                display_order=body.display_order,
            ),
        )
        structure_check.validate_parameter_names(session, product)
        audit.record(
            session,
            actor_user_id=actor.id,
            action="PARAMETER_CREATED",
            entity_type=ENTITY_PARAMETER,
            entity_id=row.id,
            before=None,
            after={"product_id": str(product_id), **_parameter_state(row)},
            now=now,
        )
        return AdminParameterResponse.from_model(row)

    return _transaction(session, work)


def update_parameter(
    session: Session,
    actor: User,
    product_id: uuid.UUID,
    parameter_id: uuid.UUID,
    body: ParameterUpdate,
    now: datetime,
) -> AdminParameterResponse:
    def work() -> AdminParameterResponse:
        product = data.lock_product(session, product_id)
        if product is None:
            raise NotFoundError("Product not found.")
        row = data.find_parameter(session, product_id, parameter_id)
        if row is None:
            raise NotFoundError("Parameter not found.")
        before = _parameter_state(row)
        sent = body.model_fields_set
        merged: dict[str, Any] = {
            "display_name": row.display_name,
            "inventor_parameter_name": row.inventor_parameter_name,
            "data_type": row.data_type,
            "default_value": row.default_value,
            "min_value": row.min_value,
            "max_value": row.max_value,
            "step_value": row.step_value,
            "unit": row.unit,
            "options": row.options,
            "is_required": row.is_required,
            "display_order": row.display_order,
        }
        for field in sent:
            value = getattr(body, field)
            if field == "options":
                value = _options_json(value)
            if value is None and field in ("display_name", "data_type", "is_required", "display_order"):
                raise _invalid([ErrorDetail(f"body.{field}", "must not be null")])
            merged[field] = value
        definition = _definition(
            row.name,
            data_type=merged["data_type"],
            default_value=merged["default_value"],
            min_value=merged["min_value"],
            max_value=merged["max_value"],
            step_value=merged["step_value"],
            options=merged["options"],
            is_required=merged["is_required"],
            unit=merged["unit"],
            display_order=merged["display_order"],
            inventor_parameter_name=merged["inventor_parameter_name"],
        )
        _check_spec(definition)
        if merged["data_type"] != row.data_type and quotations_service.parameter_in_use(
            session, product_id, row.name
        ):
            raise ParameterInUseError(
                "Existing quotations store a value for this parameter, so its data type cannot change.",
                details=[ErrorDetail("body.data_type", "referenced by existing quotation configurations")],
            )
        for field, value in merged.items():
            setattr(row, field, value)
        row.default_value = normalized_default(definition)
        session.flush()
        if product.product_type == SELLABLE:
            structure_check.validate_products(session, [product_id])
        audit.record(
            session,
            actor_user_id=actor.id,
            action="PARAMETER_UPDATED",
            entity_type=ENTITY_PARAMETER,
            entity_id=row.id,
            before=before,
            after=_parameter_state(row),
            now=now,
        )
        return AdminParameterResponse.from_model(row)

    return _transaction(session, work)


def delete_parameter(
    session: Session, actor: User, product_id: uuid.UUID, parameter_id: uuid.UUID, now: datetime
) -> None:
    def work() -> None:
        product = data.lock_product(session, product_id)
        if product is None:
            raise NotFoundError("Product not found.")
        row = data.find_parameter(session, product_id, parameter_id)
        if row is None:
            raise NotFoundError("Parameter not found.")
        references = structure_check.parameter_references(session, product_id, row.name)
        if references:
            raise ParameterInUseError(
                "An active operation formula or condition reads this parameter.",
                details=[ErrorDetail("parameter", where) for where in references],
            )
        before = {"product_id": str(product_id), **_parameter_state(row)}
        data.delete_parameter(session, row)
        audit.record(
            session,
            actor_user_id=actor.id,
            action="PARAMETER_DELETED",
            entity_type=ENTITY_PARAMETER,
            entity_id=parameter_id,
            before=before,
            after=None,
            now=now,
        )

    _transaction(session, work)
