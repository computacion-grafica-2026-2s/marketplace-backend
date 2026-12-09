"""Catalog path of ``GENERATE_CAD_PDF``: the PDF comes from the model catalog instead of the CAD worker.

Where it hooks in (decision): the calculation decides the path when it would enqueue ``GENERATE_CAD_PDF``
(``app/modules/quotations/calculation.py``). With ``CATALOG_ENABLED=true`` and models of the product's
template in the manifest:

* the combination is not there: the quotation fails with ``MODEL_NOT_FOUND`` (calculation rolls back, no job);
* it is there: the same job type and idempotency key (``cad:<quotation>:<run>``) is queued for the
  ``BACKEND`` worker with ``source = "catalog"`` and the PDF reference of the manifest (version, path, size,
  SHA-256). Versions are immutable, so a retry reads the same bytes. No row is ever queued for the CAD worker.

This module is the handler of that job, run by the quotation worker. The bucket is never read inside a
database transaction:

1. check the declared size against the same limit as the worker upload (``CAD_MAX_PDF_BYTES``);
2. put a copy in the temporary store (``TEMP_PDF_STORE``) under a random ``temp_pdf_ref``, as for a worker
   PDF. With ``directory`` the bytes are read from the bucket and verified (size, SHA-256, ``%PDF-``) and
   written to ``CAD_TEMP_DIRECTORY``. With ``s3`` the copy is made inside the provider (``CopyObject``) and
   then read back and verified the same way, so a bad copy never gets a reference;
3. one transaction: quotation ``GENERATING_CAD`` to ``GENERATING_PDF`` to ``SENDING_EMAIL`` and queue
   ``SEND_QUOTATION_EMAIL`` (same helper, payload and key as the worker path). If it does not apply, the
   copy is deleted again if it failed before the COMMIT. If the COMMIT itself raises, the outcome is unknown
   (it may have been applied and the email job may point at the copy), so the copy is kept, the job is
   retried and a rerun finds the quotation moved or stores a new copy; the hourly cleanup sweeps strays.

Retries: a bucket failure that can pass (network, timeout, 5xx, throttling) is retried with the job's backoff.
A SHA-256 or size mismatch, a missing object, refused credentials or a bad PDF end the job at once, and the
final hook fails the quotation with ``CAD_GENERATION_FAILED``. A rerun after a crash finds the quotation moved
and only drops its new copy. The cleanup job deletes the temporary copy by reference and has no access to the
bucket, so the original is never removed.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from app.infrastructure.catalog.errors import CatalogError
from app.infrastructure.catalog.service import CatalogService
from app.infrastructure.job_queue.queue import ClaimedJob, NonRetryableJobError
from app.infrastructure.pdf_store.base import PDF_MAGIC, ServerSideCopy, TempPdfStore
from app.infrastructure.pdf_store.errors import PdfStoreError
from app.modules.cad import service as cad_service
from app.modules.quotations import state_machine as sm
from app.modules.quotations.calculation import SOURCE_CATALOG
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation

logger = logging.getLogger("app.cad.catalog")

OUTCOME_FROM_CATALOG = "CATALOG_PDF_STORED"
OUTCOME_SKIPPED = "SKIPPED"


class CommitOutcomeUnknownError(Exception):
    """The COMMIT raised: the transaction may or may not have been applied. The message is a fixed code."""

    def __init__(self) -> None:
        super().__init__("CATALOG_COMMIT_OUTCOME_UNKNOWN")


def _declared_pdf(payload: dict[str, Any]) -> tuple[str, int, str]:
    try:
        if payload["source"] != SOURCE_CATALOG:
            raise KeyError("source")
        pdf = payload["catalog"]["pdf"]
        path, size, sha256 = pdf["path"], pdf["size_bytes"], pdf["sha256"]
    except (KeyError, TypeError):
        raise NonRetryableJobError("CATALOG_JOB_PAYLOAD_INVALID") from None
    if not (isinstance(path, str) and isinstance(size, int) and isinstance(sha256, str)):
        raise NonRetryableJobError("CATALOG_JOB_PAYLOAD_INVALID")
    return path, size, sha256


def resolve_catalog_pdf(
    ctx: WorkflowContext, catalog: CatalogService | None, job: ClaimedJob
) -> dict[str, Any]:
    """Handler of the catalog ``GENERATE_CAD_PDF`` job. Idempotent."""
    quotation_id = job.quotation_id
    if quotation_id is None:
        raise NonRetryableJobError("the job has no quotation")
    path, size, sha256 = _declared_pdf(job.payload)
    if not _waits_for_pdf(ctx, quotation_id):
        return {"outcome": OUTCOME_SKIPPED}
    if catalog is None:
        raise NonRetryableJobError("CATALOG_DISABLED")
    if size > ctx.settings.CAD_MAX_PDF_BYTES:
        raise NonRetryableJobError("CATALOG_PDF_TOO_LARGE")

    store = ctx.pdfs
    try:
        ref = _copy_to_temporary(store, catalog, path, size, sha256)
    except (CatalogError, PdfStoreError) as exc:
        logger.warning(
            "catalog pdf not copied",
            extra={"job_id": str(job.id), "quotation_id": str(quotation_id), "outcome": exc.code},
        )
        if exc.retryable:
            raise  # the worker retries with backoff (the message is a fixed code, never provider text)
        raise NonRetryableJobError(exc.code) from None
    except _InvalidPdfError:
        raise NonRetryableJobError("CATALOG_PDF_INVALID") from None
    try:
        applied = _apply(ctx, quotation_id, ref, sha256, job.idempotency_key)
    except CommitOutcomeUnknownError:
        # The COMMIT may have been applied: the SEND_QUOTATION_EMAIL job may already point at this copy. Keep
        # it. A rerun finds the quotation moved (and skips) or not moved (and stores a new copy); an unused
        # copy is removed by the hourly cleanup.
        logger.error("catalog pdf commit outcome unknown, copy kept", extra={"job_id": str(job.id)})
        raise
    except BaseException:
        _delete_quietly(store, ref)  # failed before the COMMIT: nothing refers to the copy
        raise
    if not applied:
        _delete_quietly(store, ref)  # the quotation already moved: only the new copy goes
        return {"outcome": OUTCOME_SKIPPED}
    logger.info("catalog pdf stored", extra={"job_id": str(job.id), "quotation_id": str(quotation_id)})
    return {"outcome": OUTCOME_FROM_CATALOG, "temp_pdf_ref": ref, "pdf_sha256": sha256, "size_bytes": size}


class _InvalidPdfError(Exception):
    """The catalog bytes verified against the manifest but are not a PDF."""


def _copy_to_temporary(
    store: TempPdfStore, catalog: CatalogService, path: str, size: int, sha256: str
) -> str:
    """Put the catalog PDF in the temporary store and return its reference. Size, SHA-256 and ``%PDF-`` are
    verified before the reference exists.

    A store that can copy inside the provider (``ServerSideCopy``) does it there and verifies the copy. Any
    other store gets the bytes read from the catalog (verified) and written with ``put``.
    """
    if isinstance(store, ServerSideCopy):
        return store.copy_catalog_object(path, expected_size=size, expected_sha256=sha256)
    data = catalog.fetch_verified(path, size, sha256)
    if not data.startswith(PDF_MAGIC):
        raise _InvalidPdfError()
    return store.put(data)


def _delete_quietly(store: TempPdfStore, ref: str) -> None:
    """A store failure here must not hide the error being handled; the hourly sweep removes what is left."""
    try:
        store.delete(ref)
    except PdfStoreError:
        logger.warning("temporary pdf could not be deleted, the sweep will remove it")


def _waits_for_pdf(ctx: WorkflowContext, quotation_id: uuid.UUID) -> bool:
    with ctx.factory() as session:
        status = session.scalar(select(Quotation.status).where(Quotation.id == quotation_id))
    if status is None:
        raise NonRetryableJobError("quotation not found")
    return status in (sm.GENERATING_CAD, sm.GENERATING_PDF)


def _apply(
    ctx: WorkflowContext, quotation_id: uuid.UUID, ref: str, sha256: str, idempotency_key: str
) -> bool:
    """One transaction. ``False`` when the quotation no longer waits for the PDF."""
    now = ctx.clock()
    with ctx.factory() as session:
        transaction = session.begin()
        try:
            quotation = session.execute(
                select(Quotation).where(Quotation.id == quotation_id).with_for_update()
            ).scalar_one_or_none()
            if quotation is None or quotation.status not in (sm.GENERATING_CAD, sm.GENERATING_PDF):
                transaction.rollback()
                return False
            if quotation.status == sm.GENERATING_CAD:
                sm.transition(quotation, sm.GENERATING_PDF)
            sm.transition(quotation, sm.SENDING_EMAIL)
            retention_until = now + timedelta(hours=ctx.settings.CAD_PDF_RETENTION_HOURS)
            cad_service.enqueue_quotation_email(
                session,
                ctx,
                quotation_id,
                ref,
                sha256,
                retention_until,
                cad_service.run_number(idempotency_key),
                now,
            )
            session.flush()
        except BaseException:
            transaction.rollback()  # still before the COMMIT: the caller may delete the copy
            raise
        try:
            transaction.commit()
        except BaseException:
            raise CommitOutcomeUnknownError() from None
    return True
