"""Domain exceptions, the common error envelope and the handlers that produce it.

Envelope (docs/phase3/02-api-summary.md):
``{"error": {"code", "message", "correlation_id", "details": [{"field", "issue"}]}}``.
Domain exceptions map to HTTP status codes in this one place. Responses never contain stack
traces or SQL. Unexpected errors return a generic 500 and are logged server-side only.
"""

import logging
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.correlation import CORRELATION_ID_HEADER, correlation_id_from_scope

logger = logging.getLogger("app.errors")

_HTTP_STATUS_CODES = {
    404: "NOT_FOUND",
    403: "FORBIDDEN",
    429: "RATE_LIMITED",
}


@dataclass(frozen=True)
class ErrorDetail:
    field: str
    issue: str


class AppError(Exception):
    """Base class for expected, client-visible errors. ``code`` is stable and machine-readable."""

    status_code: int = 400
    code: str = "BAD_REQUEST"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: list[ErrorDetail] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details or []
        self.headers = headers


class NotFoundError(AppError):
    status_code = 404
    code = "NOT_FOUND"


class ForbiddenError(AppError):
    status_code = 403
    code = "FORBIDDEN"


class ConflictError(AppError):
    status_code = 409
    code = "CONFLICT"


class UnprocessableError(AppError):
    """The request is well formed but its content is refused (422). Pass ``code`` for a specific reason."""

    status_code = 422
    code = "VALIDATION_FAILED"


def error_body(
    code: str, message: str, correlation_id: str, details: list[ErrorDetail] | None = None
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": correlation_id,
            "details": [{"field": d.field, "issue": d.issue} for d in details or []],
        }
    }


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: list[ErrorDetail] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    correlation_id = correlation_id_from_scope(request.scope)
    response_headers = {CORRELATION_ID_HEADER: correlation_id, **(headers or {})}
    return JSONResponse(
        status_code=status_code,
        content=error_body(code, message, correlation_id, details),
        headers=response_headers,
    )


async def _app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    return error_response(request, exc.status_code, exc.code, exc.message, exc.details, exc.headers)


async def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    details = [
        # Only the location and the message are returned, never the submitted value.
        ErrorDetail(field=".".join(str(part) for part in err["loc"]), issue=str(err["msg"]))
        for err in exc.errors()
    ]
    return error_response(request, 422, "VALIDATION_FAILED", "The request is not valid.", details)


async def _http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = _HTTP_STATUS_CODES.get(exc.status_code, "HTTP_ERROR")
    message = "Resource not found." if exc.status_code == 404 else str(exc.detail)
    headers = dict(exc.headers) if exc.headers else None
    return error_response(request, exc.status_code, code, message, headers=headers)


async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    correlation_id = correlation_id_from_scope(request.scope)
    logger.error(
        "unhandled exception",
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={"correlation_id": correlation_id},
    )
    return error_response(request, 500, "INTERNAL_ERROR", "An internal error occurred.")


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)
