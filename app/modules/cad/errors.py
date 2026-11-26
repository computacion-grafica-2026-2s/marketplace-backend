"""Errors of the internal CAD API. Codes are stable and machine-readable (error envelope)."""

from __future__ import annotations

from app.core.exceptions import AppError, ErrorDetail, NotFoundError


class InvalidWorkerCredentialError(AppError):
    """Missing or wrong worker credential. The message never says which."""

    status_code = 401
    code = "INVALID_WORKER_CREDENTIAL"

    def __init__(self) -> None:
        super().__init__("A valid worker credential is required.", headers={"WWW-Authenticate": "Bearer"})


class CadJobNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("CAD job not found.")


class CadJobNotClaimedError(AppError):
    """A result for a job that is waiting in the queue: nobody has claimed it."""

    status_code = 409
    code = "CAD_JOB_NOT_CLAIMED"

    def __init__(self) -> None:
        super().__init__("The job is not being processed.")


class CadLockNotHeldError(AppError):
    """Heartbeat from a worker that does not hold the job lock."""

    status_code = 409
    code = "CAD_LOCK_NOT_HELD"

    def __init__(self) -> None:
        super().__init__("The job is not locked by this worker.")


class CadResultConflictError(AppError):
    status_code = 409
    code = "CAD_RESULT_CONFLICT"

    def __init__(self) -> None:
        super().__init__("A different result was already recorded for this job.")


class CadQuotationStateError(AppError):
    """The quotation is no longer waiting for this PDF (for example it already failed)."""

    status_code = 409
    code = "CAD_QUOTATION_STATE_INVALID"

    def __init__(self) -> None:
        super().__init__("The quotation is no longer waiting for this result.")


class CadResultInvalidError(AppError):
    """The result document, or the relation between it and the upload, is not valid."""

    status_code = 422
    code = "VALIDATION_FAILED"

    def __init__(self, issues: list[tuple[str, str]]) -> None:
        super().__init__(
            "The request is not valid.", details=[ErrorDetail(field, issue) for field, issue in issues]
        )


class CadPdfInvalidError(AppError):
    """Size, hash or content of the uploaded PDF does not match the result."""

    status_code = 422
    code = "CAD_PDF_INVALID"

    def __init__(self, field: str, issue: str) -> None:
        super().__init__("The uploaded PDF is not valid.", details=[ErrorDetail(field, issue)])


class CadPdfTooLargeError(AppError):
    status_code = 413
    code = "CAD_PDF_TOO_LARGE"

    def __init__(self) -> None:
        super().__init__("The PDF exceeds the size limit.")
