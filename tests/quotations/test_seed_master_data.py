"""Sample master data of the seed (PLACEHOLDER): materials, prices, operations, rates, parameters."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.modules.authentication import passwords
from app.modules.materials.models import Material, MaterialPrice, PricingParameter, TransportRate
from app.modules.production.domain.model import EstimateStatus
from app.modules.production.domain.planning import plan_quotation
from app.modules.production.domain.working_calendar import WorkingCalendar
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    OperationMaterial,
    ProductionOperation,
)
from app.modules.production.repository import ProductionRepository
from app.modules.users.models import User
from scripts import seed
from tests import db_utils
from tests.quotations.conftest import WEDNESDAY, product_by_code

D = Decimal


@pytest.fixture
def empty_db() -> Iterator[URL]:
    with db_utils.temporary_database("mp_seed_b5") as url:
        db_utils.alembic_upgrade(url)
        yield url


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def table_counts(session: Session) -> dict[str, int]:
    models = (
        Material,
        MaterialPrice,
        PricingParameter,
        TransportRate,
        ProductionOperation,
        OperationDependency,
        OperationComponentInput,
        OperationMaterial,
        User,
    )
    return {model.__name__: count(session, model) for model in models}


def test_sample_master_data_content(empty_db: URL, settings: Settings) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        materials = {m.code: m for m in session.scalars(select(Material))}
        assert {
            code: (m.unit, m.on_hand_quantity, m.reserved_quantity, m.procurement_lead_time_days)
            for code, m in materials.items()
        } == {
            "WOOD_TABLE": ("kg", D("100"), D("0"), D("3")),
            "WOOD_CHAIR": ("kg", D("0"), D("0"), D("2")),
            "FASTENERS": ("unit", D("500"), D("0"), D("1")),
        }
        prices = {
            session.get(Material, p.material_id).code: (p.unit_price, p.currency)  # type: ignore[union-attr]
            for p in session.scalars(select(MaterialPrice))
        }
        assert prices == {
            "WOOD_TABLE": (D("2.5"), "USD"),
            "WOOD_CHAIR": (D("3"), "USD"),
            "FASTENERS": (D("0.1"), "USD"),
        }
        assert {p.key: p.value for p in session.scalars(select(PricingParameter))} == {
            "labor_rate_per_day.FABRICATION": D("20"),
            "labor_rate_per_day.ASSEMBLY": D("20"),
            "labor_rate_per_day.PACKAGING": D("10"),
            "overhead_percent": D("0"),
            "margin_percent": D("0"),
            "tax_percent": D("0"),
        }
        rate = session.scalars(select(TransportRate)).one()  # a country default only
        assert (rate.country_code, rate.region_code, rate.duration_days, rate.price, rate.currency) == (
            "CO",
            None,
            D("3"),
            D("15.00"),
            "USD",
        )

        operations = list(session.scalars(select(ProductionOperation)))
        by_name = {op.name: op for op in operations}
        # 5 for the table and chair example (INTERIOR_STUDY), 3 for each of the 11 other sellable products.
        assert len(operations) == 38
        t1, c1 = by_name["T1 Table fabrication"], by_name["C1 Chair fabrication"]
        assert (t1.operation_type, t1.duration_days) == ("FABRICATION", D("5"))
        assert (c1.operation_type, c1.duration_days) == ("FABRICATION", D("3"))
        assert by_name["F1 Final assembly"].duration_days == D("1")
        f3 = by_name["F3 Transportation"]
        assert (f3.duration_source, f3.duration_days) == ("TRANSPORT_RATE", None)
        # The components own their operations.
        assert t1.product_id == product_by_code(session, "TABLE").id
        assert c1.product_id == product_by_code(session, "CHAIR").id
        assert by_name["F1 Final assembly"].product_id == product_by_code(session, "INTERIOR_STUDY").id
        formulas = {
            (op.name, session.get(Material, link.material_id).code): link.quantity_formula  # type: ignore[union-attr]
            for op in session.scalars(select(ProductionOperation))
            for link in session.scalars(
                select(OperationMaterial).where(OperationMaterial.operation_id == op.id)
            )
        }
        assert formulas == {
            ("T1 Table fabrication", "WOOD_TABLE"): "p.table_width * 0.01",
            ("C1 Chair fabrication", "WOOD_CHAIR"): "4",
            ("F1 Final assembly", "FASTENERS"): "16",
        }
        assert count(session, OperationComponentInput) == 2  # table and chair into F1
        # INTERIOR_STUDY (F1>F2, F2>F3) plus 2 dependencies for each of the 11 other sellable products.
        assert count(session, OperationDependency) == 24
    engine.dispose()


def test_everything_is_labeled_placeholder(empty_db: URL, settings: Settings) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        assert all(
            "PLACEHOLDER" in m.name and "PLACEHOLDER" in (m.description or "")
            for m in session.scalars(select(Material))
        )
        assert all("PLACEHOLDER" in (p.note or "") for p in session.scalars(select(MaterialPrice)))
        assert all("PLACEHOLDER" in (p.description or "") for p in session.scalars(select(PricingParameter)))
        system = session.scalars(select(User)).one()
        assert "PLACEHOLDER" in system.name
    engine.dispose()


def test_seed_is_idempotent_and_never_overwrites_stock_or_rates(empty_db: URL, settings: Settings) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        first = table_counts(session)
        ids = {op.id for op in session.scalars(select(ProductionOperation))}
    with Session(engine) as session:
        # The admin changes stock, a price and the rate. A re-run must leave them alone.
        session.execute(update(Material).where(Material.code == "WOOD_TABLE").values(on_hand_quantity=D("7")))
        session.execute(update(TransportRate).values(duration_days=D("9")))
        session.execute(
            update(PricingParameter).where(PricingParameter.key == "margin_percent").values(value=D("12.5"))
        )
        session.commit()
    with Session(engine) as session:
        seed.run(session, settings)
        assert table_counts(session) == first
        assert {op.id for op in session.scalars(select(ProductionOperation))} == ids
        assert session.scalars(
            select(Material.on_hand_quantity).where(Material.code == "WOOD_TABLE")
        ).one() == D("7")
        assert session.scalars(select(TransportRate.duration_days)).one() == D("9")
        assert session.scalars(
            select(PricingParameter.value).where(PricingParameter.key == "margin_percent")
        ).one() == D("12.5")
    engine.dispose()


def test_without_an_admin_a_system_user_authors_prices(empty_db: URL, settings: Settings) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        system = session.scalars(select(User)).one()
        assert (system.email, system.is_active) == ("system@marketplace.invalid", False)
        assert not passwords.verify_password(system.password_hash, "anything-at-all-1234")
        assert not passwords.verify_password(system.password_hash, system.password_hash)
        authors = {p.created_by for p in session.scalars(select(MaterialPrice))} | {
            p.created_by for p in session.scalars(select(PricingParameter))
        }
        assert authors == {system.id}
    engine.dispose()


def test_an_existing_admin_is_the_author_and_no_system_user_is_created(
    empty_db: URL, settings: Settings
) -> None:
    configured = settings.model_copy(
        update={
            "SEED_ADMIN_EMAIL": "admin@example.invalid",
            "SEED_ADMIN_PASSWORD": _secret("a-long-seed-password"),
        }
    )
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, configured)
        seed.run(session, configured)
        admin = session.scalars(select(User)).one()
        assert admin.role == "ADMIN"
        assert {p.created_by for p in session.scalars(select(MaterialPrice))} == {admin.id}
    engine.dispose()


def _secret(value: str) -> object:
    from pydantic import SecretStr

    return SecretStr(value)


@pytest.mark.parametrize("env", ["staging", "production"])
def test_master_data_is_not_seeded_outside_development_and_test(
    empty_db: URL, settings: Settings, env: str
) -> None:
    configured = settings.model_copy(update={"APP_ENV": env})
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, configured)
        assert all(value == 0 for value in table_counts(session).values())
    engine.dispose()


def test_seed_data_passes_the_validator_and_plans_for_every_sellable_product(
    empty_db: URL, settings: Settings
) -> None:
    """Seed data goes through the same V1 to V8 checks as admin edits (plan_quotation runs them)."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        repository = ProductionRepository(session)
        for code, params, expected_total in (
            ("INTERIOR_STUDY", {"table_width": D("1200")}, D("10")),
            ("EXTERIOR_STUDY", {}, D("5")),
            ("MUSIC_BOX", {}, D("5")),
            ("DRONE_CHASSIS", {}, D("5")),
        ):
            product = product_by_code(session, code)
            catalog = repository.load_catalog(product.id)
            plan = plan_quotation(
                catalog,
                str(product.id),
                params,
                repository.load_materials_for(catalog),
                WorkingCalendar(),
                WEDNESDAY.date(),
                transport_duration_days=D("3"),
            )
            assert plan.estimate_status is EstimateStatus.AVAILABLE, code
            assert plan.schedule.total_days == expected_total, code
    engine.dispose()


def test_effective_from_of_the_seed_is_in_the_past() -> None:
    assert datetime(2001, 1, 1, tzinfo=UTC) > seed.SEED_EFFECTIVE_FROM
