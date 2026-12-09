"""Fixtures for the quotation workflow tests: a seeded template database cloned for every test."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.modules.materials.models import Material, MaterialPrice, PricingParameter, TransportRate
from app.modules.production.domain.formula import enum_flags
from app.modules.products.models import Product, ProductParameter
from app.modules.quotations.models import Quotation
from app.modules.quotations.schemas import QuotationCreate
from app.modules.quotations.service import create_quotation
from app.modules.users.models import User
from scripts import seed
from tests import db_utils, legacy_interior

# 2026-11-25 is a Wednesday: ten working days later is Tuesday 2026-12-08.
WEDNESDAY = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)


@dataclass
class FakeClock:
    """A settable clock. Tests move time with ``advance`` and never sleep."""

    now: datetime = WEDNESDAY

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture(scope="session")
def template_db_url() -> Iterator[URL]:
    """Migrated database with the PLACEHOLDER reference and sample data. Never used directly."""
    with db_utils.temporary_database("mp_b5_template") as url:
        db_utils.alembic_upgrade(url)
        engine = create_engine(url)
        with Session(engine) as session:
            seed.seed_reference_data(session)
            session.flush()
            seed.seed_sample_data(session, _seed_settings())
            legacy_interior.install(session)  # the table and chair example, test-only (see its module)
            session.commit()
        engine.dispose()  # a template database must have no open connections
        yield url


def _seed_settings() -> Settings:
    import os

    env = {
        "APP_ENV": "test",
        "APP_SECRET_KEY": "test-secret-not-for-production-use-only",
        "APP_BASE_URL": "http://localhost:3000",
        "CORS_ALLOWED_ORIGINS": "http://localhost:3000",
        "DATABASE_URL": "postgresql+psycopg://user:pw@127.0.0.1:1/none",
        "EMAIL_HOST": "localhost",
        "EMAIL_PORT": "1025",
        "EMAIL_FROM": "quotations@example.invalid",
        "CAD_WORKER_API_KEY": "test-worker-key",
    }
    previous = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        return Settings(_env_file=None)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture
def db_url(template_db_url: URL) -> Iterator[URL]:
    with db_utils.temporary_database("mp_b5", template_db_url) as url:
        yield url


@pytest.fixture
def engine(db_url: URL) -> Iterator[Engine]:
    engine = create_engine(db_url, pool_size=10, max_overflow=10)
    yield engine
    engine.dispose()


@pytest.fixture
def factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def session(factory: sessionmaker[Session]) -> Iterator[Session]:
    with factory() as s:
        yield s


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


# ------------------------------------------------------------------------------------- helpers


def make_user(session: Session, name: str = "Customer") -> User:
    user = User(name=name, email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@example.com", password_hash="x")
    session.add(user)
    session.commit()
    return user


def product_by_code(session: Session, code: str) -> Product:
    return session.scalars(select(Product).where(Product.code == code)).one()


DESTINATION: dict[str, Any] = {
    "country_code": "CO",
    "city": "Bogota",
    "postal_code": "110111",
    "address_line": "Calle 1 # 2-3",
}


def create_request(session: Session, code: str = "INTERIOR_STUDY", **overrides: Any) -> QuotationCreate:
    body: dict[str, Any] = {
        "product_id": str(product_by_code(session, code).id),
        "configuration": {"table_width": 1200, "wood_finish": "oak"} if code == "INTERIOR_STUDY" else {},
        "destination": dict(DESTINATION),
    }
    body.update(overrides)
    return QuotationCreate.model_validate(body)


def new_quotation(
    session: Session,
    settings: Settings,
    clock: FakeClock,
    user: User | None = None,
    *,
    code: str = "INTERIOR_STUDY",
    **overrides: Any,
) -> Quotation:
    owner = user or make_user(session)
    return create_quotation(
        session,
        user=owner,
        request=create_request(session, code, **overrides),
        settings=settings,
        now=clock(),
    )


def set_stock(session: Session, code: str, on_hand: str, reserved: str = "0") -> None:
    session.execute(
        update(Material)
        .where(Material.code == code)
        .values(on_hand_quantity=on_hand, reserved_quantity=reserved)
    )
    session.commit()


def set_parameter(session: Session, key: str, value: str) -> None:
    session.execute(update(PricingParameter).where(PricingParameter.key == key).values(value=value))
    session.commit()


def set_price(session: Session, code: str, price: str, effective_from: datetime | None = None) -> None:
    """Change the price of a material: updates the seeded row, or adds a newer one."""
    material_id = session.scalars(select(Material.id).where(Material.code == code)).one()
    if effective_from is None:
        session.execute(
            update(MaterialPrice).where(MaterialPrice.material_id == material_id).values(unit_price=price)
        )
    else:
        author = session.scalars(select(User.id).limit(1)).one()
        session.add(
            MaterialPrice(
                material_id=material_id,
                unit_price=price,
                currency="USD",
                effective_from=effective_from,
                created_by=author,
            )
        )
    session.commit()


def stock_snapshot(session: Session) -> list[tuple[str, Any, Any]]:
    session.rollback()  # see committed data
    rows = session.execute(
        select(Material.code, Material.on_hand_quantity, Material.reserved_quantity).order_by(Material.code)
    )
    return [tuple(row) for row in rows]  # type: ignore[misc]


def option_flags(session: Session, code: str, **chosen: str) -> dict[str, Decimal | bool]:
    """The formula booleans of a product's ENUM options (``p.<parameter>_<option>``).

    ``chosen`` maps parameter names to option values; the rest take their default. Only ENUMs appear.
    """
    product = product_by_code(session, code)
    rows = session.scalars(select(ProductParameter).where(ProductParameter.product_id == product.id))
    flags: dict[str, Decimal | bool] = {}
    for row in rows:
        if row.data_type == "ENUM":
            options = [option["value"] for option in row.options or []]
            flags.update(enum_flags(row.name, options, chosen.get(row.name, row.default_value)))
    return flags


def remove_transport(session: Session, country: str = "CO") -> None:
    session.query(TransportRate).filter(TransportRate.country_code == country).delete()
    session.commit()
