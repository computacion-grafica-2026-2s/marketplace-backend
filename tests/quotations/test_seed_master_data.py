"""Sample master data of the seed (PLACEHOLDER): materials, prices, operations, rates, parameters."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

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
from tests.quotations.conftest import WEDNESDAY, option_flags, product_by_code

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
        } == {spec.code: (spec.unit, spec.on_hand, D("0"), spec.lead_time_days) for spec in seed.MATERIALS}
        assert {
            "WOOD_TABLE": ("kg", D("100"), D("0"), D("3")),
            "STEEL_TUBE": ("m", D("80"), D("0"), D("6")),
            "SOLID_WOOD": ("m", D("60"), D("0"), D("4")),
            "DRAWER_RUNNER": ("unit", D("20"), D("0"), D("5")),
            "FINE_WOOD": ("kg", D("5"), D("0"), D("3")),
        }.items() <= {
            code: (m.unit, m.on_hand_quantity, m.reserved_quantity, m.procurement_lead_time_days)
            for code, m in materials.items()
        }.items()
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
        per_product = {
            code: sum(1 for op in operations if op.product_id == product_by_code(session, code).id)
            for code in ("INTERIOR_DESK_3D", "EXTERIOR_TABLE_3D", "MUSIC_BOX_3D", "DRONE_CHASSIS")
        }
        # Per product: 9 for the desk, 10 for the exterior table, 10 for the music box, 6 per drone chassis.
        assert per_product == {
            "INTERIOR_DESK_3D": 9,
            "EXTERIOR_TABLE_3D": 10,
            "MUSIC_BOX_3D": 10,
            "DRONE_CHASSIS": 6,
        }
        assert len(operations) == 9 + 10 + 10 + 3 * 6 == len(seed.OPERATIONS)
        assert not any("PLACEHOLDER)" in op.name for op in operations)  # the old generic chain is gone
        assert (by_name["Lacado"].operation_type, by_name["Lacado"].duration_days) == ("FABRICATION", D("1"))
        assert (by_name["Transporte"].duration_source, by_name["Transporte"].duration_days) == (
            "TRANSPORT_RATE",
            None,
        )
        # Alternatives of one step are separate operations with a condition (fractions of a day are allowed).
        assert by_name["Corte y fresado (pequeña)"].duration_days == D("0.5")
        assert by_name["Corte y fresado (grande)"].duration_days == D("1.5")
        assert by_name["Grabado láser (diseño detallado)"].duration_days == D("2")
        formulas = {
            (op.name, session.get(Material, link.material_id).code): link.quantity_formula  # type: ignore[union-attr]
            for op in session.scalars(select(ProductionOperation))
            for link in session.scalars(
                select(OperationMaterial).where(OperationMaterial.operation_id == op.id)
            )
        }
        assert (
            formulas[("Corte CNC de placas", "FRAME_PLATE")] == "0.04 + p.arm_count * p.arm_length * 0.00006"
        )
        # The 3D products read the ENUM options as booleans (p.<parameter>_<option>).
        assert formulas[("Corte y fresado (mediana)", "FINE_WOOD")] == "1.2"
        assert formulas[("Corte de vigas y tableros", "TREATED_TIMBER")] == (
            "(6 + 2.5 * (4 * p.capacidad_4 + 6 * p.capacidad_6 + 8 * p.capacidad_8))"
            " * (1 + 0.15 * p.forma_hexagonal)"
        )
        assert formulas[("Acabado de la superficie", "OAK_VENEER")].startswith("p.acabado_roble * 0.6 *")
        assert ("Fabricación de la sombrilla", "UMBRELLA_RIB") in formulas
        conditions = {op.name: op.condition_expr for op in operations if op.condition_expr is not None}
        assert conditions == {
            "Refuerzo de brazos largos": "p.arm_length > 300",
            "Prueba de balance multirrotor": "p.arm_count >= 6",
            "Corte de vigas y tableros": "p.acabado_madera",
            "Corte y soldadura de tubos": "p.acabado_acero",
            "Cortes a inglete del hexágono": "p.forma_hexagonal",
            "Tratamiento para intemperie": "p.acabado_madera",
            "Pintura anticorrosiva": "p.acabado_acero",
            "Fabricación de la sombrilla": "not p.sombrilla_ninguna",
            "Ensamble de bancas adicionales": "p.capacidad_8",
            "Corte y fresado (pequeña)": "p.tamano_pequeno",
            "Corte y fresado (mediana)": "p.tamano_mediano",
            "Corte y fresado (grande)": "p.tamano_grande",
            "Grabado láser (diseño sencillo)": "not (p.diseno_llamas or p.diseno_mandala)",
            "Grabado láser (diseño detallado)": "p.diseno_llamas or p.diseno_mandala",
            "Refuerzo central del tablero": "p.largo >= 160",
            "Fabricación de la cajonera": "p.cajon_con",
            "Instalación del cajón y el tirador": "p.cajon_con",
        }
        assert count(session, OperationComponentInput) == 0
        # Exterior 10, music box 12, desk 8, 5 per drone chassis.
        assert count(session, OperationDependency) == 10 + 12 + 8 + 3 * 5 == len(seed.DEPENDENCIES)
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


def plan_for(
    session: Session, code: str, params: dict[str, Decimal | bool], transport_days: str = "3"
) -> tuple[Any, Any]:
    repository = ProductionRepository(session)
    product = product_by_code(session, code)
    catalog = repository.load_catalog(product.id)
    plan = plan_quotation(
        catalog,
        str(product.id),
        params,
        repository.load_materials_for(catalog),
        WorkingCalendar(),
        WEDNESDAY.date(),
        transport_duration_days=D(transport_days),
    )
    return plan, product


def test_seed_data_passes_the_validator_and_plans_for_every_sellable_product(
    empty_db: URL, settings: Settings
) -> None:
    """Seed data goes through the same V1 to V8 checks as admin edits (plan_quotation runs them)."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        cases: tuple[tuple[str, dict[str, Decimal | bool], Decimal], ...] = (
            # 140 cm desk (< 160 so no reinforcement): cut 1 + surface 1 + assembly 1 + packaging 1
            # + transport 3 (the chair is made in parallel)
            (
                "INTERIOR_DESK_3D",
                {**option_flags(session, "INTERIOR_DESK_3D"), "largo": D("140"), "ancho": D("60")},
                D("7"),
            ),
            # 160 cm desk with a drawer: + reinforcement 0.5 (largo >= 160) and drawer installation 0.5
            # (the drawer unit is made in parallel)
            (
                "INTERIOR_DESK_3D",
                {
                    **option_flags(session, "INTERIOR_DESK_3D", cajon="con", acabado="nogal"),
                    "largo": D("160"),
                    "ancho": D("60"),
                },
                D("8"),
            ),
            # max(cut 2 + treatment 2, umbrella 2) + assembly 2 + packaging 1 + transport 3
            ("EXTERIOR_TABLE_3D", option_flags(session, "EXTERIOR_TABLE_3D"), D("10")),
            # steel: weld 3 + mitres 1 + paint 1 + extra benches 1 + assembly 2 + packaging 1 + transport 3
            (
                "EXTERIOR_TABLE_3D",
                option_flags(
                    session,
                    "EXTERIOR_TABLE_3D",
                    forma="hexagonal",
                    capacidad="8",
                    sombrilla="ninguna",
                    acabado="acero",
                ),
                D("12"),
            ),
            # cut 1 + engraving 1 + lacquer 1 + mounting 1 + packaging 1 + transport 3 (mechanism in parallel)
            ("MUSIC_BOX_3D", option_flags(session, "MUSIC_BOX_3D"), D("8")),
            # cut 1.5 + detailed engraving 2 + lacquer 1 + mounting 1 + packaging 1 + transport 3
            (
                "MUSIC_BOX_3D",
                option_flags(session, "MUSIC_BOX_3D", diseno="mandala", tamano="grande"),
                D("9.5"),
            ),
            # cut + [reinforcement if arm > 300] + assembly 1 + [balance if arms >= 6] + packaging 1
            # + transport 3
            ("DRONE_CHASSIS", {"arm_length": D("250"), "arm_count": D("4")}, D("6")),
            ("DRONE_CHASSIS", {"arm_length": D("320"), "arm_count": D("6")}, D("8")),
            ("DRONE_CHASSIS_LIGHT", {"arm_length": D("180"), "arm_count": D("4")}, D("6")),
            ("DRONE_CHASSIS_HEAVY", {"arm_length": D("350"), "arm_count": D("6")}, D("9")),
        )
        for code, params, expected_total in cases:
            plan, _ = plan_for(session, code, params)
            assert plan.estimate_status is EstimateStatus.AVAILABLE, code
            assert plan.schedule.total_days == expected_total, (code, params)
        planned = {op.product_code for op in seed.OPERATIONS}
        sellable = {spec.code for spec in seed.CATALOG if spec.product_type == "SELLABLE"}
        assert sellable <= planned  # every sellable product has a procedure
    engine.dispose()


def test_a_configuration_that_needs_more_material_than_in_stock_adds_procurement_time(
    empty_db: URL, settings: Settings
) -> None:
    """A wider desk with a drawer needs more board: when stock runs short the lead time (4 days) is added."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        session.execute(
            update(Material).where(Material.code == "WOOD_BOARD").values(on_hand_quantity=D("1.1"))
        )
        totals = {}
        for name, largo, cajon in (
            ("small", D("120"), "sin"),  # width 1.2 m: 0.72 + 0.3 = 1.02 m2 fits the 1.1 m2 in stock
            ("large", D("160"), "con"),  # width 1.6 m: 0.96 + 0.9 + 0.3 = 2.16 m2 does not
        ):
            params: dict[str, Decimal | bool] = {
                **option_flags(session, "INTERIOR_DESK_3D", cajon=cajon),
                "largo": largo,
                "ancho": D("60"),
            }
            plan, _ = plan_for(session, "INTERIOR_DESK_3D", params)
            totals[name] = plan.schedule.total_days
        assert totals == {"small": D("7"), "large": D("12")}  # 8 days of work + 4 of procurement
    engine.dispose()


def test_reseeding_a_database_with_the_old_generic_chain_replaces_it(
    empty_db: URL, settings: Settings
) -> None:
    """Databases seeded before the procedures existed have "Assembly (PLACEHOLDER)" and friends."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        product = product_by_code(session, "MUSIC_BOX_3D")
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
        assert names == {op.name for op in seed.OPERATIONS if op.product_code == "MUSIC_BOX_3D"}
        plan, _ = plan_for(session, "MUSIC_BOX_3D", option_flags(session, "MUSIC_BOX_3D"))
        assert plan.schedule.total_days == D("8")
    engine.dispose()


def test_reseeding_replaces_the_steps_of_the_previous_3d_seed(empty_db: URL, settings: Settings) -> None:
    """The first 3D seed had constant quantities and a direct cut > treatment link: both are replaced."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, settings)
        box = product_by_code(session, "MUSIC_BOX_3D")
        exterior = product_by_code(session, "EXTERIOR_TABLE_3D")
        old_cut = ProductionOperation(
            product_id=box.id,
            name="Corte y fresado de la caja",
            operation_type="FABRICATION",
            duration_days=D("1"),
        )
        old_engraving = ProductionOperation(
            product_id=box.id,
            name="Grabado láser del diseño",
            operation_type="FABRICATION",
            duration_days=D("1"),
        )
        by_name = {
            op.name: op
            for op in session.scalars(
                select(ProductionOperation).where(ProductionOperation.product_id == exterior.id)
            )
        }
        by_hand = ProductionOperation(
            product_id=box.id, name="Revisión manual", operation_type="FABRICATION", duration_days=D("1")
        )
        session.add_all([old_cut, old_engraving, by_hand])
        session.flush()
        session.add_all(
            [
                OperationDependency(
                    predecessor_operation_id=old_cut.id, successor_operation_id=old_engraving.id
                ),
                OperationDependency(
                    predecessor_operation_id=by_name["Corte de vigas y tableros"].id,
                    successor_operation_id=by_name["Tratamiento para intemperie"].id,
                ),
            ]
        )
        session.commit()

        seed.run(session, settings)
        box_names = set(
            session.scalars(select(ProductionOperation.name).where(ProductionOperation.product_id == box.id))
        )
        assert {"Corte y fresado de la caja", "Grabado láser del diseño"}.isdisjoint(box_names)
        assert "Revisión manual" in box_names  # a step added by hand is not the seed's to delete
        exterior_ids = {
            op.id: op.name
            for op in session.scalars(
                select(ProductionOperation).where(ProductionOperation.product_id == exterior.id)
            )
        }
        links = {
            (exterior_ids[d.predecessor_operation_id], exterior_ids[d.successor_operation_id])
            for d in session.scalars(select(OperationDependency))
            if d.predecessor_operation_id in exterior_ids
        }
        assert ("Corte de vigas y tableros", "Tratamiento para intemperie") not in links
        assert ("Corte de vigas y tableros", "Cortes a inglete del hexágono") in links
    engine.dispose()


def test_effective_from_of_the_seed_is_in_the_past() -> None:
    assert datetime(2001, 1, 1, tzinfo=UTC) > seed.SEED_EFFECTIVE_FROM
