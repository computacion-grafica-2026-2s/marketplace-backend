"""Correlation id: generation, validation and propagation (context variable and ASGI scope)."""

import re
import uuid
from contextvars import ContextVar
from typing import Any

CORRELATION_ID_HEADER = "X-Correlation-ID"
SCOPE_KEY = "correlation_id"

# Accept a caller-supplied id only when it is short and made of safe characters.
_VALID_ID = re.compile(r"^[A-Za-z0-9._-]{1,100}$")

_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def new_correlation_id() -> str:
    return uuid.uuid4().hex


def resolve_correlation_id(incoming: str | None) -> str:
    if incoming and _VALID_ID.fullmatch(incoming):
        return incoming
    return new_correlation_id()


def get_correlation_id() -> str | None:
    return _correlation_id.get()


def set_correlation_id(value: str | None) -> None:
    _correlation_id.set(value)


def correlation_id_from_scope(scope: Any) -> str:
    """Id stored by the middleware. Falls back to a fresh id if the middleware did not run."""
    value = scope.get(SCOPE_KEY)
    return value if isinstance(value, str) else new_correlation_id()
