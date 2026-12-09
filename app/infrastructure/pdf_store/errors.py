"""Errors of the temporary PDF store. The messages are fixed texts of this application.

No message carries provider text, a key, a URL or a bucket name, so any of them can be logged or stored in
``jobs.last_error``. ``retryable`` tells a job handler whether trying again can help. Over HTTP (the signed
download, the CAD upload) they answer 503 with the fixed code.
"""

from __future__ import annotations

from app.core.exceptions import AppError


class PdfStoreError(AppError):
    code = "TEMP_PDF_STORE_ERROR"
    status_code = 503
    retryable = False

    def __init__(self) -> None:
        super().__init__("The temporary PDF storage is not available.", code=self.code)


class PdfStoreUnavailableError(PdfStoreError):
    """Network failure, timeout, throttling or a 5xx answer of the bucket: trying again can help."""

    code = "TEMP_PDF_UNAVAILABLE"
    retryable = True


class PdfStoreAccessError(PdfStoreError):
    """The bucket refused the credentials (deployment problem). Not fixed by a retry."""

    code = "TEMP_PDF_ACCESS_DENIED"


class PdfStoreMisconfiguredError(PdfStoreError):
    """The bucket or the endpoint does not exist. Not fixed by a retry."""

    code = "TEMP_PDF_MISCONFIGURED"
