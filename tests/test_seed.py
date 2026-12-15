"""Seed script: idempotency, reference versus sample data, admin creation, CLI entry point."""

import os
import subprocess
import sys
from collections.abc import Iterator
from decimal import Decimal as D

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.modules.authentication import passwords
from app.modules.materials.models import Material
from app.modules.production.models import OperationMaterial, ProductComponent, ProductionOperation
from app.modules.products.models import Product, ProductParameter
from app.modules.users.models import User
from scripts import seed
from tests import db_utils

SELLABLE_CODES = {
    "INTERIOR_DESK_3D",
    "EXTERIOR_TABLE_3D",
    "MUSIC_BOX_3D",
    "DRONE_CHASSIS",
    "DRONE_CHASSIS_LIGHT",
    "DRONE_CHASSIS_HEAVY",
}
COMPONENT_CODES: set[str] = set()  # the table and chair example left the seed (see tests/legacy_interior.py)
# Every sellable product maps to one of these four Inventor templates (variants share a template).
VALID_TEMPLATE_IDS = {"interior-study", "exterior-study", "music-box", "drone-chassis"}
# Catalog totals (6 sellable products, and the parameters across all of them).
TOTAL_PRODUCTS = 6
# interior 4 (largo, ancho NUMBER + cajon, acabado ENUM), exterior 6 (forma, capacidad, sombrilla, acabado
# ENUM + largo, ancho NUMBER), music box 2, three drone chassis 3 each = 4 + 6 + 2 + 9 = 21.
TOTAL_PARAMETERS = 21
TOTAL_COMPONENTS = 0
ADMIN_EMAIL = "seed-admin@example.invalid"
ADMIN_PASSWORD = "a-long-seed-password"


@pytest.fixture
def empty_db() -> Iterator[URL]:
    with db_utils.temporary_database("mp_seed") as url:
        db_utils.alembic_upgrade(url)
        yield url


def counts(session: Session) -> dict[str, int]:
    return {
        "products": session.scalar(select(func.count()).select_from(Product)) or 0,
        "parameters": session.scalar(select(func.count()).select_from(ProductParameter)) or 0,
        "components": session.scalar(select(func.count()).select_from(ProductComponent)) or 0,
        "users": session.scalar(select(func.count()).select_from(User)) or 0,
    }


def make_settings(settings: Settings, **overrides: object) -> Settings:
    if isinstance(overrides.get("SEED_ADMIN_PASSWORD"), str):
        overrides["SEED_ADMIN_PASSWORD"] = SecretStr(str(overrides["SEED_ADMIN_PASSWORD"]))
    return settings.model_copy(update=overrides)


def test_reference_data_is_idempotent(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        first = counts(session)
        ids = {p.code: p.id for p in session.scalars(select(Product))}
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        second = counts(session)
        assert {p.code: p.id for p in session.scalars(select(Product))} == ids
    engine.dispose()
    assert first == second
    assert first == {
        "products": TOTAL_PRODUCTS,
        "parameters": TOTAL_PARAMETERS,
        "components": TOTAL_COMPONENTS,
        "users": 0,
    }


def test_catalog_content(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        products = {p.code: p for p in session.scalars(select(Product))}
        assert set(products) == SELLABLE_CODES | COMPONENT_CODES
        for code in SELLABLE_CODES:
            product = products[code]
            assert product.product_type == "SELLABLE"
            # Variants share one of the four Inventor templates (the worker allowlist).
            assert product.inventor_template_id in VALID_TEMPLATE_IDS
            assert product.inventor_template_version == "PLACEHOLDER-1"
            assert product.category is not None and product.category != "PLACEHOLDER"
            assert product.description is not None
            assert "PLACEHOLDER" not in product.description
            params = list(
                session.scalars(select(ProductParameter).where(ProductParameter.product_id == product.id))
            )
            assert 2 <= len(params) <= 6
        types = {p.data_type for p in session.scalars(select(ProductParameter))}
        assert {"ENUM", "NUMBER", "INTEGER"} <= types
        desk = products["INTERIOR_DESK_3D"]
        assert (desk.name, desk.category, desk.inventor_template_id) == (
            "Escritorio de estudio con silla",
            "MUEBLE_INTERIOR",
            "interior-study",
        )
        assert session.scalar(select(func.count()).select_from(ProductComponent)) == 0
        # Nothing beyond the catalog: no materials, operations, prices, rates.
        for table in (
            "materials",
            "production_operations",
            "material_prices",
            "transport_rates",
            "pricing_parameters",
        ):
            assert session.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
    engine.dispose()


def test_retired_products_are_deactivated_not_deleted(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        session.add_all(
            Product(
                code=code,
                name=code,
                category="PLACEHOLDER",
                product_type="SELLABLE",
                inventor_template_id="music-box",
                is_active=True,
            )
            for code in seed.RETIRED_PRODUCT_CODES
        )
        session.commit()
        assert set(seed.RETIRED_PRODUCT_CODES).isdisjoint(spec.code for spec in seed.CATALOG)
        states = []
        for _ in range(2):
            seed.seed_reference_data(session)
            session.commit()
            states.append(
                {
                    p.code: p.is_active
                    for p in session.scalars(
                        select(Product).where(Product.code.in_(seed.RETIRED_PRODUCT_CODES))
                    )
                }
            )
        assert states[0] == states[1] == dict.fromkeys(seed.RETIRED_PRODUCT_CODES, False)
        assert counts(session)["products"] == TOTAL_PRODUCTS + len(seed.RETIRED_PRODUCT_CODES)
        active = {p.code for p in session.scalars(select(Product).where(Product.is_active.is_(True)))}
        assert active == SELLABLE_CODES | COMPONENT_CODES
    engine.dispose()


def test_3d_catalog_products_have_the_contract_parameters(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        # The ENUM domain of every 3D product (the pre-generated combinations). Interior and exterior also
        # carry NUMBER largo/ancho for the on-demand free-measurement builds, checked separately below.
        expected_enum = {
            "MUSIC_BOX_3D": {
                "diseno": ["abanico", "floral", "llamas", "mandala", "rombos"],
                "tamano": ["pequeno", "mediano", "grande"],
            },
            "INTERIOR_DESK_3D": {
                "cajon": ["sin", "con"],
                "acabado": ["roble", "nogal", "blanco"],
            },
            "EXTERIOR_TABLE_3D": {
                "forma": ["rectangular", "hexagonal"],
                "capacidad": ["4", "6", "8"],
                "sombrilla": ["ninguna", "abierta", "cerrada"],
                "acabado": ["madera", "acero"],
            },
        }
        # Free measurements in cm (NUMBER): (min, max, step). Required on the interior desk, optional on the
        # exterior table. The music box has none.
        expected_numeric = {
            "MUSIC_BOX_3D": {},
            "INTERIOR_DESK_3D": {
                "largo": (D("80"), D("200"), D("1"), True),
                "ancho": (D("40"), D("100"), D("1"), True),
            },
            "EXTERIOR_TABLE_3D": {
                "largo": (D("120"), D("300"), D("1"), False),
                "ancho": (D("90"), D("200"), D("1"), False),
            },
        }
        for code, enum_params in expected_enum.items():
            product = session.scalars(select(Product).where(Product.code == code)).one()
            rows = list(
                session.scalars(
                    select(ProductParameter)
                    .where(ProductParameter.product_id == product.id)
                    .order_by(ProductParameter.display_order)
                )
            )
            enum_rows = [r for r in rows if r.data_type == "ENUM"]
            assert {r.name: [o["value"] for o in r.options or []] for r in enum_rows} == enum_params
            for r in enum_rows:  # ENUM parameters are required and the default is one of the options
                assert r.is_required
                assert r.default_value in [o["value"] for o in r.options or []]
            numeric_rows = {r.name: r for r in rows if r.data_type == "NUMBER"}
            assert {
                name: (r.min_value, r.max_value, r.step_value, r.is_required)
                for name, r in numeric_rows.items()
            } == expected_numeric[code]
            for r in numeric_rows.values():  # measured in cm, default within [min, max]
                assert r.unit == "cm"
                assert r.min_value is not None and r.max_value is not None
                assert r.min_value <= D(str(r.default_value)) <= r.max_value
    engine.dispose()


def _product(session: Session, code: str) -> Product:
    product = session.scalar(select(Product).where(Product.code == code))
    assert product is not None
    return product


def _param(session: Session, code: str, name: str) -> ProductParameter:
    row = session.scalar(
        select(ProductParameter).where(
            ProductParameter.product_id == _product(session, code).id, ProductParameter.name == name
        )
    )
    assert row is not None
    return row


def test_a_new_product_is_created_complete(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        box = _product(session, "MUSIC_BOX_3D")
        assert (box.name, box.is_active, box.category) == ("Caja musical", True, "CAJA_MUSICAL")
        assert box.description
        assert box.inventor_template_id == "music-box"
        assert box.inventor_template_version == seed.TEMPLATE_VERSION
    engine.dispose()


def test_reseeding_keeps_what_people_edited_in_a_product(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        box = _product(session, "MUSIC_BOX_3D")
        box.is_active = False
        box.name = "Edited by hand"
        box.description = "Edited description"
        box.category = "OTRA"
        box.inventor_template_version = "OLD"
        session.commit()
        seed.seed_reference_data(session)
        session.commit()
        session.refresh(box)
        assert (box.is_active, box.name, box.description, box.category) == (
            False,
            "Edited by hand",
            "Edited description",
            "OTRA",
        )
        assert box.inventor_template_version == seed.TEMPLATE_VERSION  # technical field: refreshed
        assert counts(session)["products"] == TOTAL_PRODUCTS
    engine.dispose()


def test_retired_products_are_forced_inactive_even_if_reactivated(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        session.add(
            Product(
                code="MUSIC_BOX",
                name="Old",
                description="d",
                category="C",
                product_type="SELLABLE",
                inventor_template_id="music-box",
                inventor_template_version="v1",
                is_active=True,
            )
        )
        session.commit()
        seed.seed_reference_data(session)
        session.commit()
        assert _product(session, "MUSIC_BOX").is_active is False
    engine.dispose()


def test_reseeding_keeps_edited_parameters_and_appends_missing_options(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        param = _param(session, "MUSIC_BOX_3D", "diseno")
        original = list(param.options or [])
        param.display_name = "Edited name"
        param.options = [{**original[0], "label": "Edited label"}, *original[1:-1]]  # last option missing
        param.default_value = original[1]["value"]
        param.inventor_parameter_name = "OLD_NAME"
        session.commit()
        seed.seed_reference_data(session)
        session.commit()
        session.refresh(param)
        assert param.display_name == "Edited name"
        assert param.default_value == original[1]["value"]
        assert param.options[0]["label"] == "Edited label"
        assert param.options[-1] == original[-1]  # the new 3D value was appended
        assert len(param.options) == len(original)
        assert param.inventor_parameter_name != "OLD_NAME"  # technical field: refreshed
    engine.dispose()


def test_refresh_parameters_resets_them_to_the_seed_explicitly(empty_db: URL) -> None:
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        param = _param(session, "MUSIC_BOX_3D", "diseno")
        expected = list(param.options or [])
        param.display_name = "Edited name"
        param.options = [{**expected[0], "label": "Edited label"}, *expected[1:]]
        box = _product(session, "MUSIC_BOX_3D")
        box.name = "Edited by hand"
        session.commit()
        seed.seed_reference_data(session, refresh_parameters=True)
        session.commit()
        session.refresh(param)
        assert param.options == expected
        assert param.display_name != "Edited name"
        assert _product(session, "MUSIC_BOX_3D").name == "Edited by hand"  # products are never reset
    engine.dispose()


def test_reseeding_seeded_rows_changes_nothing_and_defaults_stay_valid(empty_db: URL) -> None:
    """Re-seeding rows that already hold the seed values changes nothing and keeps defaults valid."""
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.seed_reference_data(session)
        session.commit()
        before = table_rows(session)
        seed.seed_reference_data(session)
        session.commit()
        assert table_rows(session) == before
        for product in session.scalars(select(Product).where(Product.is_active.is_(True))):
            for row in session.scalars(
                select(ProductParameter).where(ProductParameter.product_id == product.id)
            ):
                if row.data_type == "ENUM":
                    assert row.default_value in [o["value"] for o in row.options or []]
    engine.dispose()


SEEDED_TABLES = (
    "products",
    "product_parameters",
    "product_components",
    "materials",
    "material_prices",
    "pricing_parameters",
    "transport_rates",
    "production_operations",
    "operation_materials",
    "operation_dependencies",
)


def table_rows(session: Session) -> dict[str, list[tuple[object, ...]]]:
    """Every column of every seeded table, in a stable order (timestamps included)."""
    return {
        table: [tuple(row) for row in session.execute(text(f"SELECT * FROM {table} ORDER BY id::text"))]
        for table in SEEDED_TABLES
    }


def test_a_second_full_seed_changes_nothing(empty_db: URL, settings: Settings) -> None:
    """Reference and sample data: no row is added, updated (``updated_at`` included) or deleted."""
    configured = make_settings(settings, APP_ENV="test")
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, configured)
        first = table_rows(session)
    with Session(engine) as session:
        seed.run(session, configured)
        second = table_rows(session)
    engine.dispose()
    assert first == second
    assert len(first["production_operations"]) > 30  # the comparison is not vacuous


def test_sample_data_creates_admin_once(empty_db: URL, settings: Settings) -> None:
    configured = make_settings(
        settings, SEED_ADMIN_EMAIL=ADMIN_EMAIL, SEED_ADMIN_PASSWORD=ADMIN_PASSWORD, APP_ENV="development"
    )
    engine = create_engine(empty_db)
    for _ in range(2):
        with Session(engine) as session:
            seed.run(session, configured)
    with Session(engine) as session:
        users = list(session.scalars(select(User)))
        assert len(users) == 1
        admin = users[0]
        assert (admin.email, admin.role, admin.is_active) == (ADMIN_EMAIL, "ADMIN", True)
        assert admin.password_hash != ADMIN_PASSWORD
        assert passwords.verify_password(admin.password_hash, ADMIN_PASSWORD)
        assert counts(session)["products"] == TOTAL_PRODUCTS
    engine.dispose()


def test_existing_account_is_not_modified(empty_db: URL, settings: Settings) -> None:
    configured = make_settings(
        settings, SEED_ADMIN_EMAIL=ADMIN_EMAIL.upper(), SEED_ADMIN_PASSWORD=ADMIN_PASSWORD
    )
    engine = create_engine(empty_db)
    with Session(engine) as session:
        session.add(
            User(
                name="Existing",
                email=ADMIN_EMAIL,
                password_hash=passwords.hash_password("another-long-password"),
                role="CUSTOMER",
            )
        )
        session.commit()
        seed.run(session, configured)
        user = session.scalars(select(User).where(User.email == ADMIN_EMAIL)).one()
        assert user.role == "CUSTOMER"
        assert passwords.verify_password(user.password_hash, "another-long-password")
    engine.dispose()


def test_no_admin_without_both_values(empty_db: URL, settings: Settings) -> None:
    engine = create_engine(empty_db)
    for overrides in ({"SEED_ADMIN_EMAIL": ADMIN_EMAIL}, {"SEED_ADMIN_PASSWORD": ADMIN_PASSWORD}, {}):
        with Session(engine) as session:
            seed.run(session, make_settings(settings, **overrides))
            admins = session.scalar(select(func.count()).select_from(User).where(User.role == "ADMIN"))
            assert admins == 0  # only the inactive system user of the sample data exists
    engine.dispose()


@pytest.mark.parametrize("env", ["staging", "production"])
def test_sample_data_does_not_run_outside_development_and_test(
    empty_db: URL, settings: Settings, env: str
) -> None:
    configured = make_settings(
        settings, APP_ENV=env, SEED_ADMIN_EMAIL=ADMIN_EMAIL, SEED_ADMIN_PASSWORD=ADMIN_PASSWORD
    )
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, configured)
        assert counts(session)["users"] == 0
        assert counts(session)["products"] == TOTAL_PRODUCTS  # reference data still runs
        with pytest.raises(seed.SeedError):
            seed.seed_sample_data(session, configured)  # and cannot be forced
    engine.dispose()


@pytest.mark.parametrize("password", ["replace_me", "short"])
def test_weak_admin_password_is_refused(empty_db: URL, settings: Settings, password: str) -> None:
    configured = make_settings(settings, SEED_ADMIN_EMAIL=ADMIN_EMAIL, SEED_ADMIN_PASSWORD=password)
    engine = create_engine(empty_db)
    with Session(engine) as session, pytest.raises(seed.SeedError):
        seed.run(session, configured)
    engine.dispose()


def run_cli(url: URL, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SEED_", "APP_", "DATABASE_"))}
    env.update(
        {
            "APP_ENV": "test",
            "APP_SECRET_KEY": "test-secret-not-for-production-use-only",
            "APP_BASE_URL": "http://localhost:3000",
            "CORS_ALLOWED_ORIGINS": "http://localhost:3000",
            "DATABASE_URL": db_utils.render(url),
            "EMAIL_HOST": "localhost",
            "EMAIL_PORT": "1025",
            "EMAIL_FROM": "quotations@example.invalid",
            "CAD_WORKER_API_KEY": "test-worker-key",
            **extra,
        }
    )
    return subprocess.run(
        [sys.executable, "-m", "scripts.seed"],
        cwd=db_utils.REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )


def test_cli_runs_twice_without_duplicates(empty_db: URL) -> None:
    extra = {"SEED_ADMIN_EMAIL": ADMIN_EMAIL, "SEED_ADMIN_PASSWORD": ADMIN_PASSWORD}
    for _ in range(2):
        result = run_cli(empty_db, extra)
        assert result.returncode == 0, result.stderr
        assert "Seed complete" in result.stdout
        assert ADMIN_PASSWORD not in result.stdout + result.stderr
    engine = create_engine(empty_db)
    with Session(engine) as session:
        assert counts(session) == {
            "products": TOTAL_PRODUCTS,
            "parameters": TOTAL_PARAMETERS,
            "components": TOTAL_COMPONENTS,
            "users": 1,
        }
    engine.dispose()


def test_cli_fails_cleanly_with_a_weak_admin_password(empty_db: URL) -> None:
    result = run_cli(empty_db, {"SEED_ADMIN_EMAIL": ADMIN_EMAIL, "SEED_ADMIN_PASSWORD": "short"})
    assert result.returncode == 1
    assert "SEED_ADMIN_PASSWORD" in result.stderr
    engine = create_engine(empty_db)
    with Session(engine) as session:
        assert counts(session)["products"] == 0  # one transaction: nothing was committed
    engine.dispose()


def test_reseeding_drops_stale_material_links_of_seeded_steps_only(empty_db: URL, settings: Settings) -> None:
    """A base seeded with an older specification keeps ROOF_PANEL on the umbrella step until re-seeding."""
    configured = make_settings(settings, APP_ENV="test")
    engine = create_engine(empty_db)
    with Session(engine) as session:
        seed.run(session, configured)
        session.commit()
    with Session(engine) as session:
        roof = session.scalars(select(Material).where(Material.code == "ROOF_PANEL")).one()
        pole = session.scalars(select(Material).where(Material.code == "UMBRELLA_POLE")).one()
        product = session.scalars(select(Product).where(Product.code == "EXTERIOR_TABLE_3D")).one()
        umbrella = session.scalars(
            select(ProductionOperation).where(
                ProductionOperation.product_id == product.id,
                ProductionOperation.name == "Fabricación de la sombrilla",
            )
        ).one()
        manual = ProductionOperation(
            product_id=product.id, name="Paso manual", operation_type="FABRICATION", duration_days=1
        )
        session.add(manual)
        session.flush()
        session.add_all(
            [
                OperationMaterial(operation_id=umbrella.id, material_id=roof.id, quantity_formula="4"),
                OperationMaterial(operation_id=manual.id, material_id=roof.id, quantity_formula="2"),
            ]
        )
        session.commit()
        umbrella_id, manual_id, roof_id, pole_id = umbrella.id, manual.id, roof.id, pole.id

    with Session(engine) as session:
        seed.run(session, configured)
        session.commit()
    with Session(engine) as session:
        on_umbrella = set(
            session.scalars(
                select(OperationMaterial.material_id).where(OperationMaterial.operation_id == umbrella_id)
            )
        )
        on_manual = set(
            session.scalars(
                select(OperationMaterial.material_id).where(OperationMaterial.operation_id == manual_id)
            )
        )
    engine.dispose()
    assert roof_id not in on_umbrella  # the stale link is gone
    assert pole_id in on_umbrella and len(on_umbrella) == 3  # the three current materials stay
    assert on_manual == {roof_id}  # a step created by hand is not touched
