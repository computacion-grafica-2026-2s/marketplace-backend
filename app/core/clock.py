"""Injectable time source. Code that needs "now" takes a ``Clock`` so tests never sleep."""

from collections.abc import Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]
"""Returns the current time as a timezone-aware datetime (UTC)."""


def utc_now() -> datetime:
    return datetime.now(UTC)
