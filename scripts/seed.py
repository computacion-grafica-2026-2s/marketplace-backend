"""Idempotent seed. Run with ``python -m scripts.seed`` (or ``uv run python -m scripts.seed``).

Reference data (every environment): the product catalog (products, parameter definitions, the
INTERIOR_STUDY components). Sample data (only when ``APP_ENV`` is ``development`` or ``test``): an
admin user from ``SEED_ADMIN_EMAIL`` and ``SEED_ADMIN_PASSWORD`` when both are set. No sample customer.

EVERY catalog value below is a PLACEHOLDER: no real product data exists yet. The values are
illustrative and must be replaced by the business before any real use. Materials, operations,
prices and transport rates are not seeded here (a later task does that).

Rows are upserted by ``code`` (products), ``(product, name)`` (parameters, components) or email
(admin), so running the seed twice creates no duplicates. A row that exists is updated to the values
below; rows that are not listed here are left alone. An existing admin account is never modified.
"""

import logging
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, load_settings_or_exit
from app.core.database import get_session_factory
from app.modules.authentication import passwords
from app.modules.production.models import ProductComponent
from app.modules.products.models import Product, ProductParameter
from app.modules.users.models import User

logger = logging.getLogger("scripts.seed")

SAMPLE_DATA_ENVIRONMENTS = ("development", "test")
PLACEHOLDER_NOTE = "PLACEHOLDER data, not a real product."
TEMPLATE_VERSION = "PLACEHOLDER-1"


@dataclass(frozen=True)
class ParamSpec:
    name: str
    display_name: str
    data_type: str
    inventor_parameter_name: str
    default_value: Any
    min_value: Decimal | None = None
    max_value: Decimal | None = None
    step_value: Decimal | None = None
    unit: str | None = None
    options: list[dict[str, str]] | None = None
    is_required: bool = True


@dataclass(frozen=True)
class ComponentSpec:
    name: str
    component_code: str
    quantity_formula: str = "1"


@dataclass(frozen=True)
class ProductSpec:
    code: str
    name: str
    description: str
    product_type: str
    template_id: str | None = None
    parameters: list[ParamSpec] = field(default_factory=list)
    components: list[ComponentSpec] = field(default_factory=list)


def _d(value: str) -> Decimal:
    return Decimal(value)


CATALOG: list[ProductSpec] = [
    # Components first: INTERIOR_STUDY refers to them.
    ProductSpec(
        code="TABLE",
        name="Table",
        description=f"PLACEHOLDER component of INTERIOR_STUDY. {PLACEHOLDER_NOTE}",
        product_type="COMPONENT",
    ),
    ProductSpec(
        code="CHAIR",
        name="Chair",
        description=f"PLACEHOLDER component of INTERIOR_STUDY. {PLACEHOLDER_NOTE}",
        product_type="COMPONENT",
    ),
    ProductSpec(
        code="INTERIOR_STUDY",
        name="Interior study",
        description=f"PLACEHOLDER product: a study table with a chair. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        template_id="interior-study",
        parameters=[
            ParamSpec(
                "table_width",
                "Table width (PLACEHOLDER)",
                "NUMBER",
                "Table_Width",
                default_value=1200,
                min_value=_d("800"),
                max_value=_d("2000"),
                step_value=_d("10"),
                unit="mm",
            ),
            ParamSpec(
                "wood_finish",
                "Wood finish (PLACEHOLDER)",
                "ENUM",
                "Wood_Finish",
                default_value="oak",
                options=[
                    {"value": "oak", "label": "Oak (PLACEHOLDER)"},
                    {"value": "walnut", "label": "Walnut (PLACEHOLDER)"},
                ],
            ),
            ParamSpec(
                "has_drawer",
                "Drawer (PLACEHOLDER)",
                "BOOLEAN",
                "Has_Drawer",
                default_value=False,
                is_required=False,
            ),
        ],
        components=[ComponentSpec("table", "TABLE"), ComponentSpec("chair", "CHAIR")],
    ),
    ProductSpec(
        code="EXTERIOR_STUDY",
        name="Exterior study",
        description=f"PLACEHOLDER product: a garden studio. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        template_id="exterior-study",
        parameters=[
            ParamSpec(
                "wall_length",
                "Wall length (PLACEHOLDER)",
                "NUMBER",
                "Wall_Length",
                default_value=3000,
                min_value=_d("2000"),
                max_value=_d("6000"),
                step_value=_d("50"),
                unit="mm",
            ),
            ParamSpec(
                "roof_style",
                "Roof style (PLACEHOLDER)",
                "ENUM",
                "Roof_Style",
                default_value="flat",
                options=[
                    {"value": "flat", "label": "Flat (PLACEHOLDER)"},
                    {"value": "pitched", "label": "Pitched (PLACEHOLDER)"},
                ],
            ),
        ],
    ),
    ProductSpec(
        code="MUSIC_BOX",
        name="Music box",
        description=f"PLACEHOLDER product: a wooden music box. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        template_id="music-box",
        parameters=[
            ParamSpec(
                "box_width",
                "Box width (PLACEHOLDER)",
                "NUMBER",
                "Box_Width",
                default_value=120,
                min_value=_d("80"),
                max_value=_d("200"),
                step_value=_d("5"),
                unit="mm",
            ),
            ParamSpec(
                "tune",
                "Tune (PLACEHOLDER)",
                "ENUM",
                "Tune",
                default_value="waltz",
                options=[
                    {"value": "waltz", "label": "Waltz (PLACEHOLDER)"},
                    {"value": "lullaby", "label": "Lullaby (PLACEHOLDER)"},
                    {"value": "march", "label": "March (PLACEHOLDER)"},
                ],
            ),
            ParamSpec(
                "engraving",
                "Engraving (PLACEHOLDER)",
                "BOOLEAN",
                "Has_Engraving",
                default_value=False,
                is_required=False,
            ),
        ],
    ),
    ProductSpec(
        code="DRONE_CHASSIS",
        name="Drone chassis",
        description=f"PLACEHOLDER product: a quadcopter frame. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        template_id="drone-chassis",
        parameters=[
            ParamSpec(
                "arm_length",
                "Arm length (PLACEHOLDER)",
                "NUMBER",
                "Arm_Length",
                default_value=250,
                min_value=_d("100"),
                max_value=_d("400"),
                step_value=_d("10"),
                unit="mm",
            ),
            ParamSpec(
                "arm_count",
                "Number of arms (PLACEHOLDER)",
                "INTEGER",
                "Arm_Count",
                default_value=4,
                min_value=_d("4"),
                max_value=_d("8"),
                step_value=_d("2"),
                is_required=False,
            ),
            ParamSpec(
                "frame_material",
                "Frame material (PLACEHOLDER)",
                "ENUM",
                "Frame_Material",
                default_value="carbon_fiber",
                options=[
                    {"value": "carbon_fiber", "label": "Carbon fiber (PLACEHOLDER)"},
                    {"value": "aluminium", "label": "Aluminium (PLACEHOLDER)"},
                ],
            ),
        ],
    ),
]


def _upsert_product(session: Session, spec: ProductSpec) -> Product:
    product = session.scalar(select(Product).where(Product.code == spec.code))
    if product is None:
        product = Product(code=spec.code)
        session.add(product)
    product.name = spec.name
    product.description = spec.description
    product.category = "PLACEHOLDER"
    product.product_type = spec.product_type
    product.inventor_template_id = spec.template_id
    product.inventor_template_version = TEMPLATE_VERSION if spec.template_id else None
    product.is_active = True
    session.flush()
    return product


def _upsert_parameter(session: Session, product: Product, order: int, spec: ParamSpec) -> None:
    row = session.scalar(
        select(ProductParameter).where(
            ProductParameter.product_id == product.id, ProductParameter.name == spec.name
        )
    )
    if row is None:
        row = ProductParameter(product_id=product.id, name=spec.name)
        session.add(row)
    row.display_name = spec.display_name
    row.inventor_parameter_name = spec.inventor_parameter_name
    row.data_type = spec.data_type
    row.default_value = spec.default_value
    row.min_value = spec.min_value
    row.max_value = spec.max_value
    row.step_value = spec.step_value
    row.unit = spec.unit
    row.options = spec.options
    row.is_required = spec.is_required
    row.display_order = order


def _upsert_component(session: Session, parent: Product, component: Product, spec: ComponentSpec) -> None:
    row = session.scalar(
        select(ProductComponent).where(
            ProductComponent.parent_product_id == parent.id, ProductComponent.name == spec.name
        )
    )
    if row is None:
        row = ProductComponent(parent_product_id=parent.id, name=spec.name)
        session.add(row)
    row.component_product_id = component.id
    row.quantity_formula = spec.quantity_formula
    row.is_active = True


def seed_reference_data(session: Session) -> None:
    """Catalog products, parameter definitions and components (PLACEHOLDER values)."""
    by_code: dict[str, Product] = {}
    for spec in CATALOG:
        product = _upsert_product(session, spec)
        by_code[spec.code] = product
        for order, param in enumerate(spec.parameters, start=1):
            _upsert_parameter(session, product, order * 10, param)
        for comp in spec.components:
            _upsert_component(session, product, by_code[comp.component_code], comp)
    session.flush()


class SeedError(RuntimeError):
    pass


def seed_sample_data(session: Session, settings: Settings) -> None:
    """Development and test only. Creates the admin user when both SEED_ADMIN_* values are set."""
    if settings.APP_ENV not in SAMPLE_DATA_ENVIRONMENTS:
        raise SeedError("Sample data is only allowed when APP_ENV is development or test.")
    email = settings.SEED_ADMIN_EMAIL
    password = settings.SEED_ADMIN_PASSWORD
    if not email or password is None:
        logger.info("SEED_ADMIN_EMAIL and SEED_ADMIN_PASSWORD are not both set: no admin created")
        return
    secret = password.get_secret_value()
    if len(secret) < passwords.MIN_PASSWORD_LENGTH or secret == "replace_me":
        raise SeedError(
            f"SEED_ADMIN_PASSWORD must have at least {passwords.MIN_PASSWORD_LENGTH} characters "
            "and not be the placeholder."
        )
    existing = session.scalar(select(User).where(func.lower(User.email) == email.lower()))
    if existing is not None:
        logger.info("admin user already exists: left unchanged")
        return
    session.add(
        User(
            name="Seed Admin",
            email=email,
            password_hash=passwords.hash_password(secret),
            role="ADMIN",
            is_active=True,
        )
    )
    session.flush()
    logger.info("admin user created")


def run(session: Session, settings: Settings) -> None:
    """Reference data always, sample data in development and test. One transaction."""
    seed_reference_data(session)
    if settings.APP_ENV in SAMPLE_DATA_ENVIRONMENTS:
        seed_sample_data(session, settings)
    session.commit()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = load_settings_or_exit()
    try:
        with get_session_factory()() as session:
            run(session, settings)
    except SeedError as exc:
        print(f"Seed failed: {exc}", file=sys.stderr)
        return 1
    print(f"Seed complete (APP_ENV={settings.APP_ENV}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
