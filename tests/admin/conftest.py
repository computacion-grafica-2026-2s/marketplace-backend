"""Fixtures of the admin API tests: a seeded database per test, an API client, an admin and a customer."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.modules.materials.models import AdminAuditLog, Material
from app.modules.products.models import Product
from app.modules.users.models import User

# The CAD fixtures build the whole chain (template database, clock, API client, quotation worker).
from tests.cad.conftest import (  # noqa: F401
    build_client as build_client,
)
from tests.cad.conftest import (  # noqa: F401
    cad_settings,
    client,
    pdf_dir,
    worker,
    worker_headers,
)
from tests.cad.conftest import (
    user_headers as user_headers,
)
from tests.quotations.conftest import (  # noqa: F401
    DESTINATION,
    clock,
    db_url,
    engine,
    factory,
    make_user,
    session,
    template_db_url,
)
from tests.quotations.conftest import (
    FakeClock as FakeClock,
)

SessionFactory = sessionmaker[Session]
BASE = "/api/v1"
ADMIN = f"{BASE}/admin"


@pytest.fixture
def admin_user(session: Session) -> User:
    user = make_user(session, "Admin")
    user.role = "ADMIN"
    session.commit()
    return user


@pytest.fixture
def customer(session: Session) -> User:
    return make_user(session, "Buyer")


@pytest.fixture
def admin_headers(cad_settings: Settings, admin_user: User) -> dict[str, str]:
    return user_headers(cad_settings, admin_user)


@pytest.fixture
def customer_headers(cad_settings: Settings, customer: User) -> dict[str, str]:
    return user_headers(cad_settings, customer)


# ------------------------------------------------------------------------------------- helpers
def audit_rows(session: Session, entity_type: str, entity_id: Any = None) -> list[AdminAuditLog]:
    """Committed audit rows of an entity type (oldest first)."""
    session.rollback()
    statement = select(AdminAuditLog).where(AdminAuditLog.entity_type == entity_type)
    if entity_id is not None:
        statement = statement.where(AdminAuditLog.entity_id == str(entity_id))
    return list(session.scalars(statement.order_by(AdminAuditLog.created_at, AdminAuditLog.id)))


def audit_count(session: Session) -> int:
    session.rollback()
    return len(list(session.scalars(select(AdminAuditLog.id))))


def material_by_code(session: Session, code: str) -> Material:
    session.rollback()
    session.expire_all()
    return session.scalars(select(Material).where(Material.code == code)).one()


def product_id(session: Session, code: str) -> uuid.UUID:
    return session.scalars(select(Product.id).where(Product.code == code)).one()


def fresh_code(prefix: str = "M") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def new_material(client: TestClient, headers: dict[str, str], **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"code": fresh_code(), "name": "Test material", "unit": "kg"}
    body.update(overrides)
    response = client.post(f"{ADMIN}/materials", json=body, headers=headers)
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result
