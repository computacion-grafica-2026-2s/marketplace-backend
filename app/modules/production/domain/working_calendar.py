"""Working-day calendar and delivery date (docs/phase2/02-scheduling-engine.md).

Rules from the document:

* Working days are Monday to Friday by default (A-04). The weekdays and a list of holidays are
  configuration, and ``to_snapshot`` returns what belongs in ``assumptions_snapshot``.
* Day 0 is the start of the first working day on or after the calculation date. A calculation on
  a weekend (or a holiday) starts on the next working day.
* Fractional totals are rounded up to whole working days for the date. The schedule itself keeps
  the fractions.
* For ``N > 0`` the delivery date is the N-th working day, counting the start day as day 1. For
  ``N = 0`` it is the start day.

Weekday numbers follow ``datetime.date.weekday()`` (Monday is 0, Sunday is 6).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any

from app.modules.production.domain.errors import PlanningDataError

MAX_WORKING_DAYS = 36500
_DEFAULT_WEEKDAYS = frozenset({0, 1, 2, 3, 4})


@dataclass(frozen=True)
class WorkingCalendar:
    working_weekdays: frozenset[int] = _DEFAULT_WEEKDAYS
    holidays: frozenset[date] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not self.working_weekdays or not self.working_weekdays <= set(range(7)):
            raise PlanningDataError("BAD_CALENDAR", "working weekdays must be a non-empty subset of 0..6")

    def is_working_day(self, day: date) -> bool:
        return day.weekday() in self.working_weekdays and day not in self.holidays

    def start_day(self, calculation_date: date) -> date:
        """Day 0: the first working day on or after the calculation date."""
        day = calculation_date
        while not self.is_working_day(day):
            day += timedelta(days=1)
        return day

    @staticmethod
    def whole_days(total_days: Decimal) -> int:
        """The total rounded up to whole working days."""
        if total_days < 0:
            raise PlanningDataError("NEGATIVE_DURATION", "the total duration is negative")
        whole = int(total_days.to_integral_value(rounding=ROUND_CEILING))
        if whole > MAX_WORKING_DAYS:
            raise PlanningDataError("DURATION_TOO_LARGE", "the total duration is too large")
        return whole

    def delivery_date(self, calculation_date: date, total_days: Decimal) -> date:
        """The estimated delivery date for a total of ``total_days`` working days."""
        remaining = self.whole_days(total_days)
        day = self.start_day(calculation_date)
        remaining -= 1  # the start day is working day 1
        while remaining > 0:
            day += timedelta(days=1)
            if self.is_working_day(day):
                remaining -= 1
        return day

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "working_weekdays": sorted(self.working_weekdays),
            "holidays": sorted(d.isoformat() for d in self.holidays),
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> WorkingCalendar:
        return cls(
            frozenset(int(x) for x in data["working_weekdays"]),
            frozenset(date.fromisoformat(x) for x in data["holidays"]),
        )
