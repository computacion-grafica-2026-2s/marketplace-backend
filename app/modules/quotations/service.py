"""Quotation use cases for customers: create, list, read.

``create_quotation`` inserts the quotation and its ``CALCULATE_QUOTATION`` job in ONE transaction
(outbox). The service owns the transaction: on any error it rolls back, so a quotation never exists
without its job.

Idempotency-Key (decision, no schema change): a table for client keys does not exist and snapshots
are immutable, so the key travels in the payload of the first calculation job
(``client_idempotency_key``). A repeat of the request finds an earlier quotation of the same user,
created within 24 hours, with the same product, configuration and destination, whose first job
carries the same key, and returns it. A concurrent duplicate waits on a per-key advisory lock.
The same key with a different body creates a new quotation.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import AppError, ErrorDetail, NotFoundError
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.policy import CALCULATE_QUOTATION, WORKER_BACKEND
from app.modules.configuration import domain as configuration_domain
from app.modules.configuration import service as configuration_service
from app.modules.products import service as products_service
from app.modules.quotations import repository
from app.modules.quotations.models import Quotation, QuotationMaterial
from app.modules.quotations.schemas import QuotationCreate, QuotationPage, QuotationResponse
from app.modules.users.models import User

IDEMPOTENCY_WINDOW = timedelta(hours=24)
MAX_IDEMPOTENCY_KEY_LENGTH = 200
FIRST_RUN = 1


class QuotationNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Quotation not found.")


class ConfigurationInvalidError(AppError):
    status_code = 422
    code = "VALIDATION_FAILED"

    def __init__(self, details: list[ErrorDetail]) -> None:
        super().__init__("The request is not valid.", details=details)


def validate_idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    key = value.strip()
    if not key or len(key) > MAX_IDEMPOTENCY_KEY_LENGTH or not key.isprintable():
        raise AppError(
            "The Idempotency-Key header is not valid.",
            code="VALIDATION_FAILED",
            status_code=422,
            details=[ErrorDetail("header.Idempotency-Key", "must be 1 to 200 printable characters")],
        )
    return key


def create_quotation(
    session: Session,
    *,
    user: User,
    request: QuotationCreate,
    settings: Settings,
    now: datetime,
    client_key: str | None = None,
) -> Quotation:
    """Create a quotation and its job atomically. Returns the existing one for a repeated client key."""
    try:
        # 404 for an unknown, inactive or non-sellable product. Configuration errors give 422.
        products_service.get_catalog_product(session, request.product_id)
        result = configuration_service.validate_for_product(
            session, request.product_id, request.configuration
        )
        if not result.valid:
            raise ConfigurationInvalidError(
                [
                    ErrorDetail(f"body.configuration.{error.parameter}", f"{error.code}: {error.message}")
                    for error in result.errors
                ]
            )
        configuration = configuration_domain.configuration_to_json(result.normalized)
        destination = request.destination.model_dump(mode="json")

        if client_key is not None:
            repository.lock_idempotency_key(session, user.id, client_key)
            existing = repository.find_by_client_key(
                session,
                user_id=user.id,
                client_key=client_key,
                product_id=request.product_id,
                configuration=configuration,
                destination=destination,
                since=now - IDEMPOTENCY_WINDOW,
            )
            if existing is not None:
                session.rollback()  # nothing to write, release the advisory lock
                return existing

        quotation_id = uuid.uuid4()
        quotation = Quotation(
            id=quotation_id,
            user_id=user.id,
            product_id=request.product_id,
            status="PENDING",
            configuration=configuration,
            destination=destination,
            destination_country_code=destination["country_code"],
            destination_region_code=destination["region_code"],
            estimate_status="PENDING",
            currency=settings.DEFAULT_CURRENCY,
            validity_days=settings.QUOTATION_VALIDITY_DAYS,
            created_at=now,
            expires_at=now + timedelta(days=settings.QUOTATION_VALIDITY_DAYS),
        )
        session.add(quotation)
        session.flush()
        payload: dict[str, Any] = {"quotation_id": str(quotation_id), "run": FIRST_RUN}
        if client_key is not None:
            payload["client_idempotency_key"] = client_key
        job_queue.enqueue(
            session,
            job_type=CALCULATE_QUOTATION,
            worker_type=WORKER_BACKEND,
            idempotency_key=f"calc:{quotation_id}:{FIRST_RUN}",
            payload=payload,
            quotation_id=quotation_id,
            now=now,
        )
        session.commit()
        return quotation
    except BaseException:
        session.rollback()
        raise


def get_owned_quotation(session: Session, user: User, quotation_id: uuid.UUID) -> Quotation:
    quotation = repository.get_owned(session, quotation_id, user.id)
    if quotation is None:
        raise QuotationNotFoundError()
    return quotation


def detail(session: Session, user: User, quotation_id: uuid.UUID, now: datetime) -> QuotationResponse:
    quotation = get_owned_quotation(session, user, quotation_id)
    product = products_service.get_product_any(session, quotation.product_id)
    order_id = repository.order_ids_for(session, [quotation.id]).get(quotation.id)
    return QuotationResponse.from_model(quotation, product, order_id, now)


def list_page(
    session: Session, user: User, status: str | None, page: int, page_size: int, now: datetime
) -> QuotationPage:
    rows, total = repository.list_owned(session, user.id, status, page, page_size)
    products = products_service.get_products_by_ids(session, {row.product_id for row in rows})
    order_ids = repository.order_ids_for(session, [row.id for row in rows])
    return QuotationPage(
        items=[
            QuotationResponse.from_model(row, products.get(row.product_id), order_ids.get(row.id), now)
            for row in rows
        ],
        page=page,
        page_size=page_size,
        total=total,
    )


def parameter_in_use(session: Session, product_id: uuid.UUID, name: str) -> bool:
    """Whether an existing quotation of the product carries a value for the parameter (cheap check)."""
    return repository.any_configuration_has_key(session, product_id, name)


def lock_quotation(session: Session, quotation_id: uuid.UUID) -> Quotation | None:
    """The quotation locked ``FOR UPDATE`` (confirmation transaction; no ownership filter)."""
    return repository.get_for_update(session, quotation_id)


def get_quotations_by_ids(session: Session, quotation_ids: set[uuid.UUID]) -> dict[uuid.UUID, Quotation]:
    """Quotations by id without an ownership filter (callers have already authorized the ids)."""
    return repository.get_many(session, quotation_ids)


def find_quotation(session: Session, quotation_id: uuid.UUID) -> Quotation | None:
    """Plain read without a lock (the read-only confirmation preview)."""
    return repository.get_by_id(session, quotation_id)


def required_materials(session: Session, quotation_id: uuid.UUID) -> list[QuotationMaterial]:
    """Snapshot rows of the materials the quotation needs (``required_quantity > 0``), by material id."""
    return repository.required_materials(session, quotation_id)
