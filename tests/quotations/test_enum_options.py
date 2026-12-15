"""ENUM options in the quotation: price and duration change with the options of the three 3D products."""

from __future__ import annotations

import itertools
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.modules.configuration.domain import DATA_ENUM, ParameterDefinition
from app.modules.production import structure_check
from app.modules.production.domain.model import (
    Catalog,
    Component,
    EstimateStatus,
    Operation,
    OperationType,
    Product,
    ProductType,
)
from app.modules.production.domain.model import OperationMaterial as OperationMaterial_
from app.modules.production.models import OperationMaterial, ProductionOperation
from app.modules.quotations import calculation
from app.modules.quotations import state_machine as sm
from app.modules.quotations.models import Quotation, QuotationMaterial
from app.workers.quotation_worker import QuotationWorker
from scripts import seed
from tests.quotations.conftest import FakeClock, new_quotation, product_by_code

D = Decimal

# Default options of each product, as in the seed.
EXTERIOR = {"forma": "rectangular", "capacidad": "6", "sombrilla": "abierta", "acabado": "madera"}
BOX = {"diseno": "abanico", "tamano": "mediano"}
# largo/ancho are free measurements (NUMBER, cm); cajon/acabado are ENUM. Width is the desk's `largo`.
DESK = {"largo": "140", "ancho": "60", "cajon": "sin", "acabado": "roble"}


class Quoter:
    """Creates and calculates quotations through the real worker, and remembers each result."""

    def __init__(
        self, session: Session, factory: sessionmaker[Session], settings: Settings, clock: FakeClock
    ) -> None:
        self.session = session
        self.factory = factory
        self.settings = settings
        self.clock = clock
        self.worker = QuotationWorker(
            factory, settings, worker_id="enum-test", clock=clock, jitter=lambda: 0.0
        )

    def quote(self, code: str, base: dict[str, str], **changes: str) -> Quotation:
        configuration = {**base, **changes}
        created = new_quotation(
            self.session, self.settings, self.clock, code=code, configuration=configuration
        )
        assert self.worker.run_once() is True
        with self.factory() as session:
            return session.scalars(select(Quotation).where(Quotation.id == created.id)).one()

    def materials(self, quotation: Quotation) -> dict[str, Decimal]:
        with self.factory() as session:
            rows = session.scalars(
                select(QuotationMaterial).where(QuotationMaterial.quotation_id == quotation.id)
            )
            return {row.material_code: row.required_quantity for row in rows}


@pytest.fixture
def quoter(session: Session, factory: sessionmaker[Session], settings: Settings, clock: FakeClock) -> Quoter:
    return Quoter(session, factory, settings, clock)


def price(q: Quotation) -> Decimal:
    assert q.status == sm.GENERATING_CAD, (q.status, q.failure_reason)
    assert q.total_price is not None
    return q.total_price


def days(q: Quotation) -> Decimal:
    assert q.estimated_total_duration is not None
    return q.estimated_total_duration


# --------------------------------------------------------------------- price and duration by option


def test_exterior_table_price_grows_with_capacity(quoter: Quoter) -> None:
    quotes = {c: quoter.quote("EXTERIOR_TABLE_3D", EXTERIOR, capacidad=c) for c in ("4", "6", "8")}
    prices = {c: price(q) for c, q in quotes.items()}
    assert prices["4"] < prices["6"] < prices["8"]
    # More people need more timber, and 8 people need the extra benches step (1 day more).
    timber = {c: quoter.materials(q)["TREATED_TIMBER"] for c, q in quotes.items()}
    assert timber == {"4": D("16.0000"), "6": D("21.0000"), "8": D("26.0000")}
    assert [days(quotes[c]) for c in ("4", "6", "8")] == [D("10"), D("10"), D("11")]


def test_exterior_table_umbrella_is_only_made_and_paid_when_there_is_one(quoter: Quoter) -> None:
    none, opened, closed = (
        quoter.quote("EXTERIOR_TABLE_3D", EXTERIOR, sombrilla=s) for s in ("ninguna", "abierta", "cerrada")
    )
    assert price(none) < price(opened)
    assert price(closed) == price(opened)  # PLACEHOLDER: a closed umbrella has the same parts
    umbrella_parts = {"UMBRELLA_RIB", "CANOPY_FABRIC", "UMBRELLA_POLE"}
    assert umbrella_parts.isdisjoint(quoter.materials(none))
    assert umbrella_parts <= set(quoter.materials(opened))
    assert quoter.materials(opened)["CANOPY_FABRIC"] == D("4.0000")  # 6 people
    anchors = {"ninguna": quoter.materials(none)["ANCHOR"], "abierta": quoter.materials(opened)["ANCHOR"]}
    assert anchors == {"ninguna": D("4.0000"), "abierta": D("5.0000")}


def test_exterior_table_finish_changes_the_material(quoter: Quoter) -> None:
    wood = quoter.quote("EXTERIOR_TABLE_3D", EXTERIOR, acabado="madera")
    steel = quoter.quote("EXTERIOR_TABLE_3D", EXTERIOR, acabado="acero")
    wood_materials, steel_materials = quoter.materials(wood), quoter.materials(steel)
    assert {"VARNISH", "TREATED_TIMBER"} <= set(wood_materials)
    assert {"STEEL_TUBE", "ANTICORROSIVE_PAINT"}.isdisjoint(wood_materials)
    assert {"STEEL_TUBE", "ANTICORROSIVE_PAINT", "TREATED_TIMBER"} <= set(steel_materials)
    assert "VARNISH" not in steel_materials
    assert steel_materials["TREATED_TIMBER"] < wood_materials["TREATED_TIMBER"]  # slats only
    assert price(wood) != price(steel)


def test_exterior_table_hexagon_adds_cuts_and_material(quoter: Quoter) -> None:
    rectangular = quoter.quote("EXTERIOR_TABLE_3D", EXTERIOR, forma="rectangular")
    hexagonal = quoter.quote("EXTERIOR_TABLE_3D", EXTERIOR, forma="hexagonal")
    assert price(rectangular) < price(hexagonal)
    assert (days(rectangular), days(hexagonal)) == (D("10"), D("11"))  # the mitre cuts step


def test_music_box_price_and_time_grow_with_size(quoter: Quoter) -> None:
    quotes = {t: quoter.quote("MUSIC_BOX_3D", BOX, tamano=t) for t in ("pequeno", "mediano", "grande")}
    prices = [price(quotes[t]) for t in ("pequeno", "mediano", "grande")]
    assert prices[0] < prices[1] < prices[2]
    assert [days(quotes[t]) for t in ("pequeno", "mediano", "grande")] == [D("7.5"), D("8"), D("8.5")]
    wood = {t: quoter.materials(q)["FINE_WOOD"] for t, q in quotes.items()}
    assert wood == {"pequeno": D("0.6000"), "mediano": D("1.2000"), "grande": D("2.2000")}


@pytest.mark.parametrize(("design", "detailed"), [("llamas", True), ("mandala", True), ("floral", False)])
def test_music_box_detailed_designs_take_longer_to_engrave(
    quoter: Quoter, design: str, detailed: bool
) -> None:
    base = quoter.quote("MUSIC_BOX_3D", BOX, diseno="abanico")
    other = quoter.quote("MUSIC_BOX_3D", BOX, diseno=design)
    if detailed:
        assert days(other) == days(base) + 1
        assert price(other) > price(base)  # one more day of fabrication labor
    else:
        assert (days(other), price(other)) == (days(base), price(base))


def test_desk_price_grows_with_width_and_drawer(quoter: Quoter) -> None:
    widths = {w: quoter.quote("INTERIOR_DESK_3D", DESK, largo=w) for w in ("120", "140", "160")}
    assert price(widths["120"]) < price(widths["140"]) < price(widths["160"])
    assert [days(widths[w]) for w in ("120", "140", "160")] == [D("7"), D("7"), D("7.5")]  # 160 reinforces
    without = quoter.quote("INTERIOR_DESK_3D", DESK, cajon="sin")
    with_drawer = quoter.quote("INTERIOR_DESK_3D", DESK, cajon="con")
    assert price(without) < price(with_drawer)
    assert days(with_drawer) == days(without) + D("0.5")
    drawer_parts = {"DRAWER_RUNNER", "DRAWER_HANDLE"}
    assert drawer_parts.isdisjoint(quoter.materials(without))
    assert drawer_parts <= set(quoter.materials(with_drawer))


def test_desk_finish_changes_the_surface_material(quoter: Quoter) -> None:
    quotes = {f: quoter.quote("INTERIOR_DESK_3D", DESK, acabado=f) for f in ("roble", "nogal", "blanco")}
    surface = {"OAK_VENEER", "WALNUT_VENEER", "WHITE_LAMINATE"}
    used = {f: surface & set(quoter.materials(q)) for f, q in quotes.items()}
    assert used == {"roble": {"OAK_VENEER"}, "nogal": {"WALNUT_VENEER"}, "blanco": {"WHITE_LAMINATE"}}
    assert quoter.materials(quotes["roble"])["OAK_VENEER"] == D("0.8400")  # 1.4 m x 0.6 m
    assert price(quotes["blanco"]) < price(quotes["roble"]) < price(quotes["nogal"])
    assert "VARNISH" not in quoter.materials(quotes["blanco"])


# ------------------------------------------------------------------------------ every combination


def combinations(code: str) -> list[dict[str, str]]:
    # Only the ENUM parameters (those with options) take part in the cartesian product. The free
    # measurements (largo/ancho, NUMBER) have no options: they stay at their default and are not
    # combined, so a NUMBER parameter does not collapse the product to zero combinations.
    # Every combination still carries the default of each NUMBER measurement (as the front would send
    # it), because the engine rejects a configuration that omits a required NUMBER (e.g. the desk's
    # largo/ancho): otherwise the quote fails the structural validation with ConfigurationInvalidError.
    spec = next(s for s in seed.CATALOG if s.code == code)
    measures = {p.name: str(p.default_value) for p in spec.parameters if not p.options}
    enums = [p for p in spec.parameters if p.options]
    names = [p.name for p in enums]
    values = [[o["value"] for o in p.options or []] for p in enums]
    return [{**measures, **dict(zip(names, combo, strict=True))} for combo in itertools.product(*values)]


@pytest.mark.parametrize(
    ("code", "expected"), [("MUSIC_BOX_3D", 15), ("EXTERIOR_TABLE_3D", 36), ("INTERIOR_DESK_3D", 6)]
)
def test_every_combination_can_be_quoted(quoter: Quoter, session: Session, code: str, expected: int) -> None:
    """15, 36 and 6 ENUM combinations: each one is planned, priced and passes the structural validation.

    The size (largo/ancho) is now a free NUMBER measurement, so it is not part of these combinations;
    only the ENUM options are: MUSIC_BOX diseno x tamano, EXTERIOR forma x capacidad x sombrilla x acabado,
    INTERIOR cajon x acabado. Each combination still carries the default of every NUMBER measurement
    (the desk's largo=160/ancho=60), as the front would send, so the engine accepts the configuration.
    """
    combos = combinations(code)
    assert len(combos) == expected
    # The static validation of the seeded structure (V1 to V8 and the test evaluation).
    structure_check.validate_products(session, [product_by_code(session, code).id])
    seen: set[tuple[Decimal, Decimal, tuple[str, ...]]] = set()
    for configuration in combos:
        quotation = quoter.quote(code, configuration)
        assert quotation.status == sm.GENERATING_CAD, (configuration, quotation.failure_reason)
        assert quotation.estimate_status == EstimateStatus.AVAILABLE.value
        assert price(quotation) > 0 and days(quotation) > 0, configuration
        assert quotation.estimated_delivery_date is not None
        required = quoter.materials(quotation)
        assert required and all(quantity > 0 for quantity in required.values()), configuration
        seen.add((price(quotation), days(quotation), tuple(sorted(required))))
    # Different options give different quotations (the price alone separates most of them).
    assert len({s[0] for s in seen}) > expected // 3


# ------------------------------------------------------------------------------------- failures


def test_a_formula_that_names_a_missing_option_fails_the_calculation_with_a_clear_reason(
    quoter: Quoter, session: Session, factory: sessionmaker[Session]
) -> None:
    """The panel refuses such a formula, so this one is written straight to the database."""
    product = product_by_code(session, "MUSIC_BOX_3D")
    session.execute(
        update(OperationMaterial)
        .where(
            OperationMaterial.operation_id.in_(
                select(ProductionOperation.id).where(
                    ProductionOperation.product_id == product.id, ProductionOperation.name == "Lacado"
                )
            )
        )
        .values(quantity_formula="p.tamano_enorme * 2")
    )
    session.commit()
    created = new_quotation(session, quoter.settings, quoter.clock, code="MUSIC_BOX_3D", configuration=BOX)
    assert quoter.worker.run_once() is True
    with factory() as check:
        stored = check.scalars(select(Quotation).where(Quotation.id == created.id)).one()
    assert stored.status == sm.FAILED
    assert stored.failure_reason == calculation.REASON_INVALID_FORMULA


# ------------------------------------------------------------------------- the values the engine gets


def enum(name: str, *options: str) -> ParameterDefinition:
    return ParameterDefinition(name=name, data_type=DATA_ENUM, options=tuple(options))


def test_formula_parameters_hold_numbers_booleans_and_one_boolean_per_option() -> None:
    definitions = [
        ParameterDefinition(name="width", data_type="NUMBER"),
        ParameterDefinition(name="lamp", data_type="BOOLEAN"),
        enum("capacidad", "4", "6", "8"),
        enum("tipo", "sin-cajon", "con cajon"),
    ]
    normalized: dict[str, Decimal | str | bool] = {
        "width": D("1200"),
        "lamp": True,
        "capacidad": "6",
        "tipo": "sin-cajon",
    }
    assert calculation.formula_parameters(definitions, normalized) == {
        "width": D("1200"),
        "lamp": True,
        "capacidad_4": False,
        "capacidad_6": True,
        "capacidad_8": False,
        "tipo_sin_cajon": True,
        "tipo_con_cajon": False,
    }


def test_an_optional_enum_left_out_gives_all_false() -> None:
    flags = calculation.formula_parameters([enum("color", "rojo", "azul")], {})
    assert flags == {"color_rojo": False, "color_azul": False}


def test_colliding_names_are_a_data_error_not_a_silent_overwrite() -> None:
    definitions = [enum("x", "y_z"), enum("x_y", "z")]
    with pytest.raises(calculation.CalculationDataError) as error:
        calculation.formula_parameters(definitions, {"x": "y_z", "x_y": "z"})
    assert error.value.reason == calculation.REASON_PLANNING_DATA
    assert "ENUM_FLAG_COLLISION" in error.value.detail and "p.x_y_z" in error.value.detail


# ----------------------------------------------------------------------------- collisions, B1 fixes
def test_a_collision_nobody_reads_is_not_an_error() -> None:
    definitions = [enum("x", "y_z"), enum("x_y", "z")]  # both define p.x_y_z
    flags = calculation.formula_parameters(definitions, {"x": "y_z"}, used_names={"width"})
    assert "x_y_z" in flags


def test_a_collision_that_a_formula_reads_is_an_error() -> None:
    definitions = [enum("x", "y_z"), enum("x_y", "z")]
    with pytest.raises(calculation.CalculationDataError) as error:
        calculation.formula_parameters(definitions, {}, used_names={"x_y_z"})
    assert "ENUM_FLAG_COLLISION" in error.value.detail


def test_the_collision_check_sees_parameters_that_were_not_received() -> None:
    # "capacidad_4" is an optional parameter the client left out: it still collides with the option flag.
    definitions = [
        enum("capacidad", "4", "6"),
        ParameterDefinition(name="capacidad_4", data_type="NUMBER"),
    ]
    with pytest.raises(calculation.CalculationDataError) as error:
        calculation.formula_parameters(definitions, {"capacidad": "6"})
    assert "p.capacidad_4" in error.value.detail
    with pytest.raises(calculation.CalculationDataError):
        calculation.formula_parameters(definitions, {"capacidad": "6"}, used_names={"capacidad_4"})


def test_referenced_names_collects_conditions_components_and_materials() -> None:
    operation = Operation(
        id="op",
        name="op",
        operation_type=OperationType.FABRICATION,
        duration_days=D(1),
        condition_expr="p.sombrilla_abierta",
        materials=(OperationMaterial_(material_id="m", quantity_formula="2 * p.ancho"),),
    )
    component = Component(id="c", name="c", component_product_id=None, quantity_formula="p.capacidad_4 + 1")
    inactive = Operation(
        id="off",
        name="off",
        operation_type=OperationType.FABRICATION,
        duration_days=D(1),
        is_active=False,
        condition_expr="p.ignorada",
    )
    catalog = Catalog(
        products=(
            Product(
                id="p",
                code="P",
                product_type=ProductType.SELLABLE,
                components=(component,),
                operations=(operation, inactive),
            ),
        )
    )
    assert calculation.referenced_names(catalog) == {"sombrilla_abierta", "ancho", "capacidad_4"}
