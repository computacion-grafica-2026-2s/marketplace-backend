from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.modules.production.domain.errors import PlanningDataError
from app.modules.production.domain.working_calendar import WorkingCalendar

D = Decimal
CAL = WorkingCalendar()


def test_documented_example_wednesday_plus_10_is_tuesday_dec_8() -> None:
    start = date(2026, 11, 25)
    assert start.strftime("%A") == "Wednesday"
    delivery = CAL.delivery_date(start, D(10))
    assert delivery == date(2026, 12, 8)
    assert delivery.strftime("%A") == "Tuesday"


def test_n_zero_is_the_start_day_and_n_one_too() -> None:
    assert CAL.delivery_date(date(2026, 11, 25), D(0)) == date(2026, 11, 25)
    assert CAL.delivery_date(date(2026, 11, 25), D(1)) == date(2026, 11, 25)
    assert CAL.delivery_date(date(2026, 11, 25), D(2)) == date(2026, 11, 26)


def test_weekend_calculation_starts_next_monday() -> None:
    saturday, sunday = date(2026, 11, 28), date(2026, 11, 29)
    assert CAL.start_day(saturday) == date(2026, 11, 30)
    assert CAL.start_day(sunday) == date(2026, 11, 30)
    assert CAL.delivery_date(saturday, D(0)) == date(2026, 11, 30)
    assert CAL.delivery_date(sunday, D(3)) == date(2026, 12, 2)


def test_fractional_total_is_rounded_up_for_the_date() -> None:
    assert CAL.delivery_date(date(2026, 11, 25), D("2.01")) == date(2026, 11, 27)
    assert CAL.delivery_date(date(2026, 11, 25), D("2.00")) == date(2026, 11, 26)
    assert CAL.delivery_date(date(2026, 11, 25), D("0.25")) == date(2026, 11, 25)
    assert CAL.whole_days(D("9.01")) == 10


def test_holidays_are_skipped() -> None:
    cal = WorkingCalendar(holidays=frozenset({date(2026, 11, 26)}))
    assert cal.delivery_date(date(2026, 11, 25), D(2)) == date(2026, 11, 27)
    assert cal.start_day(date(2026, 11, 26)) == date(2026, 11, 27)
    # A holiday on the Monday after a weekend calculation pushes Day 0 to Tuesday.
    cal = WorkingCalendar(holidays=frozenset({date(2026, 11, 30)}))
    assert cal.start_day(date(2026, 11, 28)) == date(2026, 12, 1)


def test_configurable_weekdays() -> None:
    six_day = WorkingCalendar(working_weekdays=frozenset({0, 1, 2, 3, 4, 5}))
    assert six_day.delivery_date(date(2026, 11, 25), D(5)) == date(2026, 11, 30)  # Sunday skipped
    assert six_day.delivery_date(date(2026, 11, 25), D(4)) == date(2026, 11, 28)  # Wed, Thu, Fri, Sat
    mon_only = WorkingCalendar(working_weekdays=frozenset({0}))
    assert mon_only.delivery_date(date(2026, 11, 25), D(2)) == date(2026, 12, 7)


def test_invalid_calendars_and_totals() -> None:
    with pytest.raises(PlanningDataError):
        WorkingCalendar(working_weekdays=frozenset())
    with pytest.raises(PlanningDataError):
        WorkingCalendar(working_weekdays=frozenset({7}))
    with pytest.raises(PlanningDataError):
        CAL.delivery_date(date(2026, 11, 25), D(-1))
    with pytest.raises(PlanningDataError):
        CAL.delivery_date(date(2026, 11, 25), D(10**9))


def test_snapshot_round_trip() -> None:
    cal = WorkingCalendar(frozenset({0, 1, 2}), frozenset({date(2026, 12, 25)}))
    snapshot = cal.to_snapshot()
    assert snapshot == {"working_weekdays": [0, 1, 2], "holidays": ["2026-12-25"]}
    assert WorkingCalendar.from_snapshot(snapshot) == cal


@settings(max_examples=300, deadline=None)
@given(
    st.dates(min_value=date(2026, 1, 1), max_value=date(2030, 12, 31)),
    st.integers(min_value=0, max_value=200),
)
def test_delivery_date_properties(start: date, n: int) -> None:
    delivery = CAL.delivery_date(start, D(n))
    assert CAL.is_working_day(delivery)
    assert delivery >= CAL.start_day(start)
    working_days = [
        CAL.start_day(start).toordinal() + i
        for i in range((delivery - CAL.start_day(start)).days + 1)
        if CAL.is_working_day(date.fromordinal(CAL.start_day(start).toordinal() + i))
    ]
    assert len(working_days) == max(n, 1)  # the start day counts as day 1
