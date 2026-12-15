"""Idempotent seed. Run with ``python -m scripts.seed`` (or ``uv run python -m scripts.seed``).

Reference data (every environment): the product catalog (products and parameter definitions). Sample data
(only when ``APP_ENV`` is ``development`` or ``test``): an admin user from ``SEED_ADMIN_EMAIL`` and
``SEED_ADMIN_PASSWORD`` when both are set. No sample customer.

EVERY catalog value below is a PLACEHOLDER: no real product data exists yet. The values are
illustrative and must be replaced by the business before any real use.

Sample master data (development and test only, also PLACEHOLDER): materials with stock and lead times,
prices, a procedure (operations, dependencies and material formulas) for each sellable product, a transport
rate for CO and pricing parameters. The formulas of the 3D products read the ENUM options as booleans
(``p.<parameter>_<option>``). Stock, prices, rates and parameters are created when missing and never
overwritten (they belong to the admin once they exist). Operations and their links follow the seed values
like the catalog does.

Rows are upserted by ``code`` (products), ``(product, name)`` (parameters, components) or email
(admin), so running the seed twice creates no duplicates. A row that exists is updated to the values
below; rows that are not listed here are left alone. An existing admin account is never modified.
"""

import argparse
import logging
import secrets
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased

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
    # ---------------- Categoría: Mueble interior ----------------
    # One product per template (CONTRATO_CATALOGO_3D.md section 4). Values, labels and descriptions come from
    # the generator of the cad-worker repo (tools/model-generators/interior: PARAMETERS, PARAMETER_LABELS,
    # OPTION_LABELS). The same domain is kept in tests/fixtures/catalog_domains.json (see the README).
    ProductSpec(
        code="INTERIOR_DESK_3D",
        name="Escritorio de estudio con silla",
        description=(
            "Escritorio con su silla para estudiar o trabajar en casa con comodidad. Eliges el ancho, "
            "si lleva cajón y el acabado de la madera. Se fabrica con materiales de buena calidad "
            "y acabados cuidados."
        ),
        product_type="SELLABLE",
        category="MUEBLE_INTERIOR",
        template_id="interior-study",
        parameters=[
            # Free measurements (cm): the user picks the exact size and the GLB is built on demand
            # (interior generator NUMERIC_PARAMETERS largo=(80,200,1) ancho=(40,100,1), DEFAULT_LARGO=160,
            # DEFAULT_ANCHO=60). largo is the desk width (X), ancho the depth / fondo (Y).
            ParamSpec(
                "largo",
                "Ancho del escritorio",
                "NUMBER",
                "Largo",
                default_value=160,
                min_value=_d("80"),
                max_value=_d("200"),
                step_value=_d("1"),
                unit="cm",
            ),
            ParamSpec(
                "ancho",
                "Fondo del escritorio",
                "NUMBER",
                "Ancho",
                default_value=60,
                min_value=_d("40"),
                max_value=_d("100"),
                step_value=_d("1"),
                unit="cm",
            ),
            ParamSpec(
                "cajon",
                "Cajón",
                "ENUM",
                "Cajon",
                default_value="sin",
                options=[
                    {"value": "sin", "label": "Sin cajón"},
                    {"value": "con", "label": "Con cajón"},
                ],
            ),
            ParamSpec(
                "acabado",
                "Acabado",
                "ENUM",
                "Acabado",
                default_value="roble",
                options=[
                    {"value": "roble", "label": "Roble"},
                    {"value": "nogal", "label": "Nogal"},
                    {"value": "blanco", "label": "Blanco"},
                ],
            ),
        ],
    ),
    # ---------------- Categoría: Mueble exterior ----------------
    # One product per template (CONTRATO_CATALOGO_3D.md section 4): the customer options are ENUM parameters.
    # The option values are strings and exactly those of the 3D catalog manifest.
    ProductSpec(
        code="EXTERIOR_TABLE_3D",
        name="Mesa con bancas y sombrilla",
        description=(
            "Mesa con bancas y sombrilla opcional para reunir a la familia y los amigos al aire libre. "
            "Eliges la forma, la capacidad y el acabado. Se fabrica con materiales tratados "
            "para resistir la intemperie."
        ),
        product_type="SELLABLE",
        category="MUEBLE_EXTERIOR",
        template_id="exterior-study",
        parameters=[
            ParamSpec(
                "forma",
                "Forma de la mesa",
                "ENUM",
                "Forma",
                default_value="rectangular",
                options=[
                    {"value": "rectangular", "label": "Rectangular"},
                    {"value": "hexagonal", "label": "Hexagonal"},
                ],
            ),
            ParamSpec(
                "capacidad",
                "Capacidad",
                "ENUM",
                "Capacidad",
                default_value="6",
                options=[
                    {"value": "4", "label": "4 personas"},
                    {"value": "6", "label": "6 personas"},
                    {"value": "8", "label": "8 personas"},
                ],
            ),
            ParamSpec(
                "sombrilla",
                "Sombrilla",
                "ENUM",
                "Sombrilla",
                default_value="abierta",
                options=[
                    {"value": "ninguna", "label": "Sin sombrilla"},
                    {"value": "abierta", "label": "Sombrilla abierta"},
                    {"value": "cerrada", "label": "Sombrilla cerrada"},
                ],
            ),
            ParamSpec(
                "acabado",
                "Acabado",
                "ENUM",
                "Acabado",
                default_value="madera",
                options=[
                    {"value": "madera", "label": "Madera"},
                    {"value": "acero", "label": "Acero"},
                ],
            ),
            # Free measurements (cm): the user picks the exact size and the GLB is built on demand
            # (exterior generator NUMERIC_PARAMETERS largo=(120,300,1) ancho=(90,200,1)). They are optional:
            # without them the size is derived from capacidad. largo is the table length (X), ancho the
            # width (Y).
            ParamSpec(
                "largo",
                "Largo de la mesa",
                "NUMBER",
                "Largo",
                default_value=200,
                min_value=_d("120"),
                max_value=_d("300"),
                step_value=_d("1"),
                unit="cm",
                is_required=False,
            ),
            ParamSpec(
                "ancho",
                "Ancho de la mesa",
                "NUMBER",
                "Ancho",
                default_value=120,
                min_value=_d("90"),
                max_value=_d("200"),
                step_value=_d("1"),
                unit="cm",
                is_required=False,
            ),
        ],
    ),
    # ---------------- Categoría: Caja musical ----------------
    ProductSpec(
        code="MUSIC_BOX_3D",
        name="Caja musical",
        description=(
            "Caja musical de madera, un regalo para guardar recuerdos. Eliges el diseño de la tapa "
            "y el tamaño. Se arma y se afina con cuidado, con materiales de buena calidad."
        ),
        product_type="SELLABLE",
        category="CAJA_MUSICAL",
        template_id="music-box",
        parameters=[
            ParamSpec(
                "diseno",
                "Diseño",
                "ENUM",
                "Diseno",
                default_value="abanico",
                options=[
                    {"value": "abanico", "label": "Abanico"},
                    {"value": "floral", "label": "Floral"},
                    {"value": "llamas", "label": "Llamas"},
                    {"value": "mandala", "label": "Mandala"},
                    {"value": "rombos", "label": "Rombos"},
                ],
            ),
            ParamSpec(
                "tamano",
                "Tamaño",
                "ENUM",
                "Tamano",
                default_value="mediano",
                options=[
                    {"value": "pequeno", "label": "Pequeña (110 x 80 x 65 mm)"},
                    {"value": "mediano", "label": "Mediana (150 x 110 x 85 mm)"},
                    {"value": "grande", "label": "Grande (200 x 140 x 105 mm)"},
                ],
            ),
        ],
    ),
    # ---------------- Categoría: Chasis dron ----------------
    ProductSpec(
        code="DRONE_CHASSIS",
        name="Chasis dron mediano",
        description=(
            "Estructura de tamaño mediano para armar tu dron de uso general. "
            "Se fabrica con materiales livianos y resistentes."
        ),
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
        description=(
            "Estructura ligera para drones de carreras, pensada para volar rápido. "
            "Se fabrica con materiales livianos y resistentes."
        ),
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
        description=(
            "Estructura reforzada para drones que llevan carga. "
            "Se fabrica con materiales resistentes, pensada para soportar el peso."
        ),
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


# Products replaced by the 3D catalog products. They are kept (quotations may reference them) but hidden from
# the public endpoints: is_active=false. Their parameters and operations stay as they are.
RETIRED_PRODUCT_CODES: tuple[str, ...] = (
    "INTERIOR_STUDY",
    "INTERIOR_COMPACT",
    "INTERIOR_WIDE",
    "TABLE",
    "CHAIR",
    "EXTERIOR_STUDY",
    "EXTERIOR_PERGOLA",
    "EXTERIOR_GAZEBO",
    "MUSIC_BOX_SMALL",
    "MUSIC_BOX",
    "MUSIC_BOX_LARGE",
)


def _upsert_product(session: Session, spec: ProductSpec) -> Product:
    """Creates the product complete, or refreshes only its technical fields.

    Field policy for an existing product: ``inventor_template_id``, ``inventor_template_version`` and
    ``product_type`` follow the seed (they link the row to the 3D model). ``name``, ``description``,
    ``category`` and ``is_active`` are decisions of the team (admin API) and are never touched here.
    Retirement is the only exception, see ``retire_products``.
    """
    product = session.scalar(select(Product).where(Product.code == spec.code))
    if product is None:
        product = Product(
            code=spec.code,
            name=spec.name,
            description=spec.description,
            category=spec.category or "PLACEHOLDER",
            is_active=True,
        )
        session.add(product)
    product.product_type = spec.product_type
    product.inventor_template_id = spec.template_id
    product.inventor_template_version = TEMPLATE_VERSION if spec.template_id else None
    session.flush()
    return product


def _merge_missing_options(
    existing: list[dict[str, str]] | None, wanted: list[dict[str, str]] | None
) -> list[dict[str, str]] | None:
    """The existing options untouched, plus the wanted ones whose ``value`` is not there yet."""
    if wanted is None:
        return existing
    merged = [dict(option) for option in existing or []]
    known = {option.get("value") for option in merged}
    merged.extend(dict(option) for option in wanted if option["value"] not in known)
    return merged


def _upsert_parameter(
    session: Session, product: Product, order: int, spec: ParamSpec, *, refresh: bool = False
) -> None:
    """Creates the parameter complete, or refreshes only what the 3D model needs.

    Field policy for an existing parameter: ``inventor_parameter_name`` follows the seed and option values
    the seed lists but the row lacks are appended (a new 3D value). Everything else (``display_name``,
    option labels and order, ``default_value``, ``min_value``, ``max_value``, ``step_value``, ``unit``,
    ``is_required``, ``display_order``) is left as it is. ``refresh=True`` (CLI ``--refresh-parameters``)
    is the explicit way to reset every field of the seed's parameters to the seed values.
    """
    row = session.scalar(
        select(ProductParameter).where(
            ProductParameter.product_id == product.id, ProductParameter.name == spec.name
        )
    )
    if row is None:
        row = ProductParameter(product_id=product.id, name=spec.name)
        session.add(row)
        refresh = True
    if refresh:
        row.display_name = spec.display_name
        row.data_type = spec.data_type
        row.default_value = spec.default_value
        row.min_value = spec.min_value
        row.max_value = spec.max_value
        row.step_value = spec.step_value
        row.unit = spec.unit
        row.options = spec.options
        row.is_required = spec.is_required
        row.display_order = order
    elif row.data_type == "ENUM":
        merged = _merge_missing_options(row.options, spec.options)
        if merged != row.options:
            row.options = merged
    row.inventor_parameter_name = spec.inventor_parameter_name


def _upsert_component(session: Session, parent: Product, component: Product, spec: ComponentSpec) -> None:
    row = session.scalar(
        select(ProductComponent).where(
            ProductComponent.parent_product_id == parent.id, ProductComponent.name == spec.name
        )
    )
    if row is None:
        row = ProductComponent(parent_product_id=parent.id, name=spec.name, is_active=True)
        session.add(row)
    row.component_product_id = component.id
    row.quantity_formula = spec.quantity_formula


def seed_reference_data(session: Session, *, refresh_parameters: bool = False) -> None:
    """Catalog products, parameter definitions and components (PLACEHOLDER values).

    Existing rows keep what people edited (see ``_upsert_product`` and ``_upsert_parameter``).
    ``refresh_parameters`` resets the parameters of the seed's products to the seed values.
    """
    by_code: dict[str, Product] = {}
    for spec in CATALOG:
        product = _upsert_product(session, spec)
        by_code[spec.code] = product
        for order, param in enumerate(spec.parameters, start=1):
            _upsert_parameter(session, product, order * 10, param, refresh=refresh_parameters)
        for comp in spec.components:
            _upsert_component(session, product, by_code[comp.component_code], comp)
    retire_products(session)
    session.flush()


def retire_products(session: Session) -> None:
    """Marks the retired products inactive. Idempotent, never deletes, ignores codes that do not exist."""
    for product in session.scalars(select(Product).where(Product.code.in_(RETIRED_PRODUCT_CODES))):
        product.is_active = False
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
    MaterialSpec("STEEL_TUBE", "Tubo de acero (PLACEHOLDER)", "m", _d("80"), _d("6"), _d("6.50")),
    MaterialSpec(
        "ANTICORROSIVE_PAINT", "Pintura anticorrosiva (PLACEHOLDER)", "l", _d("10"), _d("3"), _d("11.00")
    ),
    MaterialSpec("UMBRELLA_RIB", "Varilla de sombrilla (PLACEHOLDER)", "unit", _d("40"), _d("4"), _d("2.00")),
    MaterialSpec("CANOPY_FABRIC", "Tela de sombrilla (PLACEHOLDER)", "m2", _d("20"), _d("5"), _d("7.00")),
    MaterialSpec("UMBRELLA_POLE", "Mástil de sombrilla (PLACEHOLDER)", "unit", _d("8"), _d("5"), _d("14.00")),
    MaterialSpec("SOLID_WOOD", "Madera maciza (PLACEHOLDER)", "m", _d("60"), _d("4"), _d("6.00")),
    MaterialSpec("OAK_VENEER", "Chapa de roble (PLACEHOLDER)", "m2", _d("10"), _d("5"), _d("30.00")),
    MaterialSpec("WALNUT_VENEER", "Chapa de nogal (PLACEHOLDER)", "m2", _d("10"), _d("5"), _d("42.00")),
    MaterialSpec("WHITE_LAMINATE", "Laminado blanco (PLACEHOLDER)", "m2", _d("10"), _d("3"), _d("14.00")),
    MaterialSpec("DRAWER_RUNNER", "Par de correderas (PLACEHOLDER)", "unit", _d("20"), _d("5"), _d("8.00")),
    MaterialSpec("DRAWER_HANDLE", "Tirador de cajón (PLACEHOLDER)", "unit", _d("20"), _d("3"), _d("2.50")),
    MaterialSpec(
        "UPHOLSTERY_FABRIC", "Tela de tapicería (PLACEHOLDER)", "m2", _d("10"), _d("4"), _d("10.00")
    ),
    MaterialSpec("FRAME_PLATE", "Placa para chasis (PLACEHOLDER)", "m2", _d("2"), _d("5"), _d("60.00")),
    MaterialSpec(
        "DRONE_HARDWARE", "Tornillería de chasis (PLACEHOLDER)", "unit", _d("400"), _d("2"), _d("0.20")
    ),
]

OPERATIONS: list[OperationSpec] = []
# (product code, predecessor name, successor name)
DEPENDENCIES: list[tuple[str, str, str]] = []
# Names of the generic chain that earlier seed versions created for the sellable products below.
LEGACY_OPERATION_NAMES = ("Assembly (PLACEHOLDER)", "Packaging (PLACEHOLDER)", "Transportation (PLACEHOLDER)")
# Operations and links that an earlier version of the seed created for the 3D products and that the
# current procedures replace. Only these are deleted: steps an admin added by hand are left alone.
STALE_OPERATIONS: tuple[tuple[str, str], ...] = (
    ("MUSIC_BOX_3D", "Corte y fresado de la caja"),
    ("MUSIC_BOX_3D", "Grabado láser del diseño"),
)
STALE_DEPENDENCIES: tuple[tuple[str, str, str], ...] = (
    ("EXTERIOR_TABLE_3D", "Corte de vigas y tableros", "Tratamiento para intemperie"),
)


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


# Procedures of the sellable products (PLACEHOLDER durations and formulas, to be replaced by the business).
# Each one is a DAG that ends in exactly one TRANSPORTATION after PACKAGING (rule V5).
#
# ENUM options are booleans in the formulas: ``p.<parameter>_<option>`` is true for the chosen option and
# false for the others (README, "ENUM options in formulas"). A boolean counts as 1 or 0 in arithmetic, so a
# quantity can be a sum of ``p.option * amount`` terms, and a condition can be ``p.option`` or
# ``not (p.a or p.b)``. A step that only exists for some options has a condition; when it is false the step
# disappears and its neighbours are joined, so a configuration changes the materials, the labor days and
# the length of the critical path.

# ---- Mueble exterior. Capacity in people, the same for every option of ``capacidad``.
_PEOPLE = "(4 * p.capacidad_4 + 6 * p.capacidad_6 + 8 * p.capacidad_8)"
_HEXAGON = "p.forma_hexagonal"  # 1 for the hexagonal table: more legs and mitre cuts
_WITH_UMBRELLA = "(1 - p.sombrilla_ninguna)"  # 1 when there is an umbrella (abierta or cerrada)
_EXTERIOR = "EXTERIOR_TABLE_3D"
_procedure(
    _EXTERIOR,
    [
        OperationSpec(
            _EXTERIOR,
            "Corte de vigas y tableros",
            "FABRICATION",
            _d("2"),
            materials=(("TREATED_TIMBER", f"(6 + 2.5 * {_PEOPLE}) * (1 + 0.15 * {_HEXAGON})"),),
            sequence_hint=10,
            condition_expr="p.acabado_madera",
        ),
        OperationSpec(
            _EXTERIOR,
            "Corte y soldadura de tubos",
            "FABRICATION",
            _d("3"),
            materials=(
                ("STEEL_TUBE", f"(5 + 2 * {_PEOPLE}) * (1 + 0.15 * {_HEXAGON})"),
                ("TREATED_TIMBER", f"0.6 * {_PEOPLE}"),  # slats of the seats and the top
            ),
            sequence_hint=12,
            condition_expr="p.acabado_acero",
        ),
        OperationSpec(
            _EXTERIOR,
            "Cortes a inglete del hexágono",
            "FABRICATION",
            _d("1"),
            sequence_hint=14,
            condition_expr="p.forma_hexagonal",
        ),
        OperationSpec(
            _EXTERIOR,
            "Tratamiento para intemperie",
            "FABRICATION",
            _d("2"),
            materials=(("VARNISH", f"0.25 * {_PEOPLE} * (1 + 0.15 * {_HEXAGON})"),),
            sequence_hint=20,
            condition_expr="p.acabado_madera",
        ),
        OperationSpec(
            _EXTERIOR,
            "Pintura anticorrosiva",
            "FABRICATION",
            _d("1"),
            materials=(("ANTICORROSIVE_PAINT", f"0.15 * {_PEOPLE}"),),
            sequence_hint=22,
            condition_expr="p.acabado_acero",
        ),
        OperationSpec(
            _EXTERIOR,
            "Fabricación de la sombrilla",
            "FABRICATION",
            _d("2"),
            materials=(
                ("UMBRELLA_RIB", "8"),
                ("CANOPY_FABRIC", "3 * p.capacidad_4 + 4 * p.capacidad_6 + 5 * p.capacidad_8"),
                ("UMBRELLA_POLE", "1"),
            ),
            sequence_hint=30,
            condition_expr="not p.sombrilla_ninguna",
        ),
        OperationSpec(
            _EXTERIOR,
            "Ensamble de bancas adicionales",
            "ASSEMBLY",
            _d("1"),
            materials=(("FASTENERS", "16"),),
            sequence_hint=35,
            condition_expr="p.capacidad_8",
        ),
        OperationSpec(
            _EXTERIOR,
            "Ensamble y anclaje",
            "ASSEMBLY",
            _d("2"),
            materials=(
                ("ANCHOR", f"4 + 2 * {_HEXAGON} + {_WITH_UMBRELLA}"),
                ("FASTENERS", f"20 + 10 * {_PEOPLE} + 8 * {_WITH_UMBRELLA}"),
            ),
            sequence_hint=40,
        ),
        *_shipping(_EXTERIOR),
    ],
    [
        ("Corte de vigas y tableros", "Cortes a inglete del hexágono"),
        ("Corte y soldadura de tubos", "Cortes a inglete del hexágono"),
        ("Cortes a inglete del hexágono", "Tratamiento para intemperie"),
        ("Cortes a inglete del hexágono", "Pintura anticorrosiva"),
        ("Tratamiento para intemperie", "Ensamble de bancas adicionales"),
        ("Pintura anticorrosiva", "Ensamble de bancas adicionales"),
        ("Ensamble de bancas adicionales", "Ensamble y anclaje"),
        ("Fabricación de la sombrilla", "Ensamble y anclaje"),
        ("Ensamble y anclaje", "Empaque"),
        ("Empaque", "Transporte"),
    ],
)

# ---- Caja musical: the box is cut by size, the lid is engraved (more time for the detailed designs), the
# mechanism is prepared in parallel and everything is assembled.
_MUSIC_BOX = "MUSIC_BOX_3D"
_BOX_SIZES = (  # (option, label, days, kg of wood)
    ("pequeno", "pequeña", "0.5", "0.6"),
    ("mediano", "mediana", "1", "1.2"),
    ("grande", "grande", "1.5", "2.2"),
)
_DETAILED_DESIGNS = "p.diseno_llamas or p.diseno_mandala"
_ENGRAVINGS = ("Grabado láser (diseño sencillo)", "Grabado láser (diseño detallado)")
_CUT_TO_ENGRAVING = [
    (f"Corte y fresado ({label})", engraving) for _, label, _, _ in _BOX_SIZES for engraving in _ENGRAVINGS
]
_VARNISH_BY_SIZE = "0.03 * p.tamano_pequeno + 0.05 * p.tamano_mediano + 0.09 * p.tamano_grande"
_procedure(
    _MUSIC_BOX,
    [
        *(
            OperationSpec(
                _MUSIC_BOX,
                f"Corte y fresado ({label})",
                "FABRICATION",
                _d(days),
                materials=(("FINE_WOOD", wood),),
                sequence_hint=10,
                condition_expr=f"p.tamano_{option}",
            )
            for option, label, days, wood in _BOX_SIZES
        ),
        OperationSpec(
            _MUSIC_BOX,
            "Grabado láser (diseño sencillo)",
            "FABRICATION",
            _d("1"),
            sequence_hint=20,
            condition_expr=f"not ({_DETAILED_DESIGNS})",
        ),
        OperationSpec(
            _MUSIC_BOX,
            "Grabado láser (diseño detallado)",
            "FABRICATION",
            _d("2"),
            sequence_hint=22,
            condition_expr=_DETAILED_DESIGNS,
        ),
        OperationSpec(
            _MUSIC_BOX,
            "Lacado",
            "FABRICATION",
            _d("1"),
            materials=(("VARNISH", _VARNISH_BY_SIZE),),
            sequence_hint=30,
        ),
        OperationSpec(
            _MUSIC_BOX,
            "Afinación del mecanismo",
            "FABRICATION",
            _d("1"),
            materials=(("MUSIC_MECHANISM", "1"),),
            sequence_hint=40,
        ),
        OperationSpec(
            _MUSIC_BOX,
            "Montaje del mecanismo",
            "ASSEMBLY",
            _d("1"),
            materials=(("FASTENERS", "4 + 2 * p.tamano_grande"),),
            sequence_hint=50,
        ),
        *_shipping(_MUSIC_BOX),
    ],
    [
        *_CUT_TO_ENGRAVING,
        ("Grabado láser (diseño sencillo)", "Lacado"),
        ("Grabado láser (diseño detallado)", "Lacado"),
        ("Lacado", "Montaje del mecanismo"),
        ("Afinación del mecanismo", "Montaje del mecanismo"),
        ("Montaje del mecanismo", "Empaque"),
        ("Empaque", "Transporte"),
    ],
)

# ---- Escritorio de estudio con silla. ``largo`` is the desk width in cm (NUMBER, 80..200, free measure);
# ``_WIDTH_M`` is that width in metres.
_WIDTH_M = "(p.largo / 100)"
_DESK = "INTERIOR_DESK_3D"
_procedure(
    _DESK,
    [
        OperationSpec(
            _DESK,
            "Corte de tablero y largueros",
            "FABRICATION",
            _d("1"),
            materials=(
                ("WOOD_BOARD", f"0.6 * {_WIDTH_M}"),  # top: width x 600 mm
                ("SOLID_WOOD", f"3.86 + {_WIDTH_M}"),  # 4 legs of 715 mm and the rails
            ),
            sequence_hint=10,
        ),
        OperationSpec(
            _DESK,
            "Refuerzo central del tablero",
            "FABRICATION",
            _d("0.5"),
            materials=(("SOLID_WOOD", "0.8"),),
            sequence_hint=12,
            condition_expr="p.largo >= 160",  # a wide desk (>= 160 cm) gets a central reinforcement
        ),
        OperationSpec(
            _DESK,
            "Acabado de la superficie",
            "FABRICATION",
            _d("1"),
            materials=(
                ("OAK_VENEER", f"p.acabado_roble * 0.6 * {_WIDTH_M}"),
                ("WALNUT_VENEER", f"p.acabado_nogal * 0.6 * {_WIDTH_M}"),
                ("WHITE_LAMINATE", f"p.acabado_blanco * 0.6 * {_WIDTH_M}"),
                ("VARNISH", f"(p.acabado_roble + p.acabado_nogal) * 0.2 * {_WIDTH_M}"),
            ),
            sequence_hint=20,
        ),
        OperationSpec(
            _DESK,
            "Fabricación de la cajonera",
            "FABRICATION",
            _d("1.5"),
            materials=(("WOOD_BOARD", "0.9"),),  # drawer unit 300 x 500 x 170 mm with its front
            sequence_hint=25,
            condition_expr="p.cajon_con",
        ),
        OperationSpec(
            _DESK,
            "Fabricación de la silla",
            "FABRICATION",
            _d("1"),
            materials=(("STEEL_TUBE", "2.4"), ("UPHOLSTERY_FABRIC", "0.6"), ("WOOD_BOARD", "0.3")),
            sequence_hint=28,
        ),
        OperationSpec(
            _DESK,
            "Ensamble del escritorio y la silla",
            "ASSEMBLY",
            _d("1"),
            materials=(("FASTENERS", "24"),),
            sequence_hint=40,
        ),
        OperationSpec(
            _DESK,
            "Instalación del cajón y el tirador",
            "ASSEMBLY",
            _d("0.5"),
            materials=(("DRAWER_RUNNER", "1"), ("DRAWER_HANDLE", "1"), ("FASTENERS", "12")),
            sequence_hint=45,
            condition_expr="p.cajon_con",
        ),
        *_shipping(_DESK),
    ],
    [
        ("Corte de tablero y largueros", "Refuerzo central del tablero"),
        ("Refuerzo central del tablero", "Acabado de la superficie"),
        ("Acabado de la superficie", "Ensamble del escritorio y la silla"),
        ("Fabricación de la cajonera", "Instalación del cajón y el tirador"),
        ("Fabricación de la silla", "Ensamble del escritorio y la silla"),
        ("Ensamble del escritorio y la silla", "Instalación del cajón y el tirador"),
        ("Instalación del cajón y el tirador", "Empaque"),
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
    """Deletes the generic chain earlier seeds gave the 7 products (their procedures replace it).

    Left in place, those operations would add a second terminal to every product (rule V5). Deleting an
    operation cascades to its dependencies and material links. Quotations keep their own snapshot, so
    nothing else references these rows.
    """
    codes = {spec.product_code for spec in OPERATIONS}
    ids = [products[code].id for code in codes if code in products]
    for row in session.scalars(
        select(ProductionOperation).where(
            ProductionOperation.product_id.in_(ids), ProductionOperation.name.in_(LEGACY_OPERATION_NAMES)
        )
    ):
        session.delete(row)
    session.flush()


def _remove_stale_steps(session: Session, products: dict[str, Product]) -> None:
    """Deletes the steps and links listed in ``STALE_OPERATIONS`` and ``STALE_DEPENDENCIES``."""
    for code, name in STALE_OPERATIONS:
        product = products.get(code)
        if product is None:
            continue
        for row in session.scalars(
            select(ProductionOperation).where(
                ProductionOperation.product_id == product.id, ProductionOperation.name == name
            )
        ):
            session.delete(row)
    session.flush()
    for code, predecessor, successor in STALE_DEPENDENCIES:
        product = products.get(code)
        if product is None:
            continue
        pred = aliased(ProductionOperation)
        succ = aliased(ProductionOperation)
        for link in session.scalars(
            select(OperationDependency)
            .join(pred, OperationDependency.predecessor_operation_id == pred.id)
            .join(succ, OperationDependency.successor_operation_id == succ.id)
            .where(
                pred.product_id == product.id,
                succ.product_id == product.id,
                pred.name == predecessor,
                succ.name == successor,
            )
        ):
            session.delete(link)
    session.flush()


def _seed_operations(
    session: Session,
    operation_specs: Sequence[OperationSpec] | None = None,
    dependency_specs: Sequence[tuple[str, str, str]] | None = None,
) -> None:
    """Upserts the operations, their materials and the links (the module lists unless others are given)."""
    operation_specs = OPERATIONS if operation_specs is None else operation_specs
    dependency_specs = DEPENDENCIES if dependency_specs is None else dependency_specs
    products = {p.code: p for p in session.scalars(select(Product))}
    materials = {m.code: m for m in session.scalars(select(Material))}
    if operation_specs is OPERATIONS:
        _remove_legacy_operations(session, products)
        _remove_stale_steps(session, products)
    operations: dict[tuple[str, str], ProductionOperation] = {}
    for spec in operation_specs:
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
        # A material the current specification no longer lists for this seeded step is dropped (an older
        # seed left it, and it would still be priced). Operations outside the specification are not touched.
        kept = {materials[code].id for code, _ in spec.materials}
        for stale_link in session.scalars(
            select(OperationMaterial).where(OperationMaterial.operation_id == row.id)
        ):
            if stale_link.material_id not in kept:
                session.delete(stale_link)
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
    for product_code, predecessor, successor in dependency_specs:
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


def run(session: Session, settings: Settings, *, refresh_parameters: bool = False) -> None:
    """Reference data always, sample data in development and test. One transaction."""
    seed_reference_data(session, refresh_parameters=refresh_parameters)
    if settings.APP_ENV in SAMPLE_DATA_ENVIRONMENTS:
        seed_sample_data(session, settings)
    session.commit()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Seeds the catalog and, in development and test, sample data."
    )
    parser.add_argument(
        "--refresh-parameters",
        action="store_true",
        help="reset every field of the seed's product parameters to the seed values",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = load_settings_or_exit()
    try:
        with get_session_factory()() as session:
            run(session, settings, refresh_parameters=args.refresh_parameters)
    except SeedError as exc:
        print(f"Seed failed: {exc}", file=sys.stderr)
        return 1
    print(f"Seed complete (APP_ENV={settings.APP_ENV}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
