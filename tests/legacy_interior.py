"""Test-only data: the "table and chair" example of docs/phase1/02-bom-operations-dag.md.

The seed no longer ships it (the interior group is ``INTERIOR_DESK_3D``). Many tests of the admin panel and
of the quotation workflow need a SELLABLE product made of COMPONENT products with numeric, ENUM and BOOLEAN
parameters, so this module builds exactly the data the seed had before: ``TABLE`` and ``CHAIR`` (components)
and ``INTERIOR_STUDY`` (sellable, with ``table_width``, ``wood_finish`` and ``has_drawer``). It uses the
seed's own upsert functions, so the rows are what the seed would create.

``install`` runs after ``seed_reference_data`` and ``seed_sample_data`` and leaves the three products active
(the seed keeps those codes in ``RETIRED_PRODUCT_CODES`` and hides them).
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from scripts import seed
from scripts.seed import ComponentSpec, OperationSpec, ParamSpec, ProductSpec, _d

NOTE = seed.PLACEHOLDER_NOTE

PRODUCTS: list[ProductSpec] = [
    ProductSpec(
        code="TABLE",
        name="Mesa",
        description=f"Componente PLACEHOLDER del estudio interior. {NOTE}",
        product_type="COMPONENT",
    ),
    ProductSpec(
        code="CHAIR",
        name="Silla",
        description=f"Componente PLACEHOLDER del estudio interior. {NOTE}",
        product_type="COMPONENT",
    ),
    ProductSpec(
        code="INTERIOR_STUDY",
        name="Estudio interior",
        description=f"Mesa de estudio con silla. {NOTE}",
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

DEPENDENCIES: list[tuple[str, str, str]] = [
    ("INTERIOR_STUDY", "F1 Final assembly", "F2 Packaging"),
    ("INTERIOR_STUDY", "F2 Packaging", "F3 Transportation"),
]


def install_reference(session: Session) -> None:
    """The three products, their parameters and components (call after ``seed_reference_data``)."""
    by_code = {}
    for spec in PRODUCTS:
        product = seed._upsert_product(session, spec)
        by_code[spec.code] = product
        for order, param in enumerate(spec.parameters, start=1):
            seed._upsert_parameter(session, product, order * 10, param)
        for comp in spec.components:
            seed._upsert_component(session, product, by_code[comp.component_code], comp)
    session.flush()


def install_operations(session: Session) -> None:
    """Their operations and links (call after ``seed_sample_data``: the materials must exist)."""
    seed._seed_operations(session, OPERATIONS, DEPENDENCIES)


def install(session: Session) -> None:
    install_reference(session)
    install_operations(session)
