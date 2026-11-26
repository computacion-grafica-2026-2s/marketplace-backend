"""Injectable time source. Code that needs "now" takes a ``Clock`` so tests never sleep."""

from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import Request

Clock = Callable[[], datetime]
"""Returns the current time as a timezone-aware datetime (UTC)."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def get_clock(request: Request) -> Clock:
    """FastAPI dependency: ``app.state.clock`` when set (tests), else the system clock."""
    clock: Clock = getattr(request.app.state, "clock", utc_now)
    return clock
