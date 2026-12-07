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
            "WOOD_BOARD": ("m2", D("20"), D("0"), D("4")),
            "VARNISH": ("l", D("10"), D("0"), D("2")),
            "TREATED_TIMBER": ("m", D("120"), D("0"), D("5")),
            "ROOF_PANEL": ("m2", D("15"), D("0"), D("6")),
            "ANCHOR": ("unit", D("40"), D("0"), D("2")),
            "FINE_WOOD": ("kg", D("5"), D("0"), D("3")),
            "MUSIC_MECHANISM": ("unit", D("10"), D("0"), D("7")),
            "FRAME_PLATE": ("m2", D("2"), D("0"), D("5")),
            "DRONE_HARDWARE": ("unit", D("400"), D("0"), D("2")),
        }
        prices = {
            session.get(Material, p.material_id).code: (p.unit_price, p.currency)  # type: ignore[union-attr]
            for p in session.scalars(select(MaterialPrice))
        }
        assert prices == {spec.code: (spec.unit_price, "USD") for spec in seed.MATERIALS}
        assert prices["WOOD_TABLE"] == (D("2.5"), "USD") and prices["FASTENERS"] == (D("0.1"), "USD")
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
        # 5 for the table and chair example (INTERIOR_STUDY), then per category: 5 for each other interior
        # product, 6 per exterior product, 7 per music box and 6 per drone chassis.
        assert len(operations) == 5 + 2 * 5 + 3 * 6 + 3 * 7 + 3 * 6
        assert not any("PLACEHOLDER)" in op.name for op in operations)  # the old generic chain is gone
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
        assert formulas[("T1 Table fabrication", "WOOD_TABLE")] == "p.table_width * 0.01"
        assert formulas[("C1 Chair fabrication", "WOOD_CHAIR")] == "4"
        assert formulas[("F1 Final assembly", "FASTENERS")] == "16"
        assert (
            formulas[("Corte CNC de placas", "FRAME_PLATE")] == "0.04 + p.arm_count * p.arm_length * 0.00006"
        )
        assert formulas[("Corte y fresado de la caja", "FINE_WOOD")] == "p.box_width * 0.01"
        conditions = {op.name: op.condition_expr for op in operations if op.condition_expr is not None}
        assert conditions == {
            "Grabado láser": "p.engraving",
            "Refuerzo de brazos largos": "p.arm_length > 300",
            "Prueba de balance multirrotor": "p.arm_count >= 6",
        }
        assert count(session, OperationComponentInput) == 2  # table and chair into F1
        # INTERIOR_STUDY (F1>F2, F2>F3), 4 per other interior product, 5 per exterior product, 6 per music
        # box and 5 per drone chassis.
        assert count(session, OperationDependency) == 2 + 2 * 4 + 3 * 5 + 3 * 6 + 3 * 5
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
        cases: tuple[tuple[str, dict[str, Decimal | bool], Decimal], ...] = (
            ("INTERIOR_STUDY", {"table_width": D("1200")}, D("10")),
            # cut 1 + varnish 1 + assembly 1 + packaging 1 + transport 3
            ("INTERIOR_COMPACT", {"table_width": D("900")}, D("7")),
            ("INTERIOR_WIDE", {"table_width": D("1600")}, D("8")),
            # max(cut 2 + treatment 2, roof 2) + assembly 2 + packaging 1 + transport 3
            ("EXTERIOR_STUDY", {"wall_length": D("3000")}, D("10")),
            ("EXTERIOR_PERGOLA", {"wall_length": D("4000")}, D("10")),
            ("EXTERIOR_GAZEBO", {"wall_length": D("5000")}, D("12")),
            # max(cut 1 + [engraving 1] + lacquer 1, mechanism 1) + mounting 1 + packaging 1 + transport 3
            ("MUSIC_BOX_SMALL", {"box_width": D("90"), "engraving": False}, D("7")),
            ("MUSIC_BOX", {"box_width": D("120"), "engraving": False}, D("7")),
            ("MUSIC_BOX", {"box_width": D("120"), "engraving": True}, D("8")),
            ("MUSIC_BOX_LARGE", {"box_width": D("180"), "engraving": True}, D("8")),
            # cut + [reinforcement if arm > 300] + assembly 1 + [balance if arms >= 6] + packaging 1
            # + transport 3
            ("DRONE_CHASSIS", {"arm_length": D("250"), "arm_count": D("4")}, D("6")),
            ("DRONE_CHASSIS", {"arm_length": D("320"), "arm_count": D("6")}, D("8")),
            ("DRONE_CHASSIS_LIGHT", {"arm_length": D("180"), "arm_count": D("4")}, D("6")),
            ("DRONE_CHASSIS_HEAVY", {"arm_length": D("350"), "arm_count": D("6")}, D("9")),
        )
        for code, params, expected_total in cases:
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
            assert plan.schedule.total_days == expected_total, (code, params)
        planned = {op.product_code for op in seed.OPERATIONS}
        sellable = {spec.code for spec in seed.CATALOG if spec.product_type == "SELLABLE"}
        assert sellable <= planned  # every sellable product has a procedure
    engine.dispose()


def test_a_configuration_that_needs_more_material_than_in_stock_adds_procurement_time(
    empty_db: URL, settings: Settings
) -> None:
    """Wider desks need more board: when stock runs short the lead time (4 days) goes on the critical path."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        session.execute(update(Material).where(Material.code == "WOOD_BOARD").values(on_hand_quantity=D("2")))
        repository = ProductionRepository(session)
        product = product_by_code(session, "INTERIOR_WIDE")
        catalog = repository.load_catalog(product.id)
        totals = {}
        for width in (D("1000"), D("2000")):  # 1.5 m2 fits the 2 m2 in stock, 3 m2 does not
            plan = plan_quotation(
                catalog,
                str(product.id),
                {"table_width": width},
                repository.load_materials_for(catalog),
                WorkingCalendar(),
                WEDNESDAY.date(),
                transport_duration_days=D("3"),
            )
            totals[width] = plan.schedule.total_days
        assert totals == {D("1000"): D("8"), D("2000"): D("12")}
    engine.dispose()


def test_reseeding_a_database_with_the_old_generic_chain_replaces_it(
    empty_db: URL, settings: Settings
) -> None:
    """Databases seeded before the procedures existed have "Assembly (PLACEHOLDER)" and friends."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        product = product_by_code(session, "MUSIC_BOX")
        old = [
            ProductionOperation(product_id=product.id, name=name, operation_type=kind, duration_days=D("1"))
            for name, kind in (
                ("Assembly (PLACEHOLDER)", "ASSEMBLY"),
                ("Packaging (PLACEHOLDER)", "PACKAGING"),
            )
        ]
        session.add_all(old)
        session.flush()
        session.add(OperationDependency(predecessor_operation_id=old[0].id, successor_operation_id=old[1].id))
        session.commit()

        seed.run(session, settings)
        names = set(
            session.scalars(
                select(ProductionOperation.name).where(ProductionOperation.product_id == product.id)
            )
        )
        assert names == {op.name for op in seed.OPERATIONS if op.product_code == "MUSIC_BOX"}
        repository = ProductionRepository(session)
        catalog = repository.load_catalog(product.id)
        plan = plan_quotation(
            catalog,
            str(product.id),
            {"box_width": D("120"), "engraving": False},
            repository.load_materials_for(catalog),
            WorkingCalendar(),
            WEDNESDAY.date(),
            transport_duration_days=D("3"),
        )
        assert plan.schedule.total_days == D("7")
    engine.dispose()


def test_effective_from_of_the_seed_is_in_the_past() -> None:
    assert datetime(2001, 1, 1, tzinfo=UTC) > seed.SEED_EFFECTIVE_FROM
