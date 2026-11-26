"""Retry settings per job type (docs/phase3/04-reliability-and-security-policy.md) and the backoff rule.

Next attempt: ``available_at = now + min(cap, base * 2^(attempt - 1)) + jitter`` where the jitter is
0 to 10 percent of that delay. The values are starting points.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

WORKER_BACKEND = "BACKEND"
WORKER_CAD = "CAD"

CALCULATE_QUOTATION = "CALCULATE_QUOTATION"
GENERATE_CAD_PDF = "GENERATE_CAD_PDF"
SEND_QUOTATION_EMAIL = "SEND_QUOTATION_EMAIL"
SEND_ORDER_CONFIRMATION_EMAIL = "SEND_ORDER_CONFIRMATION_EMAIL"
CLEANUP_TEMP_PDF = "CLEANUP_TEMP_PDF"
EXPIRE_QUOTATIONS = "EXPIRE_QUOTATIONS"

JITTER_FRACTION = 0.10

# Stuck-job lock timeouts of the policy: 10 minutes by default, 30 minutes for CAD jobs.
DEFAULT_LOCK_TIMEOUT = timedelta(minutes=10)
CAD_LOCK_TIMEOUT = timedelta(minutes=30)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int
    base: timedelta
    cap: timedelta


RETRY_POLICY: dict[str, RetryPolicy] = {
    CALCULATE_QUOTATION: RetryPolicy(3, timedelta(seconds=30), timedelta(minutes=5)),
    GENERATE_CAD_PDF: RetryPolicy(3, timedelta(minutes=1), timedelta(minutes=10)),
    SEND_QUOTATION_EMAIL: RetryPolicy(6, timedelta(minutes=1), timedelta(hours=1)),
    SEND_ORDER_CONFIRMATION_EMAIL: RetryPolicy(6, timedelta(minutes=1), timedelta(hours=1)),
    CLEANUP_TEMP_PDF: RetryPolicy(5, timedelta(minutes=5), timedelta(hours=1)),
    # "n/a, scheduled every 5 min": one attempt, the next scheduled run is the retry.
    EXPIRE_QUOTATIONS: RetryPolicy(1, timedelta(0), timedelta(0)),
}

JitterSource = Callable[[], float]
"""Returns a number in [0, 1). Injectable so tests are deterministic."""


def policy_for(job_type: str) -> RetryPolicy:
    return RETRY_POLICY[job_type]


def backoff_delay(policy: RetryPolicy, attempt: int, jitter: JitterSource = random.random) -> timedelta:
    """Delay before attempt ``attempt + 1`` after attempt number ``attempt`` (1-based) failed."""
    if attempt < 1:
        raise ValueError("attempt starts at 1")
    exponent = min(attempt - 1, 30)  # the cap wins long before this, the limit avoids huge numbers
    delay = min(policy.cap, policy.base * (2**exponent))
    return timedelta(seconds=delay.total_seconds() * (1 + JITTER_FRACTION * jitter()))
