"""Pure ASGI middleware: correlation id and one structured access-log line per request.

The access log records the method, the route template (``/confirmations/{token}``, never the
concrete path), the status and the duration. Request bodies, query strings, headers and
token path segments are never logged. For requests that match no route the path is logged
with every long opaque segment redacted.
"""

import logging
import re
import time
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.correlation import (
    CORRELATION_ID_HEADER,
    SCOPE_KEY,
    resolve_correlation_id,
    set_correlation_id,
)

access_logger = logging.getLogger("app.access")

# A segment is kept when it is short, or a UUID. Anything else long and opaque is redacted.
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_MAX_PLAIN_SEGMENT = 24


def redact_path(path: str) -> str:
    segments = []
    for segment in path.split("/"):
        if len(segment) > _MAX_PLAIN_SEGMENT and not _UUID.match(segment):
            segments.append("{redacted}")
        else:
            segments.append(segment)
    return "/".join(segments)


def loggable_path(scope: Scope) -> str:
    route: Any = scope.get("route")
    template = getattr(route, "path", None)
    if isinstance(template, str):
        return template
    return redact_path(str(scope.get("path", "")))


class CorrelationIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        correlation_id = resolve_correlation_id(Headers(scope=scope).get(CORRELATION_ID_HEADER))
        scope[SCOPE_KEY] = correlation_id
        set_correlation_id(correlation_id)
        status_code = 500
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = MutableHeaders(scope=message)
                headers[CORRELATION_ID_HEADER] = correlation_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            access_logger.info(
                "request",
                extra={
                    "method": scope.get("method"),
                    "path": loggable_path(scope),
                    "status": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    "correlation_id": correlation_id,
                },
            )
            set_correlation_id(None)
