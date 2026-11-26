"""Admin quotation review: list, detail and recalculation of REQUIRES_REVIEW quotations."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Integer, cast, func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError
from app.core.pagination import Page
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CALCULATE_QUOTATION, WORKER_BACKEND
from app.modules.materials import audit
from app.modules.products import service as products_service
from app.modules.quotations import repository
from app.modules.quotations import state_machine as sm
from app.modules.quotations.admin_schemas import (
    AdminQuotationDetail,
    AdminQuotationItem,
    QuotationJobState,
    ScheduleSummary,
)
from app.modules.quotations.models import Quotation
from app.modules.quotations.schemas import Money, QuotationStatusResponse, money_text
from app.modules.users import service as users_service
from app.modules.users.models import User

ENTITY_QUOTATION = "QUOTATION"
ACTION_RECALCULATION = "QUOTATION_RECALCULATION_REQUESTED"
ACTIVE_JOB_STATUSES = ("PENDING", "PROCESSING")


class InvalidQuotationStatusError(ConflictError):
    code = "INVALID_STATUS"


class RecalculationPendingError(ConflictError):
    code = "RECALCULATION_PENDING"


def _item_fields(session: Session, rows: list[Quotation]) -> dict[uuid.UUID, dict[str, Any]]:
    users = users_service.emails_by_ids(session, {row.user_id for row in rows})
    products = products_service.get_products_by_ids(session, {row.product_id for row in rows})
    result: dict[uuid.UUID, dict[str, Any]] = {}
    for row in rows:
        product = products.get(row.product_id)
        result[row.id] = {
            "id": row.id,
            "user_id": row.user_id,
            "user_email": users.get(row.user_id),
            "product_id": row.product_id,
            "product_code": None if product is None else product.code,
            "product_name": None if product is None else product.name,
            "status": row.status,
            "estimate_status": row.estimate_status,
            "total_price": None
            if row.total_price is None
            else Money(amount=money_text(row.total_price), currency=row.currency),
            "estimated_delivery_date": row.estimated_delivery_date,
            "destination_country_code": row.destination_country_code,
            "failure_reason": row.failure_reason,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "expires_at": row.expires_at,
        }
    return result


def list_page(
    session: Session,
    *,
    status: str | None,
    user_id: uuid.UUID | None,
    product_id: uuid.UUID | None,
    created_from: datetime | None,
    created_to: datetime | None,
    page: int,
    page_size: int,
) -> Page[AdminQuotationItem]:
    conditions = []
    if status is not None:
        conditions.append(Quotation.status == status)
    if user_id is not None:
        conditions.append(Quotation.user_id == user_id)
    if product_id is not None:
        conditions.append(Quotation.product_id == product_id)
    if created_from is not None:
        conditions.append(Quotation.created_at >= created_from)
    if created_to is not None:
        conditions.append(Quotation.created_at < created_to)
    total = session.scalar(select(func.count()).select_from(Quotation).where(*conditions)) or 0
    rows = list(
        session.scalars(
            select(Quotation)
            .where(*conditions)
            .order_by(Quotation.created_at.desc(), Quotation.id.desc())
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
    )
    fields = _item_fields(session, rows)
    return Page[AdminQuotationItem](
        items=[AdminQuotationItem(**fields[row.id]) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
    )


def _schedule_summary(row: Quotation) -> ScheduleSummary | None:
    snapshot = row.production_schedule_snapshot
    if not snapshot:
        return None
    nodes = snapshot.get("nodes", [])
    by_key = {node["key"]: node["name"] for node in nodes}
    assumptions = row.assumptions_snapshot or {}
    return ScheduleSummary(
        estimate_status=snapshot.get("estimate_status"),
        total_days=snapshot.get("total_days"),
        known_lower_bound_days=snapshot.get("known_lower_bound_days"),
        delivery_date=snapshot.get("delivery_date"),
        unknown_nodes=[by_key.get(key, key) for key in snapshot.get("unknown_node_keys", [])],
        fallback_nodes=[by_key.get(key, key) for key in snapshot.get("fallback_node_keys", [])],
        node_count=len(nodes),
        transport_match=(assumptions.get("transport") or {}).get("match"),
    )


def detail(session: Session, quotation_id: uuid.UUID) -> AdminQuotationDetail:
    row = repository.get_by_id(session, quotation_id)
    if row is None:
        raise NotFoundError("Quotation not found.")
    fields = _item_fields(session, [row])[row.id]
    jobs = session.scalars(select(Job).where(Job.quotation_id == row.id).order_by(Job.created_at, Job.id))
    snapshot = row.pricing_snapshot or {}
    return AdminQuotationDetail(
        **fields,
        configuration=dict(row.configuration),
        price_breakdown=[
            {"label": line["label"], "amount": money_text(Decimal(str(line["amount"])))}
            for line in snapshot.get("lines", [])
        ],
        schedule=_schedule_summary(row),
        jobs=[
            QuotationJobState(
                id=job.id,
                job_type=job.job_type,
                worker_type=job.worker_type,
                status=job.status,
                attempts=job.attempts,
                max_attempts=job.max_attempts,
                last_error=job.last_error,
                available_at=job.available_at,
                created_at=job.created_at,
                updated_at=job.updated_at,
                completed_at=job.completed_at,
            )
            for job in jobs
        ],
        order_id=repository.order_ids_for(session, [row.id]).get(row.id),
        sent_at=row.sent_at,
        completed_at=row.completed_at,
    )


def recalculate(
    session: Session, actor: User, quotation_id: uuid.UUID, now: datetime
) -> QuotationStatusResponse:
    """Queue a new ``CALCULATE_QUOTATION`` job (run = highest earlier run + 1) for a REQUIRES_REVIEW one.

    The quotation row is locked first, so two requests cannot both pass the checks. The status stays
    ``REQUIRES_REVIEW`` until the worker starts the job (the calculation handler restarts from that status).
    While an earlier calculation job is still ``PENDING`` or ``PROCESSING`` the request is refused (409).
    """
    try:
        row = repository.get_for_update(session, quotation_id)
        if row is None:
            raise NotFoundError("Quotation not found.")
        if row.status != sm.REQUIRES_REVIEW:
            raise InvalidQuotationStatusError(
                f"A quotation in status {row.status} cannot be recalculated; only REQUIRES_REVIEW can."
            )
        active = session.scalar(
            select(Job.id).where(
                Job.quotation_id == quotation_id,
                Job.job_type == CALCULATE_QUOTATION,
                Job.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
        if active is not None:
            raise RecalculationPendingError("A calculation of this quotation is already queued or running.")
        last_run = session.scalar(
            select(func.max(cast(Job.payload["run"].astext, Integer))).where(
                Job.quotation_id == quotation_id, Job.job_type == CALCULATE_QUOTATION
            )
        )
        run = (last_run or 0) + 1
        job_queue.enqueue(
            session,
            job_type=CALCULATE_QUOTATION,
            worker_type=WORKER_BACKEND,
            idempotency_key=f"calc:{quotation_id}:{run}",
            payload={"quotation_id": str(quotation_id), "run": run},
            quotation_id=quotation_id,
            now=now,
        )
        audit.record(
            session,
            actor_user_id=actor.id,
            action=ACTION_RECALCULATION,
            entity_type=ENTITY_QUOTATION,
            entity_id=quotation_id,
            before={"status": row.status, "run": last_run},
            after={"status": row.status, "run": run},
            now=now,
        )
        session.commit()
        return QuotationStatusResponse.from_model(row)
    except BaseException:
        session.rollback()
        raise
