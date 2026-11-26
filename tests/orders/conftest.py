"""Fixtures and helpers of the order and confirmation tests.

Most tests build a confirmable quotation directly (a SENT quotation, snapshot material rows with chosen
quantities and a live token), so stock numbers are exact. The end-to-end test drives the real chain instead.

An autouse fixture runs the stock reconciliation after EVERY test: ``reserved_quantity`` of each material must
equal the sum of its ACTIVE reservations.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.modules.inventory import service as inventory
from app.modules.materials.models import Material
from app.modules.orders.models import ConfirmationToken, Order
from app.modules.orders.tokens import revoke_and_issue
from app.modules.products.models import Product
from app.modules.quotations.models import Quotation, QuotationMaterial
from app.modules.users.models import User

# The CAD fixtures build the whole chain (template database, clock, API client, quotation worker).
from tests.cad.conftest import (  # noqa: F401
    build_client,
    cad_settings,
    client,
    pdf_dir,
    user_headers,
    worker,
    worker_headers,
)
from tests.quotations.conftest import (  # noqa: F401
    DESTINATION,
    FakeClock,
    clock,
    db_url,
    engine,
    factory,
    make_user,
    session,
    template_db_url,
)

SessionFactory = sessionmaker[Session]
BASE = "/api/v1"


@pytest.fixture(autouse=True)
def reconciliation_holds(factory: SessionFactory) -> Iterator[None]:
    """After every test: ``reserved_quantity`` equals the sum of the ACTIVE reservations (all materials)."""
    yield
    with factory() as check:
        assert inventory.find_discrepancies(check) == []


@dataclass
class Confirmable:
    quotation_id: uuid.UUID
    token: str
    user_id: uuid.UUID
    material_ids: list[uuid.UUID]


def make_material(
    session: Session, on_hand: str = "10", reserved: str = "0", code: str | None = None
) -> Material:
    material = Material(
        code=code or f"T-{uuid.uuid4().hex[:10].upper()}",
        name="Test material",
        unit="PCS",
        on_hand_quantity=Decimal(on_hand),
        reserved_quantity=Decimal(reserved),
    )
    session.add(material)
    session.commit()
    return material


def make_confirmable(
    session: Session,
    clock: FakeClock,
    user: User,
    needs: Sequence[tuple[Material, str]],
    *,
    status: str = "SENT",
    validity_days: int = 7,
    with_token: bool = True,
) -> Confirmable:
    """A quotation in ``status`` with snapshot rows for ``needs`` (material, quantity) and a live token."""
    now = clock()
    product_id = session.scalars(select(Product.id).where(Product.code == "INTERIOR_STUDY")).one()
    quotation = Quotation(
        id=uuid.uuid4(),
        user_id=user.id,
        product_id=product_id,
        status=status,
        configuration={"table_width": 1200, "wood_finish": "oak"},
        destination=dict(DESTINATION),
        destination_country_code="CO",
        estimate_status="AVAILABLE",
        estimated_delivery_date=(now + timedelta(days=20)).date(),
        total_price=Decimal("123.45"),
        currency="USD",
        validity_days=validity_days,
        created_at=now,
        expires_at=now + timedelta(days=validity_days),
    )
    session.add(quotation)
    session.flush()
    for material, quantity in needs:
        session.add(
            QuotationMaterial(
                quotation_id=quotation.id,
                material_id=material.id,
                material_code=material.code,
                material_name=material.name,
                unit=material.unit,
                required_quantity=Decimal(quantity),
                stock_available_quantity=material.on_hand_quantity,
                planned_stock_quantity=Decimal(quantity),
                missing_quantity=Decimal(0),
                unit_price=Decimal(1),
                subtotal=Decimal(quantity),
            )
        )
    token = ""
    if with_token:
        token = revoke_and_issue(session, quotation.id, quotation.expires_at, now)
    session.commit()
    return Confirmable(quotation.id, token, user.id, [m.id for m, _ in needs])


def reserve_existing(session: Session, clock: FakeClock, material: Material, quantity: str) -> Order:
    """Stock already reserved by an earlier order of somebody else (order, reservation row and counter)."""
    other = make_user(session, "Earlier")
    q = make_confirmable(session, clock, other, [(material, quantity)], status="ACCEPTED", with_token=False)
    order = Order(quotation_id=q.quotation_id, user_id=other.id, status="CONFIRMED", confirmed_at=clock())
    session.add(order)
    session.flush()
    inventory.reserve(session, order.id, [inventory.Requirement(material.id, Decimal(quantity))], clock())
    session.commit()
    return order


def confirm_url(token: str) -> str:
    return f"{BASE}/confirmations/{token}"


def stock_of(session: Session, material: Material | uuid.UUID) -> tuple[Decimal, Decimal]:
    """``(on_hand, reserved)`` read fresh from the database."""
    session.rollback()
    material_id = material if isinstance(material, uuid.UUID) else material.id
    row = session.execute(
        select(Material.on_hand_quantity, Material.reserved_quantity).where(Material.id == material_id)
    ).one()
    return row.on_hand_quantity, row.reserved_quantity


def orders_of(session: Session, quotation_id: uuid.UUID) -> list[Order]:
    session.rollback()
    return list(session.scalars(select(Order).where(Order.quotation_id == quotation_id)))


def quotation_status(session: Session, quotation_id: uuid.UUID) -> str:
    session.rollback()
    return str(session.scalars(select(Quotation.status).where(Quotation.id == quotation_id)).one())


def token_row(session: Session, quotation_id: uuid.UUID) -> ConfirmationToken:
    session.rollback()
    session.expire_all()
    return session.scalars(
        select(ConfirmationToken)
        .where(ConfirmationToken.quotation_id == quotation_id)
        .order_by(ConfirmationToken.created_at.desc())
    ).first() or pytest.fail("no token")


TABLES = (
    "quotations",
    "quotation_materials",
    "confirmation_tokens",
    "materials",
    "orders",
    "inventory_reservations",
    "jobs",
)


def database_state(session: Session) -> dict[str, list[Any]]:
    """Every row of the tables a confirmation may touch (``updated_at`` included), to compare."""
    session.rollback()
    return {
        table: [tuple(row) for row in session.execute(text(f"SELECT * FROM {table} ORDER BY id"))]
        for table in TABLES
    }


def post_confirm(client: TestClient, token: str, headers: dict[str, str]) -> Any:
    return client.post(confirm_url(token), headers=headers)


@pytest.fixture
def owner(session: Session) -> User:
    return make_user(session, "Owner")


@pytest.fixture
def owner_headers(cad_settings: Settings, owner: User) -> dict[str, str]:
    return user_headers(cad_settings, owner)


@pytest.fixture
def admin_user(session: Session) -> User:
    user = make_user(session, "Boss")
    user.role = "ADMIN"
    session.commit()
    return user
