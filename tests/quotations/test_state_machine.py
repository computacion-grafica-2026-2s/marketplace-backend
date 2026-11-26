"""Quotation state machine (docs/phase1/04-state-machines.md): the table and the illegal transitions."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.modules.quotations import state_machine as sm

# Every edge of the diagram of the document, written out independently of the implementation.
DOCUMENTED_EDGES = {
    ("PENDING", "CALCULATING"),
    ("CALCULATING", "GENERATING_CAD"),
    ("CALCULATING", "FAILED"),
    ("CALCULATING", "REQUIRES_REVIEW"),
    ("GENERATING_CAD", "GENERATING_PDF"),
    ("GENERATING_CAD", "FAILED"),
    ("GENERATING_PDF", "SENDING_EMAIL"),
    ("GENERATING_PDF", "FAILED"),
    ("SENDING_EMAIL", "SENT"),
    ("SENDING_EMAIL", "FAILED"),
    ("SENT", "ACCEPTED"),
    ("SENT", "EXPIRED"),
    ("SENDING_EMAIL", "EXPIRED"),
    ("REQUIRES_REVIEW", "CALCULATING"),
}


@dataclass
class Row:
    status: str


def test_table_matches_the_documented_edges_exactly() -> None:
    actual = {(a, b) for a, targets in sm.TRANSITIONS.items() for b in targets}
    assert actual == DOCUMENTED_EDGES


def test_every_status_is_in_the_table() -> None:
    assert set(sm.TRANSITIONS) == set(sm.ALL_STATUSES)
    assert len(sm.ALL_STATUSES) == 10


@pytest.mark.parametrize(("current", "new"), sorted(DOCUMENTED_EDGES))
def test_legal_transitions_are_applied(current: str, new: str) -> None:
    row = Row(current)
    sm.transition(row, new)
    assert row.status == new


@pytest.mark.parametrize(
    ("current", "new"),
    sorted((a, b) for a in sm.ALL_STATUSES for b in sm.ALL_STATUSES if (a, b) not in DOCUMENTED_EDGES),
)
def test_every_other_transition_raises_and_leaves_the_status(current: str, new: str) -> None:
    row = Row(current)
    with pytest.raises(sm.IllegalTransitionError) as caught:
        sm.transition(row, new)
    assert row.status == current
    assert (caught.value.current, caught.value.new) == (current, new)


def test_terminal_states_have_no_exit() -> None:
    assert {"ACCEPTED", "EXPIRED", "FAILED"} == sm.TERMINAL_STATUSES
    for terminal in sm.TERMINAL_STATUSES:
        assert not any(sm.can_transition(terminal, other) for other in sm.ALL_STATUSES)


def test_unknown_statuses_raise() -> None:
    with pytest.raises(sm.IllegalTransitionError):
        sm.check_transition("NOPE", "PENDING")
    with pytest.raises(sm.IllegalTransitionError):
        sm.check_transition("PENDING", "NOPE")
