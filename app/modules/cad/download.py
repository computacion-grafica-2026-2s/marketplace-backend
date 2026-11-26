"""Public PDF download behind a signed, short-lived link (fallback of the quotation email for large PDFs).

``GET /api/v1/downloads/quotations/{quotation_id}/pdf?expires=<unix seconds>&signature=<hex>``

* No authentication header: the signature IS the credential (``app/core/signed_links.py``: HMAC-SHA256 over
  the quotation id and the expiry, constant-time comparison, rejected after ``expires``).
* The file is found through the quotation: the newest ``SEND_QUOTATION_EMAIL`` job of that quotation holds
  ``temp_pdf_ref`` (validated against the reference pattern again). Nothing in the request names a file.
* Every failure gives the same 404 (bad id, missing or malformed parameters, bad signature, expired link,
  unknown quotation, quotation not waiting for or past sending, file gone), so the endpoint tells nothing.
* The signature is a credential: it is not logged (the access log writes the route template only).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.signed_links import verify_pdf_download
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import SEND_QUOTATION_EMAIL
from app.modules.cad import storage
from app.modules.quotations import state_machine as sm
from app.modules.quotations.models import Quotation

DOWNLOADABLE_STATUSES = (sm.SENDING_EMAIL, sm.SENT)


class DownloadNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Not found.")


def load_signed_pdf(
    session: Session,
    settings: Settings,
    *,
    quotation_id: str,
    expires: str | None,
    signature: str | None,
    now: datetime,
) -> bytes:
    """The PDF bytes for a valid link, otherwise ``DownloadNotFoundError`` (always the same answer)."""
    try:
        parsed_id = uuid.UUID(quotation_id)
    except ValueError:
        raise DownloadNotFoundError() from None
    if expires is None or signature is None:
        raise DownloadNotFoundError()
    secret = settings.APP_SECRET_KEY.get_secret_value()
    if not verify_pdf_download(secret, parsed_id, expires, signature, now):
        raise DownloadNotFoundError()
    status = session.scalars(select(Quotation.status).where(Quotation.id == parsed_id)).one_or_none()
    if status not in DOWNLOADABLE_STATUSES:
        raise DownloadNotFoundError()
    payload = session.scalars(
        select(Job.payload)
        .where(Job.quotation_id == parsed_id, Job.job_type == SEND_QUOTATION_EMAIL)
        .order_by(Job.created_at.desc(), Job.id)
        .limit(1)
    ).one_or_none()
    ref = None if payload is None else payload.get("temp_pdf_ref")
    if not isinstance(ref, str) or not storage.is_valid_ref(ref):
        raise DownloadNotFoundError()
    content = storage.read_pdf(settings.CAD_TEMP_DIRECTORY, ref)
    if content is None:
        raise DownloadNotFoundError()
    return content
