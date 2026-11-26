"""Inventory adjustment (floor, lock behaviour, audit) and the stock reconciliation report."""

from __future__ import annotations

import threading
import time
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.modules.inventory import admin_service
from app.modules.inventory import service as inventory
from app.modules.materials.models import Material
from app.modules.orders import confirmation
from app.modules.orders.errors import InsufficientStockError
from app.modules.users.models import User
from tests.orders.conftest import make_confirmable, make_material, reserve_existing, stock_of

from .conftest import ADMIN, FakeClock, SessionFactory, audit_count, audit_rows


def _adjust(
    client: TestClient, headers: dict[str, str], material_id: Any, quantity: Any, reason: str = "stock count"
) -> Any:
    return client.patch(
        f"{ADMIN}/inventory/{material_id}",
        json={"new_on_hand_quantity": quantity, "reason": reason},
        headers=headers,
    )


def test_adjust_success_with_audit_before_and_after(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock, admin_user: User
) -> None:
    material = make_material(session, on_hand="10", reserved="0", code="ADJ-1")
    response = _adjust(client, admin_headers, material.id, "25.5", "Delivery received")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "material_id": str(material.id),
        "code": "ADJ-1",
        "on_hand_quantity": "25.5",
        "reserved_quantity": "0",
        "available_quantity": "25.5",
    }
    assert stock_of(session, material) == (Decimal("25.5"), Decimal("0"))
    rows = audit_rows(session, "INVENTORY", material.id)
    assert len(rows) == 1
    assert rows[0].action == "STOCK_ADJUSTED"
    assert rows[0].actor_user_id == admin_user.id
    assert rows[0].created_at == clock()
    assert rows[0].before_value == {"on_hand_quantity": "10", "reserved_quantity": "0"}
    assert rows[0].after_value == {
        "on_hand_quantity": "25.5",
        "reserved_quantity": "0",
        "reason": "Delivery received",
    }


def test_adjust_below_reserved_is_409_and_changes_nothing(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    material = make_material(session, on_hand="10")
    reserve_existing(session, clock, material, "6")
    assert stock_of(session, material) == (Decimal("10"), Decimal("6"))
    count = audit_count(session)

    below = _adjust(client, admin_headers, material.id, "5.9999")
    assert below.status_code == 409
    assert below.json()["error"]["code"] == "STOCK_BELOW_RESERVED"
    assert below.json()["error"]["details"][0]["field"] == "new_on_hand_quantity"
    assert stock_of(session, material) == (Decimal("10"), Decimal("6"))
    assert audit_count(session) == count  # a refused change is not audited as a change

    equal = _adjust(client, admin_headers, material.id, "6")  # exactly the reserved quantity is allowed
    assert equal.status_code == 200
    assert equal.json()["available_quantity"] == "0"
    assert stock_of(session, material) == (Decimal("6"), Decimal("6"))


def test_adjust_validation(client: TestClient, admin_headers: dict[str, str], session: Session) -> None:
    material = make_material(session, on_hand="10")
    assert (
        _adjust(client, admin_headers, material.id, "5", reason="ab").status_code == 422
    )  # min 3 characters
    assert _adjust(client, admin_headers, material.id, "5", reason="   ").status_code == 422
    assert _adjust(client, admin_headers, material.id, "-1").status_code == 422
    assert _adjust(client, admin_headers, material.id, "abc").status_code == 422
    assert _adjust(client, admin_headers, material.id, "1.00001").status_code == 422
    missing_reason = client.patch(
        f"{ADMIN}/inventory/{material.id}", json={"new_on_hand_quantity": "5"}, headers=admin_headers
    )
    assert missing_reason.status_code == 422
    unknown = _adjust(client, admin_headers, "00000000-0000-0000-0000-000000000001", "5")
    assert unknown.status_code == 404
    assert stock_of(session, material) == (Decimal("10"), Decimal("0"))


def test_adjust_waits_for_a_row_lock_held_by_a_confirmation(
    factory: SessionFactory, session: Session, admin_user: User
) -> None:
    """The adjustment takes the material row ``FOR UPDATE``: with the row locked by another transaction it
    waits, then sees the committed ``reserved_quantity`` and refuses a value below it."""
    material = make_material(session, on_hand="10")
    holder = factory()
    holder.execute(select(Material).where(Material.id == material.id).with_for_update())
    outcome: list[Any] = []
    started = threading.Event()

    def adjust() -> None:
        with factory() as other:
            started.set()
            try:
                outcome.append(
                    admin_service.adjust_on_hand(
                        other,
                        admin_user,
                        material.id,
                        admin_service.InventoryAdjust(new_on_hand_quantity=Decimal("4"), reason="count"),
                        FakeClock()(),
                    )
                )
            except BaseException as exc:
                outcome.append(exc)

    thread = threading.Thread(target=adjust)
    thread.start()
    assert started.wait(10)
    time.sleep(0.7)
    assert outcome == []  # still waiting for the lock
    holder.execute(text("UPDATE materials SET reserved_quantity = 7 WHERE id = :id"), {"id": material.id})
    holder.commit()
    thread.join(30)
    assert not thread.is_alive()
    assert isinstance(outcome[0], admin_service.StockBelowReservedError)  # saw reserved = 7
    holder.close()
    assert stock_of(session, material)[0] == Decimal("10")


def test_concurrent_confirmation_and_admin_adjustment_never_leave_on_hand_below_reserved(
    factory: SessionFactory, session: Session, clock: FakeClock, admin_user: User
) -> None:
    """20 rounds: a confirmation needing 8 of 10 races an adjustment to 5. Either order is consistent: the
    confirmation first (reserved 8, the adjustment is refused) or the adjustment first (the confirmation is
    refused for stock). Never both succeed, and ``on_hand >= reserved`` always holds."""
    from tests.quotations.conftest import make_user

    buyer = make_user(session, "Racer")
    adjusted_first = 0
    confirmed_first = 0
    for _ in range(20):
        material = make_material(session, on_hand="10")
        quotation = make_confirmable(session, clock, buyer, [(material, "8")])
        barrier = threading.Barrier(2)
        results: list[Any] = [None, None]

        def confirm(
            index: int = 0,
            quotation: Any = quotation,
            barrier: threading.Barrier = barrier,
            results: list[Any] = results,
        ) -> None:
            with factory() as s:
                barrier.wait(20)
                try:
                    results[index] = confirmation.confirm(
                        s, user_id=buyer.id, raw_token=quotation.token, now=clock()
                    )
                except BaseException as exc:
                    results[index] = exc

        def adjust(
            index: int = 1,
            material: Material = material,
            barrier: threading.Barrier = barrier,
            results: list[Any] = results,
        ) -> None:
            with factory() as s:
                barrier.wait(20)
                try:
                    results[index] = admin_service.adjust_on_hand(
                        s,
                        admin_user,
                        material.id,
                        admin_service.InventoryAdjust(new_on_hand_quantity=Decimal("5"), reason="recount"),
                        clock(),
                    )
                except BaseException as exc:
                    results[index] = exc

        threads = [threading.Thread(target=fn) for fn in (confirm, adjust)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
            assert not t.is_alive()

        on_hand, reserved = stock_of(session, material)
        assert on_hand >= reserved
        confirm_result, adjust_result = results
        if isinstance(adjust_result, admin_service.StockBelowReservedError):
            assert not isinstance(confirm_result, BaseException), confirm_result
            assert (on_hand, reserved) == (Decimal("10"), Decimal("8"))
            confirmed_first += 1
        else:
            assert not isinstance(adjust_result, BaseException), adjust_result
            assert isinstance(confirm_result, InsufficientStockError), confirm_result
            assert (on_hand, reserved) == (Decimal("5"), Decimal("0"))
            adjusted_first += 1
    assert adjusted_first + confirmed_first == 20
    with factory() as check:
        assert inventory.find_discrepancies(check) == []


# ------------------------------------------------------------------------------ reconciliation
def test_reconciliation_report_ok_then_detects_a_discrepancy(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    clean = client.get(f"{ADMIN}/reports/stock-reconciliation", headers=admin_headers)
    assert clean.status_code == 200
    assert clean.json()["ok"] is True
    assert clean.json()["discrepancies"] == []

    material = make_material(session, on_hand="10", code="RECON-1")
    reserve_existing(session, clock, material, "4")
    assert client.get(f"{ADMIN}/reports/stock-reconciliation", headers=admin_headers).json()["ok"] is True

    # An artificially introduced discrepancy: the counter changes without a reservation row.
    session.execute(text("UPDATE materials SET reserved_quantity = 5 WHERE id = :id"), {"id": material.id})
    session.commit()
    broken = client.get(f"{ADMIN}/reports/stock-reconciliation", headers=admin_headers).json()
    assert broken["ok"] is False
    assert broken["discrepancies"] == [
        {
            "material_id": str(material.id),
            "code": "RECON-1",
            "reserved_quantity": "5",
            "active_reservations_quantity": "4",
        }
    ]
    # Repair it again so the shared fixtures of the package stay consistent.
    session.execute(text("UPDATE materials SET reserved_quantity = 4 WHERE id = :id"), {"id": material.id})
    session.commit()
    assert client.get(f"{ADMIN}/reports/stock-reconciliation", headers=admin_headers).json()["ok"] is True
