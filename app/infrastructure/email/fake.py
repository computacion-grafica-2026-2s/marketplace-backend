"""In-memory ``EmailSender`` for tests: records messages and can simulate failures."""

from __future__ import annotations

import threading
import uuid
from collections import deque

from app.infrastructure.email.base import EmailMessage, SendResult, accepted_result, failed_result


class FakeEmailSender:
    """Records every accepted message in ``sent``.

    ``fail_next(n, retryable=...)`` makes the next ``n`` calls fail (a queue of scripted outcomes), after
    which calls are accepted again. ``attempts`` records every call (accepted or not), so tests can tell a
    retry from a duplicate.
    """

    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.attempts: list[EmailMessage] = []
        self._scripted: deque[SendResult] = deque()
        self._lock = threading.Lock()

    def fail_next(self, times: int = 1, *, retryable: bool = True, error: str = "simulated failure") -> None:
        with self._lock:
            for _ in range(times):
                self._scripted.append(failed_result(error, retryable=retryable))

    def fail_always(self, *, retryable: bool = True, error: str = "simulated failure") -> None:
        self.fail_next(10_000, retryable=retryable, error=error)

    def clear_failures(self) -> None:
        with self._lock:
            self._scripted.clear()

    def send(self, message: EmailMessage) -> SendResult:
        with self._lock:
            self.attempts.append(message)
            if self._scripted:
                return self._scripted.popleft()
            self.sent.append(message)
        return accepted_result(f"<fake-{uuid.uuid4().hex}@fake.invalid>")
