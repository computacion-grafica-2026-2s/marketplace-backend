"""Error types of the planning engine.

Every error carries a stable machine ``code`` and a short ``message`` that is safe to show to
users (it never contains stock figures, prices or secrets). Callers (the quotation workflow)
map these to ``FAILED`` or ``REQUIRES_REVIEW`` with a safe reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class PlanningError(Exception):
    """Base class of all planning engine errors."""

    code: str
    message: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FormulaErrorCode(StrEnum):
    SYNTAX_ERROR = "SYNTAX_ERROR"
    UNKNOWN_IDENTIFIER = "UNKNOWN_IDENTIFIER"
    UNKNOWN_FUNCTION = "UNKNOWN_FUNCTION"
    DIVISION_BY_ZERO = "DIVISION_BY_ZERO"
    NEGATIVE_RESULT = "NEGATIVE_RESULT"
    NON_FINITE = "NON_FINITE"
    TYPE_ERROR = "TYPE_ERROR"


class FormulaError(PlanningError):
    """A formula could not be parsed or evaluated. ``position`` is a 0-based character offset."""

    def __init__(self, code: FormulaErrorCode, message: str, position: int | None = None) -> None:
        super().__init__(code.value, message if position is None else f"{message} (at {position})")
        self.formula_code = code
        self.position = position


class IssueCode(StrEnum):
    """Validation codes of rules V1 to V8 (docs/phase1/02-bom-operations-dag.md)."""

    CYCLE = "CYCLE"  # V1, V2
    ORPHAN_EDGE = "ORPHAN_EDGE"  # V3
    CROSS_PRODUCT_EDGE = "CROSS_PRODUCT_EDGE"  # V4
    NO_TERMINAL = "NO_TERMINAL"  # V5
    BAD_TERMINAL = "BAD_TERMINAL"  # V5
    UNKNOWN_DURATION = "UNKNOWN_DURATION"  # V6 (warning)
    COMPONENT_CYCLE = "COMPONENT_CYCLE"  # V7
    BAD_FORMULA = "BAD_FORMULA"  # V8


@dataclass(frozen=True)
class ValidationIssue:
    """One finding. ``subjects`` are node keys or ids (for a cycle, the names on the cycle)."""

    code: IssueCode
    message: str
    subjects: tuple[str, ...] = ()
    is_warning: bool = False


class DagValidationError(PlanningError):
    """Raised when validation finds at least one error. ``issues`` holds all findings."""

    def __init__(self, issues: tuple[ValidationIssue, ...]) -> None:
        errors = [i for i in issues if not i.is_warning]
        first = errors[0] if errors else issues[0]
        super().__init__(first.code.value, first.message)
        self.issues = issues

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(i.code.value for i in self.issues if not i.is_warning)


class PlanningDataError(PlanningError):
    """Master data needed by the plan is missing or invalid (inactive material, bad duration)."""
