"""Real concurrency: separate database connections, one per thread, started together on a barrier.

Nothing here is mocked except two small delay hooks in the serialization tests. Every test runs its scenario
repeatedly (``ITERATIONS``) with fresh rows, and the autouse fixture of the package runs the reconciliation
afterwards. The tests call ``confirmation.confirm`` (not ``confirm_with_retry``), so a deadlock would surface
as an error instead of being retried silently.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.modules.inventory import service as inventory
from app.modules.inventory.models import InventoryReservation
from app.modules.orders import confirmation
from app.modules.orders.confirmation import ConfirmationResult
from app.modules.orders.errors import InsufficientStockError
from app.modules.orders.models import Order
from tests.orders.conftest import (
    SessionFactory,
    make_confirmable,
    make_material,
    orders_of,
    quotation_status,
    stock_of,
)
from tests.quotations.conftest import FakeClock, make_user

ITERATIONS = 20
JOIN_TIMEOUT = 60


def run_parallel(factory: SessionFactory, calls: list[Callable[[Session], Any]]) -> list[Any]:
    """Run each call in its own thread with its own session and connection. Results (or the exception)
    are returned in call order. All threads start together."""
    barrier = threading.Barrier(len(calls))
    results: list[Any] = [None] * len(calls)

    def runner(index: int, call: Callable[[Session], Any]) -> None:
        with factory() as session:
            barrier.wait(timeout=JOIN_TIMEOUT)
            try:
                results[index] = call(session)
            except BaseException as exc:
                results[index] = exc

    threads = [threading.Thread(target=runner, args=(i, call)) for i, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_TIMEOUT)
        assert not thread.is_alive(), "a confirmation hung"
    return results


def confirm_call(clock: FakeClock, user_id: Any, token: str) -> Callable[[Session], ConfirmationResult]:
    def call(session: Session) -> ConfirmationResult:
        return confirmation.confirm(session, user_id=user_id, raw_token=token, now=clock())

    return call


def count(session: Session, model: Any) -> int:
    session.rollback()
    return int(session.scalar(select(func.count()).select_from(model)) or 0)


# ------------------------------------------------------------------------------------ (a) and (b)


@pytest.mark.parametrize("callers", [2, 8], ids=["two-callers", "eight-callers"])
def test_simultaneous_confirmations_of_one_quotation_create_one_order(
    factory: SessionFactory, session: Session, clock: FakeClock, callers: int
) -> None:
    user = make_user(session, "Racer")
    for _ in range(ITERATIONS):
        a = make_material(session, on_hand="10")
        b = make_material(session, on_hand="6")
        q = make_confirmable(session, clock, user, [(a, "4"), (b, "6")])

        results = run_parallel(factory, [confirm_call(clock, user.id, q.token)] * callers)

        assert all(isinstance(r, ConfirmationResult) for r in results), results
        assert len({r.order.id for r in results}) == 1  # every caller got the same order
        (order,) = orders_of(session, q.quotation_id)
        assert order.id == results[0].order.id
        rows = session.scalars(
            select(InventoryReservation).where(InventoryReservation.order_id == order.id)
        ).all()
        assert sorted(r.quantity for r in rows) == [Decimal("4"), Decimal("6")]
        assert stock_of(session, a) == (Decimal("10"), Decimal("4"))  # reserved once, not per caller
        assert stock_of(session, b) == (Decimal("6"), Decimal("6"))
        assert quotation_status(session, q.quotation_id) == "ACCEPTED"
    assert count(session, Order) == ITERATIONS
    assert count(session, InventoryReservation) == ITERATIONS * 2


# ------------------------------------------------------------------------------------------- (c)


@pytest.mark.parametrize(("competitors", "slots"), [(2, 1), (6, 3)], ids=["two-for-one", "six-for-three"])
def test_quotations_competing_for_the_last_stock(
    factory: SessionFactory, session: Session, clock: FakeClock, competitors: int, slots: int
) -> None:
    for _ in range(ITERATIONS):
        scarce = make_material(session, on_hand=str(5 * slots))
        other = make_material(session, on_hand="100")  # the winner reserves this one too: loser must not
        quotes = [
            make_confirmable(session, clock, make_user(session, f"C{i}"), [(other, "1"), (scarce, "5")])
            for i in range(competitors)
        ]

        results = run_parallel(factory, [confirm_call(clock, q.user_id, q.token) for q in quotes])

        winners = [r for r in results if isinstance(r, ConfirmationResult)]
        losers = [r for r in results if isinstance(r, InsufficientStockError)]
        assert len(winners) == slots and len(losers) == competitors - slots, results
        on_hand, reserved = stock_of(session, scarce)
        assert (on_hand, reserved) == (Decimal(5 * slots), Decimal(5 * slots))  # never negative, never over
        assert stock_of(session, other) == (Decimal("100"), Decimal(slots))  # nothing partial from losers
        for q, result in zip(quotes, results, strict=True):
            if isinstance(result, ConfirmationResult):
                assert quotation_status(session, q.quotation_id) == "ACCEPTED"
                assert len(orders_of(session, q.quotation_id)) == 1
            else:
                assert quotation_status(session, q.quotation_id) == "SENT"
                assert orders_of(session, q.quotation_id) == []
        for loser_error in losers:
            assert [d.field for d in loser_error.details] == [scarce.code]


# ------------------------------------------------------------------------------------------- (d)


def test_overlapping_material_sets_complete_without_deadlock(
    factory: SessionFactory, session: Session, clock: FakeClock
) -> None:
    rng = random.Random(8)
    for _ in range(ITERATIONS):
        materials = [make_material(session, on_hand="9") for _ in range(6)]
        quotes = []
        for i in range(10):
            chosen = rng.sample(materials, rng.randint(3, 5))  # random subset in random (non-id) order
            quotes.append(
                make_confirmable(
                    session,
                    clock,
                    make_user(session, f"D{i}"),
                    [(m, str(rng.randint(1, 3))) for m in chosen],
                )
            )

        results = run_parallel(factory, [confirm_call(clock, q.user_id, q.token) for q in quotes])

        for result in results:
            assert isinstance(result, (ConfirmationResult, InsufficientStockError)), repr(result)
        winners = [r for r in results if isinstance(r, ConfirmationResult)]
        assert winners  # at least the first ones fit
        ids = [m.id for m in materials]
        reserved_total = Decimal(0)
        for m in materials:
            on_hand, reserved = stock_of(session, m)
            assert 0 <= reserved <= on_hand == Decimal("9")
            reserved_total += reserved
        active = session.scalar(
            select(func.coalesce(func.sum(InventoryReservation.quantity), 0)).where(
                InventoryReservation.material_id.in_(ids), InventoryReservation.status == "ACTIVE"
            )
        )
        assert active == reserved_total
        assert inventory.find_discrepancies(session) == []
        # a loser holds nothing, a winner holds all it needed
        for q, result in zip(quotes, results, strict=True):
            held = session.scalars(
                select(InventoryReservation).join(Order).where(Order.quotation_id == q.quotation_id)
            ).all()
            assert bool(held) == isinstance(result, ConfirmationResult)


def test_opposite_lock_orders_do_deadlock_so_the_fixed_order_matters(
    factory: SessionFactory, session: Session
) -> None:
    """Control for (d): two transactions locking two material rows in OPPOSITE order do deadlock. If this
    test could not provoke a deadlock, a green (d) would prove nothing."""
    first, second = make_material(session), make_material(session)
    barrier = threading.Barrier(2)

    def lock_in_order(one: Any, two: Any) -> Callable[[Session], str]:
        def call(s: Session) -> str:
            s.execute(text("SELECT 1 FROM materials WHERE id = :id FOR UPDATE"), {"id": one.id})
            barrier.wait(timeout=30)
            s.execute(text("SELECT 1 FROM materials WHERE id = :id FOR UPDATE"), {"id": two.id})
            s.commit()
            return "ok"

        return call

    results = run_parallel(factory, [lock_in_order(first, second), lock_in_order(second, first)])
    errors = [r for r in results if isinstance(r, OperationalError)]
    assert len(errors) == 1 and "deadlock" in str(errors[0]).lower(), results
    assert results.count("ok") == 1


# ------------------------------------------------------------------------ the locks really serialize


def _slow_first_reserve(monkeypatch: pytest.MonkeyPatch, inside: threading.Event, pause: float) -> None:
    original = inventory.reserve
    calls: list[int] = []
    guard = threading.Lock()

    def slow(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        with guard:
            first = not calls
            calls.append(1)
        if first:
            inside.set()  # reservation rows written, not committed yet
            time.sleep(pause)

    monkeypatch.setattr(inventory, "reserve", slow)


def test_second_confirmation_of_the_same_quotation_waits_for_the_first(
    factory: SessionFactory, session: Session, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = make_user(session, "Waiter")
    wood = make_material(session, on_hand="10")
    q = make_confirmable(session, clock, user, [(wood, "4")])
    inside = threading.Event()
    _slow_first_reserve(monkeypatch, inside, pause=1.0)
    timings: dict[str, float] = {}

    def second(s: Session) -> ConfirmationResult:
        assert inside.wait(30)  # the first one holds the token, quotation and material locks
        started = time.monotonic()
        try:
            return confirmation.confirm(s, user_id=user.id, raw_token=q.token, now=clock())
        finally:
            timings["waited"] = time.monotonic() - started

    first_result, second_result = run_parallel(factory, [confirm_call(clock, user.id, q.token), second])

    assert isinstance(first_result, ConfirmationResult) and isinstance(second_result, ConfirmationResult)
    assert first_result.order.id == second_result.order.id
    assert timings["waited"] >= 0.5  # it blocked on the token row until the first one committed
    assert stock_of(session, wood) == (Decimal("10"), Decimal("4"))


def test_competing_quotation_waits_on_the_material_lock_then_loses(
    factory: SessionFactory, session: Session, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    wood = make_material(session, on_hand="5")
    one = make_confirmable(session, clock, make_user(session, "One"), [(wood, "5")])
    two = make_confirmable(session, clock, make_user(session, "Two"), [(wood, "5")])
    inside = threading.Event()
    _slow_first_reserve(monkeypatch, inside, pause=1.0)
    timings: dict[str, float] = {}

    def late(s: Session) -> ConfirmationResult:
        assert inside.wait(30)
        started = time.monotonic()
        try:
            return confirmation.confirm(s, user_id=two.user_id, raw_token=two.token, now=clock())
        finally:
            timings["waited"] = time.monotonic() - started

    winner, loser = run_parallel(factory, [confirm_call(clock, one.user_id, one.token), late])

    assert isinstance(winner, ConfirmationResult) and isinstance(loser, InsufficientStockError)
    assert timings["waited"] >= 0.5  # it waited for the material row, then saw the reduced stock
    assert stock_of(session, wood) == (Decimal("5"), Decimal("5"))
    assert orders_of(session, two.quotation_id) == []
