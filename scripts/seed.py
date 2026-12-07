"""Idempotent seed. Run with ``python -m scripts.seed`` (or ``uv run python -m scripts.seed``).

Reference data (every environment): the product catalog (products, parameter definitions, the
INTERIOR_STUDY components). Sample data (only when ``APP_ENV`` is ``development`` or ``test``): an
admin user from ``SEED_ADMIN_EMAIL`` and ``SEED_ADMIN_PASSWORD`` when both are set. No sample customer.

EVERY catalog value below is a PLACEHOLDER: no real product data exists yet. The values are
illustrative and must be replaced by the business before any real use.

Sample master data (development and test only, also PLACEHOLDER): materials with stock and lead times,
prices, the table and chair production operations of docs/phase1/02-bom-operations-dag.md, a procedure
(operations, dependencies and material formulas) for each of the other 11 sellable products, a transport rate
for CO and pricing parameters. Stock,
prices, rates and parameters are created when missing and never overwritten (they belong to the admin
once they exist). Operations and their links follow the seed values like the catalog does.

Rows are upserted by ``code`` (products), ``(product, name)`` (parameters, components) or email
(admin), so running the seed twice creates no duplicates. A row that exists is updated to the values
below; rows that are not listed here are left alone. An existing admin account is never modified.
"""

import logging
import secrets
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import Settings, load_settings_or_exit
from app.core.database import get_session_factory
from app.modules.authentication import passwords
from app.modules.materials.models import Material, MaterialPrice, PricingParameter, TransportRate
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    OperationMaterial,
    ProductComponent,
    ProductionOperation,
)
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
    category: str | None = None
    template_id: str | None = None
    parameters: list[ParamSpec] = field(default_factory=list)
    components: list[ComponentSpec] = field(default_factory=list)


def _d(value: str) -> Decimal:
    return Decimal(value)


CATALOG: list[ProductSpec] = [
    # Componentes primero: ESTUDIO_INTERIOR los referencia (codes internos, el cliente no los ve).
    ProductSpec(
        code="TABLE",
        name="Mesa",
        description=f"Componente PLACEHOLDER del estudio interior. {PLACEHOLDER_NOTE}",
        product_type="COMPONENT",
    ),
    ProductSpec(
        code="CHAIR",
        name="Silla",
        description=f"Componente PLACEHOLDER del estudio interior. {PLACEHOLDER_NOTE}",
        product_type="COMPONENT",
    ),
    # ---------------- Categoría: Mueble interior ----------------
    ProductSpec(
        code="INTERIOR_STUDY",
        name="Estudio interior",
        description=f"Mesa de estudio con silla. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="MUEBLE_INTERIOR",
        template_id="interior-study",
        parameters=[
            ParamSpec(
                "table_width",
                "Ancho de la mesa",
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
                "Acabado de madera",
                "ENUM",
                "Wood_Finish",
                default_value="oak",
                options=[
                    {"value": "oak", "label": "Roble"},
                    {"value": "walnut", "label": "Nogal"},
                ],
            ),
            ParamSpec(
                "has_drawer",
                "Cajón",
                "BOOLEAN",
                "Has_Drawer",
                default_value=False,
                is_required=False,
            ),
        ],
        components=[ComponentSpec("table", "TABLE"), ComponentSpec("chair", "CHAIR")],
    ),
    ProductSpec(
        code="INTERIOR_COMPACT",
        name="Escritorio compacto",
        description=f"Escritorio compacto para espacios pequeños. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="MUEBLE_INTERIOR",
        template_id="interior-study",
        parameters=[
            ParamSpec(
                "table_width",
                "Ancho de la mesa",
                "NUMBER",
                "Table_Width",
                default_value=900,
                min_value=_d("800"),
                max_value=_d("2000"),
                step_value=_d("10"),
                unit="mm",
            ),
            ParamSpec(
                "wood_finish",
                "Acabado de madera",
                "ENUM",
                "Wood_Finish",
                default_value="oak",
                options=[
                    {"value": "oak", "label": "Roble"},
                    {"value": "walnut", "label": "Nogal"},
                ],
            ),
        ],
    ),
    ProductSpec(
        code="INTERIOR_WIDE",
        name="Mesa amplia",
        description=f"Mesa de estudio amplia. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="MUEBLE_INTERIOR",
        template_id="interior-study",
        parameters=[
            ParamSpec(
                "table_width",
                "Ancho de la mesa",
                "NUMBER",
                "Table_Width",
                default_value=1600,
                min_value=_d("800"),
                max_value=_d("2000"),
                step_value=_d("10"),
                unit="mm",
            ),
            ParamSpec(
                "wood_finish",
                "Acabado de madera",
                "ENUM",
                "Wood_Finish",
                default_value="walnut",
                options=[
                    {"value": "oak", "label": "Roble"},
                    {"value": "walnut", "label": "Nogal"},
                ],
            ),
        ],
    ),
    # ---------------- Categoría: Mueble exterior ----------------
    ProductSpec(
        code="EXTERIOR_STUDY",
        name="Estudio de jardín",
        description=f"Estudio de jardín estándar. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="MUEBLE_EXTERIOR",
        template_id="exterior-study",
        parameters=[
            ParamSpec(
                "wall_length",
                "Largo de pared",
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
                "Estilo de techo",
                "ENUM",
                "Roof_Style",
                default_value="flat",
                options=[
                    {"value": "flat", "label": "Plano"},
                    {"value": "pitched", "label": "Inclinado"},
                ],
            ),
        ],
    ),
    ProductSpec(
        code="EXTERIOR_PERGOLA",
        name="Pérgola",
        description=f"Pérgola de jardín. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="MUEBLE_EXTERIOR",
        template_id="exterior-study",
        parameters=[
            ParamSpec(
                "wall_length",
                "Largo de pared",
                "NUMBER",
                "Wall_Length",
                default_value=4000,
                min_value=_d("2000"),
                max_value=_d("6000"),
                step_value=_d("50"),
                unit="mm",
            ),
            ParamSpec(
                "roof_style",
                "Estilo de techo",
                "ENUM",
                "Roof_Style",
                default_value="pitched",
                options=[
                    {"value": "flat", "label": "Plano"},
                    {"value": "pitched", "label": "Inclinado"},
                ],
            ),
        ],
    ),
    ProductSpec(
        code="EXTERIOR_GAZEBO",
        name="Glorieta",
        description=f"Glorieta de jardín. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="MUEBLE_EXTERIOR",
        template_id="exterior-study",
        parameters=[
            ParamSpec(
                "wall_length",
                "Largo de pared",
                "NUMBER",
                "Wall_Length",
                default_value=5000,
                min_value=_d("2000"),
                max_value=_d("6000"),
                step_value=_d("50"),
                unit="mm",
            ),
            ParamSpec(
                "roof_style",
                "Estilo de techo",
                "ENUM",
                "Roof_Style",
                default_value="pitched",
                options=[
                    {"value": "flat", "label": "Plano"},
                    {"value": "pitched", "label": "Inclinado"},
                ],
            ),
        ],
    ),
    # ---------------- Categoría: Caja musical ----------------
    ProductSpec(
        code="MUSIC_BOX_SMALL",
        name="Caja musical pequeña",
        description=f"Caja musical de madera, tamaño pequeño. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="CAJA_MUSICAL",
        template_id="music-box",
        parameters=[
            ParamSpec(
                "box_width",
                "Ancho de la caja",
                "NUMBER",
                "Box_Width",
                default_value=90,
                min_value=_d("80"),
                max_value=_d("200"),
                step_value=_d("5"),
                unit="mm",
            ),
            ParamSpec(
                "tune",
                "Melodía",
                "ENUM",
                "Tune",
                default_value="waltz",
                options=[
                    {"value": "waltz", "label": "Vals"},
                    {"value": "lullaby", "label": "Canción de cuna"},
                    {"value": "march", "label": "Marcha"},
                ],
            ),
            ParamSpec(
                "engraving",
                "Grabado",
                "BOOLEAN",
                "Has_Engraving",
                default_value=False,
                is_required=False,
            ),
        ],
    ),
    ProductSpec(
        code="MUSIC_BOX",
        name="Caja musical clásica",
        description=f"Caja musical de madera, tamaño mediano. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="CAJA_MUSICAL",
        template_id="music-box",
        parameters=[
            ParamSpec(
                "box_width",
                "Ancho de la caja",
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
                "Melodía",
                "ENUM",
                "Tune",
                default_value="waltz",
                options=[
                    {"value": "waltz", "label": "Vals"},
                    {"value": "lullaby", "label": "Canción de cuna"},
                    {"value": "march", "label": "Marcha"},
                ],
            ),
            ParamSpec(
                "engraving",
                "Grabado",
                "BOOLEAN",
                "Has_Engraving",
                default_value=False,
                is_required=False,
            ),
        ],
    ),
    ProductSpec(
        code="MUSIC_BOX_LARGE",
        name="Caja musical grande",
        description=f"Caja musical de madera, tamaño grande. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="CAJA_MUSICAL",
        template_id="music-box",
        parameters=[
            ParamSpec(
                "box_width",
                "Ancho de la caja",
                "NUMBER",
                "Box_Width",
                default_value=180,
                min_value=_d("80"),
                max_value=_d("200"),
                step_value=_d("5"),
                unit="mm",
            ),
            ParamSpec(
                "tune",
                "Melodía",
                "ENUM",
                "Tune",
                default_value="march",
                options=[
                    {"value": "waltz", "label": "Vals"},
                    {"value": "lullaby", "label": "Canción de cuna"},
                    {"value": "march", "label": "Marcha"},
                ],
            ),
            ParamSpec(
                "engraving",
                "Grabado",
                "BOOLEAN",
                "Has_Engraving",
                default_value=True,
                is_required=False,
            ),
        ],
    ),
    # ---------------- Categoría: Chasis dron ----------------
    ProductSpec(
        code="DRONE_CHASSIS",
        name="Chasis dron mediano",
        description=f"Chasis de cuadricóptero, tamaño mediano. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="CHASIS_DRON",
        template_id="drone-chassis",
        parameters=[
            ParamSpec(
                "arm_length",
                "Largo del brazo",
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
                "Número de brazos",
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
                "Material del chasis",
                "ENUM",
                "Frame_Material",
                default_value="carbon_fiber",
                options=[
                    {"value": "carbon_fiber", "label": "Fibra de carbono"},
                    {"value": "aluminium", "label": "Aluminio"},
                ],
            ),
        ],
    ),
    ProductSpec(
        code="DRONE_CHASSIS_LIGHT",
        name="Chasis dron ligero de carreras",
        description=f"Chasis de dron ligero para carreras. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="CHASIS_DRON",
        template_id="drone-chassis",
        parameters=[
            ParamSpec(
                "arm_length",
                "Largo del brazo",
                "NUMBER",
                "Arm_Length",
                default_value=180,
                min_value=_d("100"),
                max_value=_d("250"),
                step_value=_d("10"),
                unit="mm",
            ),
            ParamSpec(
                "arm_count",
                "Número de brazos",
                "INTEGER",
                "Arm_Count",
                default_value=4,
                min_value=_d("4"),
                max_value=_d("4"),
                step_value=_d("1"),
                is_required=False,
            ),
            ParamSpec(
                "frame_material",
                "Material del chasis",
                "ENUM",
                "Frame_Material",
                default_value="carbon_fiber",
                options=[
                    {"value": "carbon_fiber", "label": "Fibra de carbono"},
                    {"value": "aluminium", "label": "Aluminio"},
                ],
            ),
        ],
    ),
    ProductSpec(
        code="DRONE_CHASSIS_HEAVY",
        name="Chasis dron pesado de carga",
        description=f"Chasis de dron pesado para carga. {PLACEHOLDER_NOTE}",
        product_type="SELLABLE",
        category="CHASIS_DRON",
        template_id="drone-chassis",
        parameters=[
            ParamSpec(
                "arm_length",
                "Largo del brazo",
                "NUMBER",
                "Arm_Length",
                default_value=350,
                min_value=_d("250"),
                max_value=_d("400"),
                step_value=_d("10"),
                unit="mm",
            ),
            ParamSpec(
                "arm_count",
                "Número de brazos",
                "INTEGER",
                "Arm_Count",
                default_value=6,
                min_value=_d("6"),
                max_value=_d("8"),
                step_value=_d("2"),
                is_required=False,
            ),
            ParamSpec(
                "frame_material",
                "Material del chasis",
                "ENUM",
                "Frame_Material",
                default_value="aluminium",
                options=[
                    {"value": "carbon_fiber", "label": "Fibra de carbono"},
                    {"value": "aluminium", "label": "Aluminio"},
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
    product.category = spec.category or "PLACEHOLDER"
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


SYSTEM_USER_EMAIL = "system@marketplace.invalid"
# Placeholder prices and parameters apply from here, so any calculation date finds them.
SEED_EFFECTIVE_FROM = datetime(2000, 1, 1, tzinfo=UTC)
SEED_CURRENCY = "USD"


@dataclass(frozen=True)
class MaterialSpec:
    code: str
    name: str
    unit: str
    on_hand: Decimal
    lead_time_days: Decimal
    unit_price: Decimal


@dataclass(frozen=True)
class OperationSpec:
    product_code: str
    name: str
    operation_type: str
    duration_days: Decimal | None
    duration_source: str = "FIXED"
    materials: tuple[tuple[str, str], ...] = ()  # (material code, quantity formula)
    component_inputs: tuple[str, ...] = ()  # names of components of the owning product
    sequence_hint: int = 0
    condition_expr: str | None = None  # the operation exists only when this is true


MATERIALS: list[MaterialSpec] = [
    MaterialSpec("WOOD_TABLE", "Table wood (PLACEHOLDER)", "kg", _d("100"), _d("3"), _d("2.50")),
    MaterialSpec("WOOD_CHAIR", "Chair wood (PLACEHOLDER)", "kg", _d("0"), _d("2"), _d("3.00")),
    MaterialSpec("FASTENERS", "Fasteners (PLACEHOLDER)", "unit", _d("500"), _d("1"), _d("0.10")),
    MaterialSpec("WOOD_BOARD", "Tablero de madera (PLACEHOLDER)", "m2", _d("20"), _d("4"), _d("18.00")),
    MaterialSpec("VARNISH", "Barniz (PLACEHOLDER)", "l", _d("10"), _d("2"), _d("6.00")),
    MaterialSpec("TREATED_TIMBER", "Madera tratada (PLACEHOLDER)", "m", _d("120"), _d("5"), _d("4.50")),
    MaterialSpec("ROOF_PANEL", "Panel de techo (PLACEHOLDER)", "m2", _d("15"), _d("6"), _d("12.00")),
    MaterialSpec("ANCHOR", "Anclaje al suelo (PLACEHOLDER)", "unit", _d("40"), _d("2"), _d("1.50")),
    MaterialSpec("FINE_WOOD", "Madera fina para caja (PLACEHOLDER)", "kg", _d("5"), _d("3"), _d("9.00")),
    MaterialSpec(
        "MUSIC_MECHANISM", "Mecanismo musical (PLACEHOLDER)", "unit", _d("10"), _d("7"), _d("15.00")
    ),
    MaterialSpec("FRAME_PLATE", "Placa para chasis (PLACEHOLDER)", "m2", _d("2"), _d("5"), _d("60.00")),
    MaterialSpec(
        "DRONE_HARDWARE", "Tornillería de chasis (PLACEHOLDER)", "unit", _d("400"), _d("2"), _d("0.20")
    ),
]

OPERATIONS: list[OperationSpec] = [
    OperationSpec(
        "TABLE",
        "T1 Table fabrication",
        "FABRICATION",
        _d("5"),
        materials=(("WOOD_TABLE", "p.table_width * 0.01"),),
    ),
    OperationSpec("CHAIR", "C1 Chair fabrication", "FABRICATION", _d("3"), materials=(("WOOD_CHAIR", "4"),)),
    OperationSpec(
        "INTERIOR_STUDY",
        "F1 Final assembly",
        "ASSEMBLY",
        _d("1"),
        materials=(("FASTENERS", "16"),),
        component_inputs=("table", "chair"),
        sequence_hint=10,
    ),
    OperationSpec("INTERIOR_STUDY", "F2 Packaging", "PACKAGING", _d("1"), sequence_hint=20),
    OperationSpec(
        "INTERIOR_STUDY",
        "F3 Transportation",
        "TRANSPORTATION",
        None,
        duration_source="TRANSPORT_RATE",
        sequence_hint=30,
    ),
]
# (product code, predecessor name, successor name)
DEPENDENCIES: list[tuple[str, str, str]] = [
    ("INTERIOR_STUDY", "F1 Final assembly", "F2 Packaging"),
    ("INTERIOR_STUDY", "F2 Packaging", "F3 Transportation"),
]
# Names of the generic chain that earlier seed versions created for the 11 products below.
LEGACY_OPERATION_NAMES = ("Assembly (PLACEHOLDER)", "Packaging (PLACEHOLDER)", "Transportation (PLACEHOLDER)")


def _procedure(
    code: str,
    steps: list[OperationSpec],
    edges: list[tuple[str, str]],
) -> None:
    """Adds the operations of one product and its dependencies (predecessor name, successor name)."""
    assert all(step.product_code == code for step in steps)
    OPERATIONS.extend(steps)
    DEPENDENCIES.extend((code, before, after) for before, after in edges)


def _shipping(code: str, *, packaging_days: str = "1") -> list[OperationSpec]:
    return [
        OperationSpec(code, "Empaque", "PACKAGING", _d(packaging_days), sequence_hint=90),
        OperationSpec(
            code, "Transporte", "TRANSPORTATION", None, duration_source="TRANSPORT_RATE", sequence_hint=100
        ),
    ]


# Procedures of the other 11 sellable products, by category (PLACEHOLDER durations and formulas, to be
# replaced by the business). Each one is a DAG that ends in exactly one TRANSPORTATION after PACKAGING
# (rule V5). Material formulas read the product parameters, so a larger configuration needs more material
# and, when stock runs short, adds a procurement step: that is how the configuration changes the time.
# Parallel branches (for example the roof of the garden products) run at the same time, and conditional
# steps (engraving, arm reinforcement, balance check) only exist when their condition is true.

# ---- Mueble interior: cut boards, varnish, assemble.
for _code, _cut_days, _board_factor in (
    ("INTERIOR_COMPACT", "1", "0.0012"),
    ("INTERIOR_WIDE", "2", "0.0015"),
):
    _procedure(
        _code,
        [
            OperationSpec(
                _code,
                "Corte de tableros",
                "FABRICATION",
                _d(_cut_days),
                materials=(("WOOD_BOARD", f"p.table_width * {_board_factor}"),),
                sequence_hint=10,
            ),
            OperationSpec(
                _code,
                "Lijado y barnizado",
                "FABRICATION",
                _d("1"),
                materials=(("VARNISH", "p.table_width * 0.0005"),),
                sequence_hint=20,
            ),
            OperationSpec(
                _code, "Ensamble", "ASSEMBLY", _d("1"), materials=(("FASTENERS", "12"),), sequence_hint=30
            ),
            *_shipping(_code),
        ],
        [
            ("Corte de tableros", "Lijado y barnizado"),
            ("Lijado y barnizado", "Ensamble"),
            ("Ensamble", "Empaque"),
            ("Empaque", "Transporte"),
        ],
    )

# ---- Mueble exterior: the structure and the roof are made in parallel, then assembled and anchored.
for _code, _timber_factor, _cut_days, _assembly_days, _anchors in (
    ("EXTERIOR_STUDY", "0.008", "2", "2", "8"),
    ("EXTERIOR_PERGOLA", "0.006", "2", "2", "6"),
    ("EXTERIOR_GAZEBO", "0.010", "3", "3", "8"),
):
    _procedure(
        _code,
        [
            OperationSpec(
                _code,
                "Corte de vigas y postes",
                "FABRICATION",
                _d(_cut_days),
                materials=(("TREATED_TIMBER", f"p.wall_length * {_timber_factor}"),),
                sequence_hint=10,
            ),
            OperationSpec(
                _code,
                "Tratamiento para intemperie",
                "FABRICATION",
                _d("2"),
                materials=(("VARNISH", "p.wall_length * 0.001"),),
                sequence_hint=20,
            ),
            OperationSpec(
                _code,
                "Fabricación del techo",
                "FABRICATION",
                _d("2"),
                materials=(("ROOF_PANEL", "p.wall_length * 0.0025"),),
                sequence_hint=30,
            ),
            OperationSpec(
                _code,
                "Ensamble y anclaje",
                "ASSEMBLY",
                _d(_assembly_days),
                materials=(("ANCHOR", _anchors), ("FASTENERS", "60")),
                sequence_hint=40,
            ),
            *_shipping(_code, packaging_days="1"),
        ],
        [
            ("Corte de vigas y postes", "Tratamiento para intemperie"),
            ("Tratamiento para intemperie", "Ensamble y anclaje"),
            ("Fabricación del techo", "Ensamble y anclaje"),
            ("Ensamble y anclaje", "Empaque"),
            ("Empaque", "Transporte"),
        ],
    )

# ---- Caja musical: the box and the mechanism are prepared in parallel; engraving only when chosen.
for _code in ("MUSIC_BOX_SMALL", "MUSIC_BOX", "MUSIC_BOX_LARGE"):
    _procedure(
        _code,
        [
            OperationSpec(
                _code,
                "Corte y fresado de la caja",
                "FABRICATION",
                _d("1"),
                materials=(("FINE_WOOD", "p.box_width * 0.01"),),
                sequence_hint=10,
            ),
            OperationSpec(
                _code,
                "Grabado láser",
                "FABRICATION",
                _d("1"),
                condition_expr="p.engraving",
                sequence_hint=20,
            ),
            OperationSpec(
                _code,
                "Lacado",
                "FABRICATION",
                _d("1"),
                materials=(("VARNISH", "0.05"),),
                sequence_hint=30,
            ),
            OperationSpec(
                _code,
                "Afinación del mecanismo",
                "FABRICATION",
                _d("1"),
                materials=(("MUSIC_MECHANISM", "1"),),
                sequence_hint=40,
            ),
            OperationSpec(
                _code,
                "Montaje del mecanismo",
                "ASSEMBLY",
                _d("1"),
                materials=(("FASTENERS", "4"),),
                sequence_hint=50,
            ),
            *_shipping(_code),
        ],
        [
            ("Corte y fresado de la caja", "Grabado láser"),
            ("Grabado láser", "Lacado"),
            ("Lacado", "Montaje del mecanismo"),
            ("Afinación del mecanismo", "Montaje del mecanismo"),
            ("Montaje del mecanismo", "Empaque"),
            ("Empaque", "Transporte"),
        ],
    )

# ---- Chasis dron: CNC cut, reinforcement of long arms, assembly, balance check for 6 or more arms.
for _code, _cut_days in (("DRONE_CHASSIS", "1"), ("DRONE_CHASSIS_LIGHT", "1"), ("DRONE_CHASSIS_HEAVY", "2")):
    _procedure(
        _code,
        [
            OperationSpec(
                _code,
                "Corte CNC de placas",
                "FABRICATION",
                _d(_cut_days),
                materials=(("FRAME_PLATE", "0.04 + p.arm_count * p.arm_length * 0.00006"),),
                sequence_hint=10,
            ),
            OperationSpec(
                _code,
                "Refuerzo de brazos largos",
                "FABRICATION",
                _d("1"),
                condition_expr="p.arm_length > 300",
                sequence_hint=20,
            ),
            OperationSpec(
                _code,
                "Ensamble del chasis",
                "ASSEMBLY",
                _d("1"),
                materials=(("DRONE_HARDWARE", "p.arm_count * 4 + 8"),),
                sequence_hint=30,
            ),
            OperationSpec(
                _code,
                "Prueba de balance multirrotor",
                "ASSEMBLY",
                _d("1"),
                condition_expr="p.arm_count >= 6",
                sequence_hint=40,
            ),
            *_shipping(_code),
        ],
        [
            ("Corte CNC de placas", "Refuerzo de brazos largos"),
            ("Refuerzo de brazos largos", "Ensamble del chasis"),
            ("Ensamble del chasis", "Prueba de balance multirrotor"),
            ("Prueba de balance multirrotor", "Empaque"),
            ("Empaque", "Transporte"),
        ],
    )

# PLACEHOLDER pricing parameters. 0 means "not configured": quotations then carry pricing_configured=false.
PRICING_PARAMETERS: list[tuple[str, Decimal, str, str]] = [
    ("labor_rate_per_day.FABRICATION", _d("20"), "USD per day", "PLACEHOLDER labor rate"),
    ("labor_rate_per_day.ASSEMBLY", _d("20"), "USD per day", "PLACEHOLDER labor rate"),
    ("labor_rate_per_day.PACKAGING", _d("10"), "USD per day", "PLACEHOLDER labor rate"),
    ("overhead_percent", _d("0"), "percent", "PLACEHOLDER overhead"),
    ("margin_percent", _d("0"), "percent", "PLACEHOLDER margin"),
    ("tax_percent", _d("0"), "percent", "PLACEHOLDER tax"),
]


def _seed_admin(session: Session, settings: Settings) -> None:
    """Creates the admin user when both SEED_ADMIN_* values are set."""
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


def _author(session: Session) -> User:
    """The user recorded as ``created_by`` of prices and parameters: the first admin, else a system user.

    The system user is inactive and its password hash is random text that is not a valid hash, so no
    password can ever match it.
    """
    admin = session.scalar(
        select(User).where(User.role == "ADMIN").order_by(User.created_at, User.id).limit(1)
    )
    if admin is not None:
        return admin
    system = session.scalar(select(User).where(func.lower(User.email) == SYSTEM_USER_EMAIL))
    if system is None:
        system = User(
            name="System (PLACEHOLDER seed author)",
            email=SYSTEM_USER_EMAIL,
            password_hash="!unusable-" + secrets.token_hex(32),
            role="CUSTOMER",
            is_active=False,
        )
        session.add(system)
        session.flush()
    return system


def _seed_materials(session: Session, author: User) -> None:
    for spec in MATERIALS:
        material = session.scalar(select(Material).where(Material.code == spec.code))
        if material is None:
            material = Material(
                code=spec.code,
                name=spec.name,
                description=f"PLACEHOLDER material. {PLACEHOLDER_NOTE}",
                unit=spec.unit,
                on_hand_quantity=spec.on_hand,
                reserved_quantity=Decimal(0),
                procurement_lead_time_days=spec.lead_time_days,
                is_active=True,
            )
            session.add(material)
            session.flush()
        session.execute(
            pg_insert(MaterialPrice)
            .values(
                material_id=material.id,
                unit_price=spec.unit_price,
                currency=SEED_CURRENCY,
                effective_from=SEED_EFFECTIVE_FROM,
                created_by=author.id,
                note="PLACEHOLDER price",
            )
            .on_conflict_do_nothing(constraint="material_prices_material_id_effective_from_key")
        )


def _seed_rates_and_parameters(session: Session, author: User) -> None:
    rate = session.scalar(
        select(TransportRate).where(TransportRate.country_code == "CO", TransportRate.region_code.is_(None))
    )
    if rate is None:
        session.add(
            TransportRate(
                country_code="CO",
                region_code=None,
                duration_days=_d("3"),
                price=_d("15.00"),
                currency=SEED_CURRENCY,
                is_active=True,
            )
        )
    for key, value, unit, description in PRICING_PARAMETERS:
        session.execute(
            pg_insert(PricingParameter)
            .values(
                key=key,
                value=value,
                unit=unit,
                description=description,
                effective_from=SEED_EFFECTIVE_FROM,
                created_by=author.id,
            )
            .on_conflict_do_nothing(constraint="pricing_parameters_key_effective_from_key")
        )


def _remove_legacy_operations(session: Session, products: dict[str, Product]) -> None:
    """Deletes the generic chain earlier seeds gave the 11 products (their procedures replace it).

    Left in place, those operations would add a second terminal to every product (rule V5). Deleting an
    operation cascades to its dependencies and material links. Quotations keep their own snapshot, so
    nothing else references these rows.
    """
    codes = {spec.product_code for spec in OPERATIONS} - {"TABLE", "CHAIR", "INTERIOR_STUDY"}
    ids = [products[code].id for code in codes if code in products]
    for row in session.scalars(
        select(ProductionOperation).where(
            ProductionOperation.product_id.in_(ids), ProductionOperation.name.in_(LEGACY_OPERATION_NAMES)
        )
    ):
        session.delete(row)
    session.flush()


def _seed_operations(session: Session) -> None:
    products = {p.code: p for p in session.scalars(select(Product))}
    materials = {m.code: m for m in session.scalars(select(Material))}
    _remove_legacy_operations(session, products)
    operations: dict[tuple[str, str], ProductionOperation] = {}
    for spec in OPERATIONS:
        product = products[spec.product_code]
        row = session.scalar(
            select(ProductionOperation).where(
                ProductionOperation.product_id == product.id, ProductionOperation.name == spec.name
            )
        )
        if row is None:
            row = ProductionOperation(product_id=product.id, name=spec.name)
            session.add(row)
        row.operation_type = spec.operation_type
        row.duration_source = spec.duration_source
        row.duration_days = spec.duration_days
        row.condition_expr = spec.condition_expr
        row.sequence_hint = spec.sequence_hint
        row.is_active = True
        session.flush()
        operations[(spec.product_code, spec.name)] = row

        for material_code, formula in spec.materials:
            link = session.scalar(
                select(OperationMaterial).where(
                    OperationMaterial.operation_id == row.id,
                    OperationMaterial.material_id == materials[material_code].id,
                )
            )
            if link is None:
                link = OperationMaterial(operation_id=row.id, material_id=materials[material_code].id)
                session.add(link)
            link.quantity_formula = formula
        for component_name in spec.component_inputs:
            component = session.scalar(
                select(ProductComponent).where(
                    ProductComponent.parent_product_id == product.id, ProductComponent.name == component_name
                )
            )
            assert component is not None, f"component {component_name} of {spec.product_code} is not seeded"
            exists = session.scalar(
                select(OperationComponentInput.id).where(
                    OperationComponentInput.operation_id == row.id,
                    OperationComponentInput.product_component_id == component.id,
                )
            )
            if exists is None:
                session.add(OperationComponentInput(operation_id=row.id, product_component_id=component.id))
    for product_code, predecessor, successor in DEPENDENCIES:
        pred, succ = operations[(product_code, predecessor)], operations[(product_code, successor)]
        exists = session.scalar(
            select(OperationDependency.id).where(
                OperationDependency.predecessor_operation_id == pred.id,
                OperationDependency.successor_operation_id == succ.id,
            )
        )
        if exists is None:
            session.add(OperationDependency(predecessor_operation_id=pred.id, successor_operation_id=succ.id))
    session.flush()


def seed_sample_data(session: Session, settings: Settings) -> None:
    """Development and test only: admin user (when configured) and the PLACEHOLDER master data."""
    if settings.APP_ENV not in SAMPLE_DATA_ENVIRONMENTS:
        raise SeedError("Sample data is only allowed when APP_ENV is development or test.")
    _seed_admin(session, settings)
    author = _author(session)
    _seed_materials(session, author)
    _seed_rates_and_parameters(session, author)
    _seed_operations(session)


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
