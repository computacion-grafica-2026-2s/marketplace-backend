"""Quotation status transitions (docs/phase1/04-state-machines.md).

``TRANSITIONS`` is the diagram of the document as a table. Every status change made by the
quotations module goes through ``transition``, which raises ``IllegalTransitionError`` for anything
that is not in the table. Terminal states (``ACCEPTED``, ``EXPIRED``, ``FAILED``) have no exit.
"""

from __future__ import annotations

from typing import Protocol

PENDING = "PENDING"
CALCULATING = "CALCULATING"
GENERATING_CAD = "GENERATING_CAD"
GENERATING_PDF = "GENERATING_PDF"
SENDING_EMAIL = "SENDING_EMAIL"
SENT = "SENT"
ACCEPTED = "ACCEPTED"
EXPIRED = "EXPIRED"
FAILED = "FAILED"
REQUIRES_REVIEW = "REQUIRES_REVIEW"

ALL_STATUSES: tuple[str, ...] = (
    PENDING,
    CALCULATING,
    GENERATING_CAD,
    GENERATING_PDF,
    SENDING_EMAIL,
    SENT,
    ACCEPTED,
    EXPIRED,
    FAILED,
    REQUIRES_REVIEW,
)

TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({CALCULATING}),
    CALCULATING: frozenset({GENERATING_CAD, FAILED, REQUIRES_REVIEW}),
    REQUIRES_REVIEW: frozenset({CALCULATING}),
    GENERATING_CAD: frozenset({GENERATING_PDF, FAILED}),
    GENERATING_PDF: frozenset({SENDING_EMAIL, FAILED}),
    SENDING_EMAIL: frozenset({SENT, FAILED, EXPIRED}),
    SENT: frozenset({ACCEPTED, EXPIRED}),
    ACCEPTED: frozenset(),
    EXPIRED: frozenset(),
    FAILED: frozenset(),
}

TERMINAL_STATUSES = frozenset(s for s, targets in TRANSITIONS.items() if not targets)


class IllegalTransitionError(Exception):
    def __init__(self, current: str, new: str) -> None:
        super().__init__(f"illegal quotation transition {current} -> {new}")
        self.current = current
        self.new = new


class HasStatus(Protocol):
    status: str


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, frozenset())


def check_transition(current: str, new: str) -> None:
    if not can_transition(current, new):
        raise IllegalTransitionError(current, new)


def transition(quotation: HasStatus, new: str) -> None:
    """Move ``quotation`` to ``new`` or raise ``IllegalTransitionError`` (the object is then unchanged)."""
    check_transition(quotation.status, new)
    quotation.status = new
