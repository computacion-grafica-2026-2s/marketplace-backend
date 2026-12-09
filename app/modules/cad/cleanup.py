"""Handler of the ``CLEANUP_TEMP_PDF`` job (registered in the quotation worker).

Two payload shapes:

* ``{"temp_pdf_ref": "<32 hex>.pdf"}``: delete that file. A missing file counts as success, so a repeat
  or a late run is harmless. A reference that does not match the pattern is never used as a path: the job
  fails without retry.
* ``{"sweep": true}``: the periodic safety net. Removes stored PDFs older than ``CAD_PDF_RETENTION_HOURS``
  whatever the state of any job, so orphans do not stay forever.

The store is the one of ``TEMP_PDF_STORE`` (a directory or the ``TEMP_PDF_S3_PREFIX`` prefix of the bucket).
way the handler can only reach temporary PDFs: with ``s3`` the store lists and deletes names that match the
reference pattern under that prefix, so the catalog objects are out of its reach.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from app.infrastructure.job_queue.queue import ClaimedJob, NonRetryableJobError
from app.infrastructure.pdf_store.errors import PdfStoreError
from app.modules.quotations.context import WorkflowContext

logger = logging.getLogger("app.cad.cleanup")

OUTCOME_DELETED = "DELETED"
OUTCOME_ALREADY_GONE = "ALREADY_GONE"
OUTCOME_SWEPT = "SWEPT"


def cleanup_temp_pdf(ctx: WorkflowContext, job: ClaimedJob) -> dict[str, Any]:
    store = ctx.pdfs
    try:
        if job.payload.get("sweep") is True:
            limit = ctx.clock() - timedelta(hours=ctx.settings.CAD_PDF_RETENTION_HOURS)
            removed = store.sweep(limit)
            if removed:
                logger.info(f"orphan sweep removed {len(removed)} temporary PDF files")
            return {"outcome": OUTCOME_SWEPT, "removed": len(removed)}
        ref = job.payload.get("temp_pdf_ref")
        if not isinstance(ref, str) or not store.is_valid_ref(ref):
            raise NonRetryableJobError("the job has no valid temp_pdf_ref")
        deleted = store.delete(ref)
    except PdfStoreError as exc:
        if exc.retryable:
            raise  # the worker retries with backoff (the message is a fixed code, never provider text)
        raise NonRetryableJobError(exc.code) from None
    return {"outcome": OUTCOME_DELETED if deleted else OUTCOME_ALREADY_GONE}
