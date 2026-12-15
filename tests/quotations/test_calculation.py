"""CALCULATE_QUOTATION: planning, pricing, snapshots, failure paths, retries and crash recovery."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import (
    CALCULATE_QUOTATION,
    GENERATE_CAD_PDF,
    WORKER_BACKEND,
    WORKER_CAD,
)
from app.modules.materials.models import Material, MaterialPrice, PricingParameter, TransportRate
from app.modules.production.models import OperationDependency, OperationMaterial, ProductionOperation
from app.modules.production.repository import ProductionRepository
from app.modules.quotations import calculation
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation, QuotationMaterial
from app.workers.quotation_worker import QuotationWorker
from tests.quotations.conftest import (
    FakeClock,
    make_user,
    new_quotation,
    remove_transport,
    set_parameter,
    set_price,
    set_stock,
    stock_snapshot,
)
from tests.test_configuration_domain import schema_errors

SessionFactory = sessionmaker[Session]
D = Decimal


def snap(value: Any) -> dict[str, Any]:
    """A stored JSON snapshot as a dict (fails when it is missing)."""
    assert isinstance(value, dict)
    return value


def worker_for(factory: SessionFactory, settings: Settings, clock: FakeClock) -> QuotationWorker:
    return QuotationWorker(factory, settings, worker_id="test-worker", clock=clock, jitter=lambda: 0.0)


def calculate(factory: SessionFactory, settings: Settings, clock: FakeClock) -> Quotation:
    """Run the worker once (the calculation job) and return the quotation as stored."""
    worker = worker_for(factory, settings, clock)
    assert worker.run_once() is True
    with factory() as session:
        return session.scalars(select(Quotation)).one()


def quotation_of(factory: SessionFactory, quotation_id: uuid.UUID) -> Quotation:
    with factory() as session:
        return session.scalars(select(Quotation).where(Quotation.id == quotation_id)).one()


def job_of(factory: SessionFactory, job_type: str, quotation_id: uuid.UUID) -> Job:
    with factory() as session:
        return session.scalars(
            select(Job).where(Job.job_type == job_type, Job.quotation_id == quotation_id)
        ).one()


def jobs_of_type(factory: SessionFactory, job_type: str) -> list[Job]:
    with factory() as session:
        return list(session.scalars(select(Job).where(Job.job_type == job_type)))


def material_rows(factory: SessionFactory, quotation_id: uuid.UUID) -> dict[str, QuotationMaterial]:
    with factory() as session:
        rows = session.scalars(
            select(QuotationMaterial).where(QuotationMaterial.quotation_id == quotation_id)
        )
        return {row.material_code: row for row in rows}


@pytest.fixture
def stocked(session: Session) -> None:
    """Scenario E1 of the requirements document: every material fully in stock."""
    set_stock(session, "WOOD_CHAIR", "10")


# --------------------------------------------------------------------------- table and chair


def test_table_and_chair_scenario(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    created = new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)

    assert done.id == created.id
    assert done.status == "GENERATING_CAD"
    assert done.estimate_status == "AVAILABLE"
    assert done.estimated_total_duration == D("10")
    assert [
        done.procurement_duration,
        done.fabrication_duration,
        done.assembly_duration,
        done.packaging_duration,
        done.transportation_duration,
    ] == [D("0"), D("5"), D("1"), D("1"), D("3")]
    stages = [
        done.procurement_duration,
        done.fabrication_duration,
        done.assembly_duration,
        done.packaging_duration,
        done.transportation_duration,
    ]
    assert None not in stages
    assert done.estimated_total_duration == sum((d for d in stages if d is not None), D(0))
    # The injected clock is Wednesday 2026-11-25: ten working days end on Tuesday 2026-12-08.
    assert done.estimated_delivery_date == date(2026, 12, 8)
    assert done.estimated_delivery_date is not None and done.estimated_delivery_date.weekday() == 1
    assert done.total_price == D("248.60")
    assert done.failure_reason is None


def test_default_seed_stock_still_totals_ten_working_days(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    """The seeded chair wood stock is 0, so a procurement node of 2 days runs beside the table."""
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    assert done.status == "GENERATING_CAD"
    assert done.estimated_total_duration == D("10")
    assert done.procurement_duration is not None and done.fabrication_duration is not None
    assert done.procurement_duration + done.fabrication_duration == D("5")  # chair wood arrives in parallel
    rows = material_rows(factory, done.id)
    chair = rows["WOOD_CHAIR"]
    assert (chair.required_quantity, chair.stock_available_quantity, chair.planned_stock_quantity) == (
        D("4"),
        D("0"),
        D("0"),
    )
    assert (chair.missing_quantity, chair.procurement_lead_time_days) == (D("4"), D("2"))
    assert rows["WOOD_TABLE"].missing_quantity == 0
    assert done.total_price == D("248.60")  # priced on the required quantity regardless of stock


def test_material_rows_copy_what_was_used(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    rows = material_rows(factory, done.id)
    assert set(rows) == {"WOOD_TABLE", "WOOD_CHAIR", "FASTENERS"}
    table = rows["WOOD_TABLE"]
    assert (table.material_name, table.unit) == ("Table wood (PLACEHOLDER)", "kg")
    assert (table.required_quantity, table.unit_price, table.subtotal) == (D("12"), D("2.5"), D("30"))
    assert (table.stock_available_quantity, table.planned_stock_quantity, table.missing_quantity) == (
        D("100"),
        D("12"),
        D("0"),
    )
    assert rows["FASTENERS"].required_quantity == D("16") and rows["FASTENERS"].subtotal == D("1.6")
    for row in rows.values():
        assert row.planned_stock_quantity + row.missing_quantity == row.required_quantity


def test_snapshots_hold_the_inputs_that_were_used(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)

    pricing_snapshot = snap(done.pricing_snapshot)
    assert pricing_snapshot["total"] == "248.60"
    assert pricing_snapshot["currency"] == "USD"
    assert pricing_snapshot["pricing_configured"] is False  # overhead, margin and tax are 0
    assert pricing_snapshot["parameters"]["labor_rate_per_day.FABRICATION"]["value"] == "20"
    assert pricing_snapshot["parameters"]["labor_rate_per_day.FABRICATION"]["effective_from"].startswith(
        "2000-01-01"
    )
    assert {m["material_code"] for m in pricing_snapshot["materials"]} == {
        "WOOD_TABLE",
        "WOOD_CHAIR",
        "FASTENERS",
    }
    assert [(line["code"], line["amount"]) for line in pricing_snapshot["lines"]][:5] == [
        ("MATERIALS", "43.6"),
        ("MANUFACTURING", "160"),
        ("ASSEMBLY", "20"),
        ("PACKAGING", "10"),
        ("TRANSPORT", "15"),
    ]

    schedule = snap(done.production_schedule_snapshot)
    assert schedule["total_days"] == "10"
    assert schedule["start_date"] == "2026-11-25" and schedule["delivery_date"] == "2026-12-08"
    assert schedule["stage_breakdown"] == {
        "PROCUREMENT": "0",
        "FABRICATION": "5",
        "ASSEMBLY": "1",
        "PACKAGING": "1",
        "TRANSPORTATION": "3",
    }
    assert len(schedule["critical_path"]) == 4
    assert schedule["calendar"] == {"working_weekdays": [0, 1, 2, 3, 4], "holidays": []}

    assumptions = snap(done.assumptions_snapshot)
    assert assumptions["validity_days"] == 7 and assumptions["currency"] == "USD"
    assert assumptions["rule_version"] == pricing_snapshot["rule_version"]
    assert assumptions["calendar"] == schedule["calendar"]
    assert assumptions["policy"] == {
        "confirmation_shortfall_policy": "REJECT",
        "confirmation_requires_review": False,
    }
    assert (
        assumptions["transport"]["match"] == "COUNTRY_DEFAULT"
        and assumptions["transport"]["duration_days"] == "3"
    )
    assert assumptions["fallbacks"] == {}
    assert assumptions["calculation_date"] == "2026-11-25"


def test_margin_of_12_5_percent_gives_279_68_end_to_end(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    set_parameter(session, "margin_percent", "12.5")
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    assert done.total_price == D("279.68")
    assert snap(done.pricing_snapshot)["pricing_configured"] is False  # overhead and tax are still 0
    margin_line = next(line for line in snap(done.pricing_snapshot)["lines"] if line["code"] == "MARGIN")
    assert D(margin_line["amount"]) == D("31.075")


def test_weekend_calculation_starts_on_monday(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    clock.now = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)  # Saturday
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    assert snap(done.production_schedule_snapshot)["start_date"] == "2026-11-30"
    assert done.estimated_delivery_date == date(
        2026, 12, 11
    )  # Monday 30 Nov is day 1, Friday 11 Dec is day 10


@pytest.mark.parametrize(
    ("code", "days", "total", "materials"),
    [
        # max(cut 2 + treatment 2, umbrella 2) + assembly 2 + packaging 1 + transport 3
        # rectangular, 6 people, open umbrella, wood: fabrication 6 days x 20 + assembly 2 x 20 + packaging 10
        # + transport 15 + materials (the options choose which materials and how much of each)
        (
            "EXTERIOR_TABLE_3D",
            D("10"),
            D("362.80"),
            {
                "TREATED_TIMBER",
                "VARNISH",
                "UMBRELLA_RIB",
                "CANOPY_FABRIC",
                "UMBRELLA_POLE",
                "ANCHOR",
                "FASTENERS",
            },
        ),
        # Default config is largo 160 cm (>= 160 adds the 0.5-day central reinforcement), ancho 60, no
        # drawer, oak. Width in metres is p.largo / 100 = 1.6.
        # Critical path: cut 1 + reinforcement 0.5 + surface 1 + assembly 1 + packaging 1 + transport 3
        # = 7.5 (the chair branch of 1 day runs in parallel and is shorter).
        # Price 229.96 = materials 114.96 + labor 100.00 + transport 15.00:
        #   materials: WOOD_BOARD (0.6*1.6)*18 + (0.3)*18 = 17.28 + 5.40; SOLID_WOOD (3.86+1.6)*6 + 0.8*6
        #     = 32.76 + 4.80; OAK_VENEER (0.6*1.6)*30 = 28.80; VARNISH (0.2*1.6)*6 = 1.92;
        #     STEEL_TUBE 2.4*6.5 = 15.60; UPHOLSTERY_FABRIC 0.6*10 = 6.00; FASTENERS 24*0.1 = 2.40.
        #   labor: FABRICATION (cut 1 + reinforcement 0.5 + surface 1 + chair 1) 3.5 days x 20 = 70.00
        #     + ASSEMBLY 1 day x 20 = 20.00 + PACKAGING 1 day x 10 = 10.00.
        # The extra 22.00 over the old 140 cm total (207.96) is the central reinforcement (SOLID_WOOD
        # 4.80 + 0.5 day labor 10.00 = 14.80) plus the wider 160 cm surface (7.20 more material).
        (
            "INTERIOR_DESK_3D",
            D("7.5"),
            D("229.96"),
            {
                "WOOD_BOARD",
                "SOLID_WOOD",
                "OAK_VENEER",
                "VARNISH",
                "STEEL_TUBE",
                "UPHOLSTERY_FABRIC",
                "FASTENERS",
            },
        ),
        # max(cut 1 + engraving 1 + lacquer 1, mechanism 1) + mounting 1 + packaging 1 + transport 3
        # materials 26.50 + fabrication 4 days x 20 + assembly 20 + packaging 10 + transport 15
        ("MUSIC_BOX_3D", D("8"), D("151.50"), {"FINE_WOOD", "VARNISH", "MUSIC_MECHANISM", "FASTENERS"}),
        # cut 1 + assembly 1 + packaging 1 + transport 3 (arms of 250 mm, 4 arms: no conditional step)
        ("DRONE_CHASSIS", D("6"), D("75.80"), {"FRAME_PLATE", "DRONE_HARDWARE"}),
    ],
)
def test_other_sellable_products_are_planned_with_their_own_procedure(
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    code: str,
    days: Decimal,
    total: Decimal,
    materials: set[str],
) -> None:
    new_quotation(session, settings, clock, code=code, configuration=_default_config(session, code))
    done = calculate(factory, settings, clock)
    assert done.status == "GENERATING_CAD", code
    assert done.estimated_total_duration == days
    assert set(material_rows(factory, done.id)) == materials
    assert done.total_price == total


def _default_config(session: Session, code: str) -> dict[str, Any]:
    from tests.quotations.conftest import product_by_code

    product = product_by_code(session, code)
    from app.modules.products.models import ProductParameter

    config: dict[str, Any] = {}
    for parameter in session.scalars(
        select(ProductParameter).where(ProductParameter.product_id == product.id)
    ):
        if parameter.is_required:
            config[parameter.name] = parameter.default_value
    return config


# --------------------------------------------------------------------------- CAD job


def test_cad_job_is_enqueued_in_the_same_transaction_with_a_valid_payload(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    cad = job_of(factory, GENERATE_CAD_PDF, done.id)
    assert cad.idempotency_key == f"cad:{done.id}:1"
    assert (cad.worker_type, cad.status, cad.max_attempts) == (WORKER_CAD, "PENDING", 3)
    payload = cad.payload
    assert schema_errors(payload) == []
    assert payload["job_id"] == str(cad.id)
    assert payload["quotation_id"] == str(done.id)
    assert payload["idempotency_key"] == cad.idempotency_key
    assert payload["contract_version"] == settings.CAD_CONTRACT_VERSION
    assert payload["product"] == {
        "code": "INTERIOR_STUDY",
        "template_id": "interior-study",
        "template_version": "PLACEHOLDER-1",
    }
    values = {p["name"]: p["value"] for p in payload["parameters"]}
    assert values == {"table_width": 1200, "wood_finish": "oak", "has_drawer": False}
    assert {p["inventor_parameter_name"] for p in payload["parameters"]} == {
        "Table_Width",
        "Wood_Finish",
        "Has_Drawer",
    }
    assert payload["output"] == {"format": "PDF"}
    assert "path" not in str(payload).lower()


def test_cad_job_is_not_created_when_the_calculation_fails(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    session.execute(
        delete(MaterialPrice).where(
            MaterialPrice.material_id.in_(select(Material.id).where(Material.code == "FASTENERS"))
        )
    )
    session.commit()
    new_quotation(session, settings, clock)
    calculate(factory, settings, clock)
    assert jobs_of_type(factory, GENERATE_CAD_PDF) == []


# --------------------------------------------------------------------------- immutability


def test_a_later_price_change_does_not_alter_the_stored_quotation(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    before = (
        done.total_price,
        done.pricing_snapshot,
        done.production_schedule_snapshot,
        done.assumptions_snapshot,
    )
    rows_before = {code: (r.unit_price, r.subtotal) for code, r in material_rows(factory, done.id).items()}

    clock.advance(days=1)
    set_price(session, "WOOD_TABLE", "99.00", effective_from=clock())
    set_price(session, "FASTENERS", "7.00")
    set_parameter(session, "margin_percent", "50")
    set_stock(session, "WOOD_TABLE", "0")

    after = quotation_of(factory, done.id)
    assert (
        after.total_price,
        after.pricing_snapshot,
        after.production_schedule_snapshot,
        after.assumptions_snapshot,
    ) == before
    assert {
        code: (r.unit_price, r.subtotal) for code, r in material_rows(factory, done.id).items()
    } == rows_before
    # The job is gone from the queue's point of view: running a worker again changes nothing.
    assert worker_for(factory, settings, clock).run_once() is False


def test_snapshot_columns_cannot_be_edited_after_generating_cad(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    with pytest.raises(DBAPIError, match="immutable"):
        session.execute(update(Quotation).where(Quotation.id == done.id).values(total_price=D("1.00")))
    session.rollback()
    with pytest.raises(DBAPIError, match="immutable"):
        session.execute(update(Quotation).where(Quotation.id == done.id).values(pricing_snapshot={"x": 1}))
    session.rollback()
    with pytest.raises(DBAPIError, match="immutable"):
        session.execute(
            update(QuotationMaterial)
            .where(QuotationMaterial.quotation_id == done.id)
            .values(unit_price=D("1"))
        )
    session.rollback()


def test_the_price_lookup_uses_the_latest_row_effective_at_the_clock(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    set_price(session, "WOOD_TABLE", "9.00", effective_from=clock() + timedelta(days=1))  # not yet valid
    set_price(session, "FASTENERS", "0.20", effective_from=clock() - timedelta(days=1))  # newest valid row
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    rows = material_rows(factory, done.id)
    assert rows["WOOD_TABLE"].unit_price == D("2.5")
    assert rows["FASTENERS"].unit_price == D("0.2")
    assert done.total_price == D("248.60") + D("16") * D("0.10")  # fasteners 16 x 0.20 instead of 16 x 0.10


# --------------------------------------------------------------------------- stock


def test_quotation_creation_and_calculation_never_touch_stock(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    set_stock(session, "WOOD_CHAIR", "3", "1")
    before = stock_snapshot(session)
    new_quotation(session, settings, clock)
    assert stock_snapshot(session) == before  # creation
    calculate(factory, settings, clock)
    assert stock_snapshot(session) == before  # calculation
    assert ("WOOD_CHAIR", D("3"), D("1")) in before
    with factory() as check:
        rows = check.scalars(select(QuotationMaterial)).all()
        assert rows and any(r.missing_quantity > 0 for r in rows)  # the shortfall was only recorded


def test_reserved_stock_is_excluded_from_availability(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    set_stock(session, "WOOD_TABLE", "100", "95")  # scenario E4
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    table = material_rows(factory, done.id)["WOOD_TABLE"]
    assert (table.stock_available_quantity, table.planned_stock_quantity, table.missing_quantity) == (
        D("5"),
        D("5"),
        D("7"),
    )


# --------------------------------------------------------------------------- failure paths


def test_missing_material_price_fails_without_retry(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    session.execute(
        delete(MaterialPrice).where(
            MaterialPrice.material_id
            == session.scalars(select(Material.id).where(Material.code == "WOOD_CHAIR")).one()
        )
    )
    session.commit()
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)

    assert done.status == "FAILED"
    assert done.failure_reason == "MATERIAL_PRICE_MISSING"
    assert (
        done.total_price is None
        and done.pricing_snapshot is None
        and done.production_schedule_snapshot is None
    )
    assert done.completed_at is not None
    assert material_rows(factory, done.id) == {}
    job = job_of(factory, CALCULATE_QUOTATION, done.id)
    assert (job.status, job.attempts) == ("FAILED", 1)  # not retried
    assert (job.last_error or "").startswith("MATERIAL_PRICE_MISSING")
    assert jobs_of_type(factory, GENERATE_CAD_PDF) == []


def test_invalid_formula_fails_with_a_safe_reason(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    session.execute(
        update(OperationMaterial)
        .where(OperationMaterial.quantity_formula == "p.table_width * 0.01")
        .values(quantity_formula="p.no_such_parameter * 2")
    )
    session.commit()
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    assert (done.status, done.failure_reason) == ("FAILED", "INVALID_FORMULA")
    assert job_of(factory, CALCULATE_QUOTATION, done.id).attempts == 1


def test_a_dependency_cycle_fails_with_a_safe_reason(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    ops = {op.name: op.id for op in session.scalars(select(ProductionOperation))}
    session.add(
        OperationDependency(
            predecessor_operation_id=ops["F3 Transportation"], successor_operation_id=ops["F1 Final assembly"]
        )
    )
    session.commit()
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    assert (done.status, done.failure_reason) == ("FAILED", "INVALID_PRODUCT_STRUCTURE")
    assert "CYCLE" in (job_of(factory, CALCULATE_QUOTATION, done.id).last_error or "")


def test_a_price_in_another_currency_fails(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    session.execute(update(MaterialPrice).values(currency="EUR"))
    session.commit()
    new_quotation(session, settings, clock)
    done = calculate(factory, settings, clock)
    assert (done.status, done.failure_reason) == ("FAILED", "CURRENCY_MISMATCH")


def test_unknown_transport_rate_requires_review(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock, destination={**_destination(), "country_code": "ZZ"})
    done = calculate(factory, settings, clock)

    assert done.status == "REQUIRES_REVIEW"
    assert done.estimate_status == "UNAVAILABLE"
    assert done.failure_reason == "ESTIMATE_UNAVAILABLE"
    assert done.estimated_delivery_date is None and done.total_price is None
    assert done.estimated_total_duration is None
    schedule = snap(done.production_schedule_snapshot)
    assert schedule["estimate_status"] == "UNAVAILABLE" and schedule["total_days"] is None
    assert schedule["unknown_node_keys"] and schedule["stage_breakdown"] is None
    assert "known_lower_bound_days" in schedule  # kept, labeled as a lower bound
    assert snap(done.assumptions_snapshot)["transport"]["match"] == "NONE"
    assert material_rows(factory, done.id) == {}
    assert jobs_of_type(factory, GENERATE_CAD_PDF) == []
    job = job_of(factory, CALCULATE_QUOTATION, done.id)
    assert job.status == "SUCCEEDED" and job.result == {"outcome": "REQUIRES_REVIEW"}


def _destination() -> dict[str, Any]:
    from tests.quotations.conftest import DESTINATION

    return dict(DESTINATION)


def test_an_admin_fallback_makes_the_estimate_available_and_is_flagged(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    author = session.scalars(select(PricingParameter.created_by).limit(1)).one()
    session.add(
        PricingParameter(
            key="fallback_duration_days.TRANSPORTATION",
            value=D("7"),
            effective_from=datetime(2000, 1, 1, tzinfo=UTC),
            created_by=author,
        )
    )
    session.commit()
    new_quotation(session, settings, clock, destination={**_destination(), "country_code": "ZZ"})
    done = calculate(factory, settings, clock)
    assert done.status == "GENERATING_CAD"
    assert done.estimated_total_duration == D("14")  # 5 + 1 + 1 + 7
    assert snap(done.assumptions_snapshot)["fallbacks"] == {"fallback_duration_days.TRANSPORTATION": "7"}
    assert len(snap(done.assumptions_snapshot)["fallbacks_used"]) == 1
    assert snap(done.pricing_snapshot)["pricing_configured"] is False  # no transport price exists
    assert "transport_price" in snap(done.pricing_snapshot)["unconfigured"]


def test_transport_rate_lookup_prefers_the_region_over_the_country_default(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    session.add(
        TransportRate(
            country_code="CO", region_code="ANT", duration_days=D("5"), price=D("25.00"), currency="USD"
        )
    )
    session.commit()
    new_quotation(session, settings, clock, destination={**_destination(), "region_code": "ANT"})
    done = calculate(factory, settings, clock)
    assert done.estimated_total_duration == D("12")  # transport 5 days instead of 3
    assert snap(done.assumptions_snapshot)["transport"]["match"] == "REGION"
    assert done.total_price == D("258.60")  # transport 25.00 instead of 15.00


def test_an_unknown_region_falls_back_to_the_country_default(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    new_quotation(session, settings, clock, destination={**_destination(), "region_code": "XYZ"})
    done = calculate(factory, settings, clock)
    assert done.estimated_total_duration == D("10")
    assert snap(done.assumptions_snapshot)["transport"]["match"] == "COUNTRY_DEFAULT"
    assert snap(done.assumptions_snapshot)["transport"]["region_code"] == "XYZ"


def test_an_inactive_transport_rate_counts_as_missing(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    session.execute(update(TransportRate).values(is_active=False))
    session.commit()
    new_quotation(session, settings, clock)
    assert calculate(factory, settings, clock).status == "REQUIRES_REVIEW"


def test_removing_the_transport_rate_requires_review(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    remove_transport(session)
    new_quotation(session, settings, clock)
    assert calculate(factory, settings, clock).status == "REQUIRES_REVIEW"


def test_requires_review_can_be_recalculated_after_the_data_is_fixed(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    remove_transport(session)
    created = new_quotation(session, settings, clock)
    assert calculate(factory, settings, clock).status == "REQUIRES_REVIEW"
    session.add(
        TransportRate(
            country_code="CO", region_code=None, duration_days=D("3"), price=D("15.00"), currency="USD"
        )
    )
    session.commit()
    # An admin recalculation (B9) enqueues run 2. Here the job is enqueued directly.
    with factory() as s, s.begin():
        jq.enqueue(
            s,
            job_type=CALCULATE_QUOTATION,
            worker_type=WORKER_BACKEND,
            idempotency_key=f"calc:{created.id}:2",
            payload={"run": 2},
            quotation_id=created.id,
            now=clock(),
        )
    assert worker_for(factory, settings, clock).run_once() is True
    done = quotation_of(factory, created.id)
    assert done.status == "GENERATING_CAD" and done.estimate_status == "AVAILABLE"
    assert done.failure_reason is None and done.total_price == D("248.60")
    assert job_of(factory, GENERATE_CAD_PDF, created.id).idempotency_key == f"cad:{created.id}:2"


# --------------------------------------------------------------------------- retries, crash, idempotency


class FlakyCatalog:
    """Makes ``ProductionRepository.load_catalog`` fail with a database error a number of times."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0
        self.original = ProductionRepository.load_catalog

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        flaky = self

        def load_catalog(repo: ProductionRepository, product_id: uuid.UUID) -> Any:
            flaky.calls += 1
            if flaky.calls <= flaky.failures:
                raise OperationalError("SELECT secret-address-data", {}, Exception("connection lost"))
            return flaky.original(repo, product_id)

        monkeypatch.setattr(ProductionRepository, "load_catalog", load_catalog)


def test_a_transient_error_is_retried_with_backoff_and_then_succeeds(
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    stocked: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = new_quotation(session, settings, clock)
    FlakyCatalog(failures=1).install(monkeypatch)
    worker = worker_for(factory, settings, clock)

    assert worker.run_once() is True
    job = job_of(factory, CALCULATE_QUOTATION, created.id)
    assert (job.status, job.attempts, job.last_error) == ("PENDING", 1, "OperationalError")  # no SQL, no data
    assert job.available_at == clock() + timedelta(seconds=30)
    assert quotation_of(factory, created.id).status == "CALCULATING"  # waiting for the retry

    assert worker.run_once() is False  # backoff not over
    clock.advance(seconds=30)
    assert worker.run_once() is True
    done = quotation_of(factory, created.id)
    assert done.status == "GENERATING_CAD" and done.total_price == D("248.60")
    assert job_of(factory, CALCULATE_QUOTATION, created.id).attempts == 2
    assert len(jobs_of_type(factory, GENERATE_CAD_PDF)) == 1


def test_transient_errors_until_the_attempts_are_used_up_fail_the_quotation(
    session: Session,
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = new_quotation(session, settings, clock)
    FlakyCatalog(failures=99).install(monkeypatch)
    worker = worker_for(factory, settings, clock)
    for _ in range(3):
        assert worker.run_once() is True
        clock.advance(minutes=10)
    job = job_of(factory, CALCULATE_QUOTATION, created.id)
    assert (job.status, job.attempts) == ("DEAD", 3)
    done = quotation_of(factory, created.id)
    assert (done.status, done.failure_reason) == ("FAILED", "CALCULATION_FAILED")
    assert jobs_of_type(factory, GENERATE_CAD_PDF) == []


def test_crashed_worker_job_is_recovered_after_the_lock_timeout_and_rerun_is_idempotent(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    created = new_quotation(session, settings, clock)
    # Worker A claims the job and moves the quotation to CALCULATING, then crashes.
    claimed = jq.claim_next(
        factory, worker_type=WORKER_BACKEND, job_types=[CALCULATE_QUOTATION], worker_id="crashed", now=clock()
    )
    assert claimed is not None
    assert calculation._start(WorkflowContext(factory, settings, clock), created.id) is True
    assert quotation_of(factory, created.id).status == "CALCULATING"

    worker = worker_for(factory, settings, clock)
    assert worker.run_once() is False  # still locked by the crashed worker
    clock.advance(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    recovered = worker.recover()
    assert recovered.requeued == (claimed.id,)
    assert job_of(factory, CALCULATE_QUOTATION, created.id).status == "PENDING"

    assert worker.run_once() is True  # worker B reruns it from CALCULATING
    done = quotation_of(factory, created.id)
    assert done.status == "GENERATING_CAD" and done.total_price == D("248.60")
    job = job_of(factory, CALCULATE_QUOTATION, created.id)
    assert (job.status, job.attempts, job.locked_by) == ("SUCCEEDED", 2, "test-worker")

    # The handler ran once more (a duplicate delivery): nothing changes and nothing is duplicated.
    snapshot = (
        done.pricing_snapshot,
        done.production_schedule_snapshot,
        done.assumptions_snapshot,
        done.updated_at,
    )
    rows = {code: r.id for code, r in material_rows(factory, created.id).items()}
    again = calculation.calculate_quotation(WorkflowContext(factory, settings, clock), _claimed(job))
    assert again == {"outcome": "SKIPPED"}
    after = quotation_of(factory, created.id)
    assert (
        after.pricing_snapshot,
        after.production_schedule_snapshot,
        after.assumptions_snapshot,
        after.updated_at,
    ) == snapshot
    assert {code: r.id for code, r in material_rows(factory, created.id).items()} == rows
    assert len(jobs_of_type(factory, GENERATE_CAD_PDF)) == 1


def _claimed(job: Job) -> jq.ClaimedJob:
    return jq.ClaimedJob(
        id=job.id,
        job_type=job.job_type,
        worker_type=job.worker_type,
        idempotency_key=job.idempotency_key,
        payload=dict(job.payload),
        quotation_id=job.quotation_id,
        order_id=job.order_id,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        locked_by="test-worker",
    )


def test_a_crash_after_the_commit_but_before_the_outcome_reruns_harmlessly(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    """The calculation committed, then the worker died before ``mark_succeeded``."""
    created = new_quotation(session, settings, clock)
    claimed = jq.claim_next(
        factory,
        worker_type=WORKER_BACKEND,
        job_types=[CALCULATE_QUOTATION],
        worker_id="dies-late",
        now=clock(),
    )
    assert claimed is not None
    context = WorkflowContext(factory, settings, clock)
    assert calculation.calculate_quotation(context, claimed)["outcome"] == "CALCULATED"

    clock.advance(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    worker = worker_for(factory, settings, clock)
    assert worker.recover().requeued == (claimed.id,)
    assert worker.run_once() is True  # the rerun finds GENERATING_CAD and skips
    job = job_of(factory, CALCULATE_QUOTATION, created.id)
    assert (job.status, job.result) == ("SUCCEEDED", {"outcome": "SKIPPED"})
    assert quotation_of(factory, created.id).status == "GENERATING_CAD"
    assert len(jobs_of_type(factory, GENERATE_CAD_PDF)) == 1
    assert len(material_rows(factory, created.id)) == 3


def test_two_concurrent_runs_of_one_calculation_write_once(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock, stocked: None
) -> None:
    created = new_quotation(session, settings, clock)
    claimed = jq.claim_next(
        factory, worker_type=WORKER_BACKEND, job_types=[CALCULATE_QUOTATION], worker_id="a", now=clock()
    )
    assert claimed is not None
    context = WorkflowContext(factory, settings, clock)
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def run() -> None:
        barrier.wait(timeout=10)
        try:
            outcomes.append(calculation.calculate_quotation(context, claimed)["outcome"])
        except BaseException as exc:
            outcomes.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(outcomes) == 2
    assert "CALCULATED" in outcomes
    for outcome in outcomes:  # the loser either skips or hits a serialization error that a retry resolves
        assert outcome in ("CALCULATED", "SKIPPED") or isinstance(outcome, DBAPIError | ProgrammingError)
    assert quotation_of(factory, created.id).status == "GENERATING_CAD"
    assert len(jobs_of_type(factory, GENERATE_CAD_PDF)) == 1
    assert len(material_rows(factory, created.id)) == 3


def test_an_unknown_quotation_job_fails_without_retry(
    factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    context = WorkflowContext(factory, settings, clock)
    claimed = jq.ClaimedJob(
        id=uuid.uuid4(),
        job_type=CALCULATE_QUOTATION,
        worker_type=WORKER_BACKEND,
        idempotency_key="x",
        payload={},
        quotation_id=None,
        order_id=None,
        attempts=1,
        max_attempts=3,
        locked_by="w",
    )
    with pytest.raises(jq.NonRetryableJobError):
        calculation.calculate_quotation(context, claimed)


def test_the_number_of_quotation_rows_matches_the_jobs(
    session: Session, factory: SessionFactory, settings: Settings, clock: FakeClock
) -> None:
    user = make_user(session)
    for _ in range(3):
        new_quotation(session, settings, clock, user)
    with factory() as s:
        quotations = s.scalar(select(func.count()).select_from(Quotation))
        jobs = s.scalar(select(func.count()).select_from(Job).where(Job.job_type == CALCULATE_QUOTATION))
    assert quotations == jobs == 3
