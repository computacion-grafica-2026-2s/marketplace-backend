"""Errors of the email handlers."""

from __future__ import annotations


class EmailRetryableError(Exception):
    """A send failed in a way a retry can fix (timeout, connection error, SMTP 4xx).

    ``reason`` is safe text (for example ``SMTP 421``): it is stored in ``jobs.last_error``. The email worker
    treats this error like any retryable error: the job returns to ``PENDING`` with backoff, or
    becomes ``DEAD``
    when its attempts are used up.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
