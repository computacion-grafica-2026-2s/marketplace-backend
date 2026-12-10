"""The confirmation preview and the confirmation transaction
(docs/phase2/03-confirmation-and-reservation.md, followed step by step).

``preview`` never writes: it reads with plain SELECTs, takes no lock and never touches the token.

``confirm`` is ONE transaction at READ COMMITTED with explicit row locks in a fixed order::

    1. confirmation_tokens row   FOR UPDATE   (by SHA-256 of the presented token)
    2. quotations row            FOR UPDATE
    3. materials rows            ORDER BY id FOR UPDATE   (only after every other check passed)

The order never changes. The email worker and the expiry job lock the quotation and then the token, which is
the reverse; the expiry job avoids waiting with ``SKIP LOCKED`` (see ``tokens.revoke_tokens_of_expired``) and
``confirm_with_retry`` repeats a confirmation that PostgreSQL aborted as a deadlock victim.

Rejections write only small status updates (the token outcome, the EXPIRED status) and commit them. The
reservation writes (order row, ``reserved_quantity``, reservation rows, quotation ACCEPTED, job) all sit
on the success path after the stock check, so a rejection can never leave a partial reservation. Any
exception after those writes rolls the whole transaction back.

A token is never logged: nothing in this module passes it to a logger or an exception message.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime

import psycopg.errors
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.policy import SEND_ORDER_CONFIRMATION_EMAIL, WORKER_BACKEND
from app.modules.inventory import service as inventory
from app.modules.orders import repository
from app.modules.orders.errors import (
    ConfirmationNotFoundError,
    InsufficientStockError,
    InvalidStatusError,
    QuotationExpiredError,
    TokenRevokedError,
)
from app.modules.orders.models import ConfirmationToken, Order
from app.modules.orders.schemas import REASON_ALREADY_CONFIRMED, ConfirmationPreview
from app.modules.orders.tokens import hash_token
from app.modules.products import service as products_service
from app.modules.quotations import service as quotations_service
from app.modules.quotations import state_machine as sm
from app.modules.quotations.models import Quotation
from app.modules.quotations.schemas import QuotationResponse

logger = logging.getLogger("app.orders.confirmation")

OUTCOME_CONFIRMED = "CONFIRMED"
OUTCOME_REJECTED_EXPIRED = "REJECTED_EXPIRED"
OUTCOME_REJECTED_STOCK = "REJECTED_STOCK"
OUTCOME_REJECTED_STATUS = "REJECTED_STATUS"

ORDER_CONFIRMED = "CONFIRMED"
MAX_DEADLOCK_ATTEMPTS = 3

# A real token is 43 URL-safe characters. Anything else is answered with the generic 404 without a lookup.
_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
# Statuses in which the expiry rule applies (the others are reported by their own status).
_EXPIRABLE = (sm.SENT, sm.SENDING_EMAIL, sm.EXPIRED)


@dataclass(frozen=True)
class ConfirmationResult:
    order: Order
    quotation: Quotation


def _token_hash(raw_token: str) -> bytes:
    if not _TOKEN_SHAPE.match(raw_token):
        raise ConfirmationNotFoundError()
    return hash_token(raw_token)


def _is_expired(quotation: Quotation, token: ConfirmationToken | None, now: datetime) -> bool:
    """The expiry rule. ``now >= expires_at`` of the quotation or of the token, or status EXPIRED."""
    if quotation.status not in _EXPIRABLE:
        return False
    if quotation.status == sm.EXPIRED or now >= quotation.expires_at:
        return True
    return token is not None and now >= token.expires_at


# --------------------------------------------------------------------------------------- preview


def preview(session: Session, raw_token: str, now: datetime) -> ConfirmationPreview:
    """Read-only. 404 unknown token, 410 revoked or expired, otherwise the quotation with ``can_confirm``."""
    token = repository.find_token(session, _token_hash(raw_token))
    if token is None:
        raise ConfirmationNotFoundError()
    quotation = quotations_service.find_quotation(session, token.quotation_id)
    if quotation is None:
        raise ConfirmationNotFoundError()
    if _is_expired(quotation, token, now):
        raise QuotationExpiredError()
    order = repository.order_for_quotation(session, quotation.id)
    if token.revoked_at is not None and order is None:
        raise TokenRevokedError()  # a token revoked by a web confirmation still shows the order
    if quotation.status == sm.SENT and order is None:
        can_confirm, reason = True, None
    elif quotation.status == sm.ACCEPTED or order is not None:
        can_confirm, reason = False, REASON_ALREADY_CONFIRMED
    else:
        raise ConfirmationNotFoundError()  # any other status is not shown through a token
    product = products_service.get_product_any(session, quotation.product_id)
    return ConfirmationPreview(
        quotation=QuotationResponse.from_model(quotation, product, None if order is None else order.id, now),
        can_confirm=can_confirm,
        reason=reason,
    )


# ---------------------------------------------------------------------------------- confirmation


def confirm_with_retry(
    session: Session, *, user_id: uuid.UUID, raw_token: str, now: datetime
) -> ConfirmationResult:
    """``confirm``, repeated when PostgreSQL aborts it as a deadlock victim (the other side is a job that
    locks quotation before token). Nothing is half done: ``confirm`` rolls back before it raises."""
    attempt = 1
    while True:
        try:
            return confirm(session, user_id=user_id, raw_token=raw_token, now=now)
        except OperationalError as exc:
            deadlock = isinstance(exc.orig, psycopg.errors.DeadlockDetected)
            if not deadlock or attempt >= MAX_DEADLOCK_ATTEMPTS:
                raise
            logger.warning("confirmation deadlock victim, retrying", extra={"attempt": attempt})
            attempt += 1


def confirm(session: Session, *, user_id: uuid.UUID, raw_token: str, now: datetime) -> ConfirmationResult:
    """The transaction of the specification. Returns the (new or existing) order. Commits or rolls back."""
    try:
        return _confirm(session, user_id=user_id, raw_token=raw_token, now=now)
    except BaseException:
        session.rollback()  # no-op after a rejection that already committed its status update
        raise


def _confirm(session: Session, *, user_id: uuid.UUID, raw_token: str, now: datetime) -> ConfirmationResult:
    # 1. token row
    token = repository.lock_token(session, _token_hash(raw_token))
    if token is None:
        raise ConfirmationNotFoundError()

    # 2. quotation row, ownership. A foreign quotation looks exactly like an unknown token.
    quotation = quotations_service.lock_quotation(session, token.quotation_id)
    if quotation is None or quotation.user_id != user_id:
        raise ConfirmationNotFoundError()
    return _decide(session, quotation, token, user_id, now)


def confirm_quotation_with_retry(
    session: Session, *, user_id: uuid.UUID, quotation_id: uuid.UUID, now: datetime
) -> ConfirmationResult:
    """``confirm_quotation``, repeated when PostgreSQL aborts it as a deadlock victim."""
    attempt = 1
    while True:
        try:
            return confirm_quotation(session, user_id=user_id, quotation_id=quotation_id, now=now)
        except OperationalError as exc:
            deadlock = isinstance(exc.orig, psycopg.errors.DeadlockDetected)
            if not deadlock or attempt >= MAX_DEADLOCK_ATTEMPTS:
                raise
            logger.warning("confirmation deadlock victim, retrying", extra={"attempt": attempt})
            attempt += 1


def confirm_quotation(
    session: Session, *, user_id: uuid.UUID, quotation_id: uuid.UUID, now: datetime
) -> ConfirmationResult:
    """The same transaction, started from the owner's session instead of the emailed token. Raises
    ``QuotationNotFoundError`` (404) for an unknown or foreign quotation. Commits or rolls back."""
    try:
        return _confirm_quotation(session, user_id=user_id, quotation_id=quotation_id, now=now)
    except BaseException:
        session.rollback()
        raise


def _confirm_quotation(
    session: Session, *, user_id: uuid.UUID, quotation_id: uuid.UUID, now: datetime
) -> ConfirmationResult:
    # Ownership first, with a plain read: a foreign quotation is a 404 and nothing gets locked.
    found = quotations_service.find_quotation(session, quotation_id)
    if found is None or found.user_id != user_id:
        raise quotations_service.QuotationNotFoundError()
    session.rollback()  # end the read transaction; the locks below start from fresh rows

    # 1. token rows (same order as the token flow: tokens, then quotation, then materials)
    tokens = repository.lock_tokens_of_quotation(session, quotation_id)
    # 2. quotation row
    quotation = quotations_service.lock_quotation(session, quotation_id)
    if quotation is None or quotation.user_id != user_id:
        raise quotations_service.QuotationNotFoundError()
    live = next((row for row in tokens if row.revoked_at is None), None)
    return _decide(session, quotation, live, user_id, now, tokens=tokens)


def _decide(
    session: Session,
    quotation: Quotation,
    token: ConfirmationToken | None,
    user_id: uuid.UUID,
    now: datetime,
    tokens: list[ConfirmationToken] | None = None,
) -> ConfirmationResult:
    """Steps 3 to 10, with the token and the quotation locked. ``tokens`` is given by the web flow, which
    does not depend on the token: a revoked or missing token does not block it, and success revokes all."""
    by_token = tokens is None

    # 3. an order exists already: repeated request, return it (no write at all)
    existing = repository.order_for_quotation(session, quotation.id)
    if existing is not None:
        session.commit()
        return ConfirmationResult(existing, quotation)

    # 4. expired, revoked, invalid status. Expiry first, so a swept quotation (token revoked with it)
    #    reports QUOTATION_EXPIRED and not the less helpful TOKEN_REVOKED.
    if _is_expired(quotation, token, now):
        if quotation.status in (sm.SENT, sm.SENDING_EMAIL):
            sm.transition(quotation, sm.EXPIRED)
            quotation.completed_at = now
        if token is not None:
            token.last_outcome = OUTCOME_REJECTED_EXPIRED
        for row in tokens or ([token] if token is not None else []):
            if row.revoked_at is None:
                row.revoked_at = now
        session.commit()
        raise QuotationExpiredError()
    if by_token and token is not None and token.revoked_at is not None:
        raise TokenRevokedError()
    if quotation.status != sm.SENT:
        if token is not None:
            token.last_outcome = OUTCOME_REJECTED_STATUS
            session.commit()
        raise InvalidStatusError()

    # 5. lock the materials in id order, 6. check the live stock against the snapshot quantities
    requirements = [
        inventory.Requirement(row.material_id, row.required_quantity)
        for row in quotations_service.required_materials(session, quotation.id)
    ]
    stock = inventory.lock_materials(session, [need.material_id for need in requirements])
    shortfalls = inventory.find_shortfalls(stock, requirements)
    if shortfalls:
        if token is not None:
            token.last_outcome = OUTCOME_REJECTED_STOCK  # the only write: no order, no reservation
            session.commit()
        raise InsufficientStockError(shortfalls)

    # 7-10. success path: every reservation write is here and only here
    order = Order(
        quotation_id=quotation.id, user_id=user_id, status=ORDER_CONFIRMED, confirmed_at=now, created_at=now
    )
    session.add(order)
    session.flush()
    inventory.reserve(session, order.id, requirements, now)
    sm.transition(quotation, sm.ACCEPTED)
    quotation.completed_at = now
    if token is not None:
        token.used_at = now
        token.last_outcome = OUTCOME_CONFIRMED
    for row in tokens or []:
        if row.revoked_at is None:
            row.revoked_at = now  # the emailed link now answers "already confirmed" with this order
    job_queue.enqueue(
        session,
        job_type=SEND_ORDER_CONFIRMATION_EMAIL,
        worker_type=WORKER_BACKEND,
        idempotency_key=f"order-email:{order.id}",
        payload={"order_id": str(order.id)},
        quotation_id=quotation.id,
        order_id=order.id,
        now=now,
    )
    session.commit()
    logger.info("order confirmed", extra={"order_id": str(order.id), "quotation_id": str(quotation.id)})
    return ConfirmationResult(order, quotation)
