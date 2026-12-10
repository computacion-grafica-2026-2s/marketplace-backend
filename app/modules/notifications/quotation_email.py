"""Handler of the ``SEND_QUOTATION_EMAIL`` job (docs/phase3/03-cad-and-email-contracts.md, section 4).

The handler is idempotent and follows these steps. Every database step is a short transaction of its own; the
SMTP call happens with no transaction open.

1. Load the quotation and its snapshot. ``SENT``, ``ACCEPTED``, ``EXPIRED`` and ``FAILED`` mean the work is
   done (or no longer wanted): succeed and send nothing. Any status other than ``SENDING_EMAIL`` is a
   non-retryable error.
2. Expiry: when ``expires_at`` has passed, the quotation becomes ``EXPIRED`` (state machine), its
live token is
   revoked, the PDF is deleted, nothing is sent and the job succeeds.
3. An ``ACCEPTED`` ``email_logs`` row of this quotation means an earlier attempt reached the provider and then
   crashed before recording ``SENT``: skip the send and finish (step 8).
4. Read the PDF through the temporary-storage port. The reference is validated first
(``^[a-f0-9]{32}\\.pdf$``);
   a missing, unreadable or altered file (SHA-256 mismatch) fails the quotation with ``EMAIL_PDF_MISSING``.
5. One transaction (the quotation row is locked): revoke the live confirmation token and insert a new one.
   Each attempt issues its own token, so a retry revokes the token of the attempt before and exactly one token
   is live at any time. The raw token lives in memory only.
6. Render from the snapshot, then pick the delivery mode: ``ATTACHMENT`` when the PDF is not larger than
   ``Settings.email_attachment_limit_bytes`` (``EMAIL_MAX_ATTACHMENT_BYTES``, capped for Brevo), else
   ``DOWNLOAD_LINK`` with a signed link valid for ``DOWNLOAD_LINK_TTL_MINUTES``.
7. Insert ``email_logs`` ``PENDING`` (``attempt`` = the job attempt), send, then record ``ACCEPTED`` or
   ``FAILED`` in a new transaction.
8. On acceptance, one transaction sets the quotation ``SENT`` (``sent_at``) and enqueues ``CLEANUP_TEMP_PDF``
   (key ``cleanup:{quotation_id}:{run}``). In download mode the cleanup is scheduled for when the
   link expires,
   so the link keeps working for its whole lifetime. The cleanup job tolerates a missing file.
9. A retryable failure raises ``EmailRetryableError`` (job back to ``PENDING`` with backoff, PDF
kept). When the
   queue declares the job ``DEAD`` or a permanent failure ends it, ``fail_quotation_hook`` sets the quotation
   ``FAILED`` with ``EMAIL_DELIVERY_FAILED`` (the PDF stays for the retention sweep).

Delivery guarantee: at least once. If the process dies after the provider accepted the message but before
``ACCEPTED`` is recorded, the retry sends again (with a new token; the earlier token is revoked, so only the
newest email's link works).

Only status, sent_at, failure_reason and completed_at of the quotation are written (the database forbids
changing snapshot columns). Logs carry job and quotation ids only: never the token, links, recipient or body.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.signed_links import sign_pdf_download
from app.infrastructure.email.base import Attachment, EmailMessage, SendResult, failed_result
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.policy import CLEANUP_TEMP_PDF, WORKER_BACKEND
from app.infrastructure.job_queue.queue import ClaimedJob, FinalHook, NonRetryableJobError
from app.infrastructure.pdf_store.errors import PdfStoreError
from app.modules.notifications import rendering, repository
from app.modules.notifications.errors import EmailRetryableError
from app.modules.notifications.ports import EmailDependencies
from app.modules.products import service as products_service
from app.modules.quotations import state_machine as sm
from app.modules.quotations.models import Quotation
from app.modules.users.models import User

logger = logging.getLogger("app.notifications.quotation_email")

REASON_PDF_MISSING = "EMAIL_PDF_MISSING"
REASON_DELIVERY_FAILED = "EMAIL_DELIVERY_FAILED"
API_PREFIX = "/api/v1"
DONE_STATUSES = (sm.SENT, sm.ACCEPTED, sm.EXPIRED, sm.FAILED)

OUTCOME_SENT = "SENT"
OUTCOME_ALREADY_DONE = "ALREADY_DONE"
OUTCOME_EXPIRED = "EXPIRED"
OUTCOME_RECOVERED = "SENT_AFTER_EARLIER_ACCEPTANCE"


@dataclass(frozen=True)
class _Loaded:
    quotation_id: uuid.UUID
    status: str
    expires_at: datetime
    recipient: str
    email_input: rendering.QuotationEmailInput  # confirm/download fields are filled in later


# ------------------------------------------------------------------------------------------ helpers


def run_number(idempotency_key: str) -> int:
    """``run`` of a key like ``email:{quotation_id}:{run}`` (1 when the key has another shape)."""
    last = idempotency_key.rpartition(":")[2]
    return int(last) if last.isdigit() else 1


def _lock_quotation(session: Session, quotation_id: uuid.UUID) -> Quotation | None:
    return session.execute(
        select(Quotation).where(Quotation.id == quotation_id).with_for_update()
    ).scalar_one_or_none()


def confirm_link(app_base_url: str, raw_token: str) -> str:
    return f"{app_base_url.rstrip('/')}/confirm/{raw_token}"


def _definitions(session: Session, product_id: uuid.UUID) -> list[rendering.ParameterDefinition]:
    result: list[rendering.ParameterDefinition] = []
    for row in products_service.list_parameter_rows(session, product_id):
        options: list[tuple[str, str]] = []
        if row.data_type == "ENUM" and isinstance(row.options, list):
            options = [
                (str(option["value"]), str(option.get("label", option["value"])))
                for option in row.options
                if isinstance(option, dict) and "value" in option
            ]
        result.append(
            rendering.ParameterDefinition(row.name, row.display_name, row.data_type, row.unit, tuple(options))
        )
    return result


def _load(deps: EmailDependencies, quotation_id: uuid.UUID) -> _Loaded | None:
    with deps.factory() as session:
        quotation = session.get(Quotation, quotation_id)
        if quotation is None:
            return None
        user = session.get(User, quotation.user_id)
        product = products_service.get_product_any(session, quotation.product_id)
        if user is None or product is None:
            return None
        pricing: dict[str, Any] = dict(quotation.pricing_snapshot or {})
        assumptions: dict[str, Any] = dict(quotation.assumptions_snapshot or {})
        durations: dict[str, Decimal | None] = {
            key: getattr(quotation, key) for key, _label in rendering.STAGE_LABELS
        }
        email_input = rendering.QuotationEmailInput(
            quotation_id=str(quotation.id),
            product_name=product.name,
            configuration=dict(quotation.configuration or {}),
            destination=dict(quotation.destination or {}),
            definitions=_definitions(session, quotation.product_id),
            pricing_snapshot=pricing,
            currency=quotation.currency,
            total_price=quotation.total_price,
            stage_durations=durations,
            estimate_status=quotation.estimate_status,
            estimated_delivery_date=quotation.estimated_delivery_date,
            expires_at=quotation.expires_at,
            confirm_url="",
            delivery_mode=rendering.ATTACHMENT,
            disclaimer=str(assumptions.get("estimate_disclaimer") or rendering.DISCLAIMER),
            customer_name=user.name,
        )
        return _Loaded(quotation.id, quotation.status, quotation.expires_at, user.email, email_input)


def _fail_quotation(deps: EmailDependencies, quotation_id: uuid.UUID, reason: str) -> None:
    """``SENDING_EMAIL`` to ``FAILED`` with a stable code (nothing else changes)."""
    with deps.factory() as session, session.begin():
        quotation = _lock_quotation(session, quotation_id)
        if quotation is not None and quotation.status == sm.SENDING_EMAIL:
            sm.transition(quotation, sm.FAILED)
            quotation.failure_reason = reason
            quotation.completed_at = deps.clock()


def fail_quotation_hook(deps: EmailDependencies) -> FinalHook:
    """Queue hook: the email job is final (DEAD, or a permanent failure), so the quotation fails too.

    Runs in the transaction that makes the job final. It does nothing when the handler already moved the
    quotation (for example to ``FAILED`` with ``EMAIL_PDF_MISSING``).
    """

    def hook(session: Session, job: ClaimedJob) -> None:
        if job.quotation_id is None:
            return
        quotation = _lock_quotation(session, job.quotation_id)
        if quotation is not None and quotation.status == sm.SENDING_EMAIL:
            sm.transition(quotation, sm.FAILED)
            quotation.failure_reason = REASON_DELIVERY_FAILED
            quotation.completed_at = deps.clock()

    return hook


# ------------------------------------------------------------------------------------------ steps


def _delete_pdf_quietly(deps: EmailDependencies, ref: object) -> None:
    if isinstance(ref, str) and deps.pdfs.is_valid_ref(ref):
        try:
            deps.pdfs.delete(ref)
        except (OSError, PdfStoreError):
            logger.warning("temporary pdf could not be deleted")


def _expire(deps: EmailDependencies, quotation_id: uuid.UUID, ref: object) -> dict[str, Any]:
    now = deps.clock()
    with deps.factory() as session, session.begin():
        quotation = _lock_quotation(session, quotation_id)
        if quotation is not None and quotation.status == sm.SENDING_EMAIL:
            sm.transition(quotation, sm.EXPIRED)
            quotation.completed_at = now
            deps.revoke_tokens(session, quotation_id, now)
    _delete_pdf_quietly(deps, ref)
    return {"outcome": OUTCOME_EXPIRED}


def _finish_sent(
    deps: EmailDependencies,
    job: ClaimedJob,
    quotation_id: uuid.UUID,
    ref: str,
    *,
    delivery_mode: str,
    accepted_at: datetime,
) -> None:
    """One transaction: quotation ``SENT`` and the cleanup job queued."""
    now = deps.clock()
    cleanup_at = now
    if delivery_mode == rendering.DOWNLOAD_LINK:
        ttl = timedelta(minutes=deps.settings.DOWNLOAD_LINK_TTL_MINUTES)
        cleanup_at = max(now, accepted_at + ttl)
    with deps.factory() as session, session.begin():
        quotation = _lock_quotation(session, quotation_id)
        if quotation is not None and quotation.status == sm.SENDING_EMAIL:
            sm.transition(quotation, sm.SENT)
            quotation.sent_at = now
        job_queue.enqueue(
            session,
            job_type=CLEANUP_TEMP_PDF,
            worker_type=WORKER_BACKEND,
            idempotency_key=f"cleanup:{quotation_id}:{run_number(job.idempotency_key)}",
            payload={"temp_pdf_ref": ref},
            quotation_id=quotation_id,
            available_at=cleanup_at,
            now=now,
        )


def _download_url(deps: EmailDependencies, quotation_id: uuid.UUID, expires_at: datetime) -> str:
    settings = deps.settings
    expires, signature = sign_pdf_download(
        settings.APP_SECRET_KEY.get_secret_value(), quotation_id, expires_at
    )
    base = str(settings.API_PUBLIC_URL or settings.APP_BASE_URL).rstrip("/")
    return (
        f"{base}{API_PREFIX}/downloads/quotations/{quotation_id}/pdf?expires={expires}&signature={signature}"
    )


# ------------------------------------------------------------------------------------------ handler


def send_quotation_email(deps: EmailDependencies, job: ClaimedJob) -> dict[str, Any]:
    quotation_id = job.quotation_id
    if quotation_id is None:
        raise NonRetryableJobError("the job has no quotation")
    ref = job.payload.get("temp_pdf_ref")
    expected_sha = job.payload.get("pdf_sha256")
    extra = {"job_id": str(job.id), "quotation_id": str(quotation_id)}

    # 1. state
    loaded = _load(deps, quotation_id)
    if loaded is None:
        raise NonRetryableJobError("quotation, user or product not found")
    if loaded.status in DONE_STATUSES:
        if loaded.status == sm.EXPIRED:
            _delete_pdf_quietly(deps, ref)
        logger.info("quotation email skipped, already done", extra=extra)
        return {"outcome": OUTCOME_ALREADY_DONE, "status": loaded.status}
    if loaded.status != sm.SENDING_EMAIL:
        raise NonRetryableJobError("quotation is not waiting for its email")

    # 2. expiry
    now = deps.clock()
    if loaded.expires_at <= now:
        logger.info("quotation expired before sending", extra=extra)
        return _expire(deps, quotation_id, ref)

    # 3. an earlier attempt may already have reached the provider
    with deps.factory() as session:
        earlier = repository.find_accepted(
            session, message_type=repository.MESSAGE_QUOTATION, quotation_id=quotation_id
        )
        earlier_mode = None if earlier is None else earlier.delivery_mode
        earlier_at = None if earlier is None else (earlier.accepted_at or earlier.created_at)
    if earlier_mode is not None and earlier_at is not None:
        if not isinstance(ref, str) or not deps.pdfs.is_valid_ref(ref):
            raise NonRetryableJobError("invalid temp_pdf_ref")
        _finish_sent(deps, job, quotation_id, ref, delivery_mode=earlier_mode, accepted_at=earlier_at)
        logger.info("quotation email already accepted earlier, marked sent", extra=extra)
        return {"outcome": OUTCOME_RECOVERED}

    # 4. the PDF
    if not isinstance(ref, str) or not deps.pdfs.is_valid_ref(ref):
        _fail_quotation(deps, quotation_id, REASON_PDF_MISSING)
        raise NonRetryableJobError("invalid temp_pdf_ref")
    try:
        pdf = deps.pdfs.read(ref)
    except PdfStoreError as exc:
        # The store itself failed (an S3 outage or a refused key): not the same as "the PDF is gone".
        if exc.retryable:
            raise EmailRetryableError(exc.code) from None
        _fail_quotation(deps, quotation_id, REASON_PDF_MISSING)
        raise NonRetryableJobError(exc.code) from None
    if pdf is None:
        _fail_quotation(deps, quotation_id, REASON_PDF_MISSING)
        raise NonRetryableJobError("the temporary PDF is missing")
    if isinstance(expected_sha, str) and hashlib.sha256(pdf).hexdigest() != expected_sha:
        _fail_quotation(deps, quotation_id, REASON_PDF_MISSING)
        raise NonRetryableJobError("the temporary PDF does not match its checksum")

    # 5. a fresh confirmation token (the previous attempt's token is revoked)
    with deps.factory() as session, session.begin():
        locked = _lock_quotation(session, quotation_id)
        if locked is None or locked.status != sm.SENDING_EMAIL:
            raise NonRetryableJobError("quotation is not waiting for its email")
        raw_token = deps.issue_token(session, quotation_id, locked.expires_at, now)

    # 6. content and delivery mode
    settings = deps.settings
    if len(pdf) <= settings.email_attachment_limit_bytes:
        mode = rendering.ATTACHMENT
        download_url = None
        download_expires = None
    else:
        mode = rendering.DOWNLOAD_LINK
        download_expires = now + timedelta(minutes=settings.DOWNLOAD_LINK_TTL_MINUTES)
        download_url = _download_url(deps, quotation_id, download_expires)
    data = replace(
        loaded.email_input,
        confirm_url=confirm_link(str(settings.APP_BASE_URL), raw_token),
        viewer_url=f"{str(settings.APP_BASE_URL).rstrip('/')}/quotations/{quotation_id}",
        logo_url=rendering.logo_link(str(settings.APP_BASE_URL)),
        delivery_mode=mode,
        download_url=download_url,
        download_expires_at=download_expires,
    )
    rendered = rendering.render_quotation_email(data)
    message = EmailMessage(
        to=loaded.recipient,
        subject=rendered.subject,
        text_body=rendered.text_body,
        html_body=rendered.html_body,
        attachments=(
            (Attachment(f"quotation-{rendering.short_id(str(quotation_id))}.pdf", pdf, "application/pdf"),)
            if mode == rendering.ATTACHMENT
            else ()
        ),
    )

    # 7. log, send (no transaction open), record
    with deps.factory() as session, session.begin():
        log_id = repository.insert_pending(
            session,
            quotation_id=quotation_id,
            order_id=None,
            job_id=job.id,
            recipient=loaded.recipient,
            message_type=repository.MESSAGE_QUOTATION,
            delivery_mode=mode,
            attempt=job.attempts,
            now=now,
        )
    result = send_safely(deps, message)
    with deps.factory() as session, session.begin():
        if result.accepted:
            repository.mark_accepted(session, log_id, result.provider_message_id, deps.clock())
        else:
            repository.mark_failed(session, log_id, result.error)

    # 8. accepted
    if result.accepted:
        _finish_sent(deps, job, quotation_id, ref, delivery_mode=mode, accepted_at=deps.clock())
        logger.info("quotation email accepted", extra=extra)
        return {"outcome": OUTCOME_SENT, "delivery_mode": mode}

    # 9. failed
    logger.warning(f"quotation email send failed, retryable={result.retryable}", extra=extra)
    if result.retryable:
        raise EmailRetryableError(result.error or "send failed")
    _fail_quotation(deps, quotation_id, REASON_DELIVERY_FAILED)
    raise NonRetryableJobError(f"permanent send failure: {result.error or 'send failed'}")


def send_safely(deps: EmailDependencies, message: EmailMessage) -> SendResult:
    try:
        return deps.sender.send(message)
    except Exception as exc:  # a sender should not raise, but a bug must not lose the job
        return failed_result(f"sender error {type(exc).__name__}", retryable=True)
