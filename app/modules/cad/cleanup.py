"""Handler of the ``CLEANUP_TEMP_PDF`` job (registered in the quotation worker).

Two payload shapes:

* ``{"temp_pdf_ref": "<32 hex>.pdf"}``: delete that file. A missing file counts as success, so a repeat
  or a late run is harmless. A reference that does not match the pattern is never used as a path: the job
  fails without retry.
* ``{"sweep": true}``: the periodic safety net. Removes stored PDFs older than ``CAD_PDF_RETENTION_HOURS``
  whatever the state of any job, so orphans do not stay forever.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from app.infrastructure.job_queue.queue import ClaimedJob, NonRetryableJobError
from app.modules.cad import storage
from app.modules.quotations.context import WorkflowContext

logger = logging.getLogger("app.cad.cleanup")

OUTCOME_DELETED = "DELETED"
OUTCOME_ALREADY_GONE = "ALREADY_GONE"
OUTCOME_SWEPT = "SWEPT"


def cleanup_temp_pdf(ctx: WorkflowContext, job: ClaimedJob) -> dict[str, Any]:
    directory = ctx.settings.CAD_TEMP_DIRECTORY
    if job.payload.get("sweep") is True:
        limit = ctx.clock() - timedelta(hours=ctx.settings.CAD_PDF_RETENTION_HOURS)
        removed = storage.cleanup_orphans(directory, limit)
        if removed:
            logger.info(f"orphan sweep removed {len(removed)} temporary PDF files")
        return {"outcome": OUTCOME_SWEPT, "removed": len(removed)}
    ref = job.payload.get("temp_pdf_ref")
    if not isinstance(ref, str) or not storage.is_valid_ref(ref):
        raise NonRetryableJobError("the job has no valid temp_pdf_ref")
    deleted = storage.delete_pdf(directory, ref)
    return {"outcome": OUTCOME_DELETED if deleted else OUTCOME_ALREADY_GONE}
