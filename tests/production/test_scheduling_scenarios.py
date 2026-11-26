"""Scenarios 1 to 14 of docs/phase2/02-scheduling-engine.md (15 is in test_scheduling_properties)."""

from datetime import date
from decimal import Decimal

import pytest

from app.modules.production.domain.errors import DagValidationError
from app.modules.production.domain.model import (
    EstimateStatus,
    OperationType,
    ScheduleGraph,
    ScheduleNode,
)
from app.modules.production.domain.scheduling import schedule
from tests.production.placeholder import (
    KEY_C1,
    KEY_F1,
    KEY_F2,
    KEY_F3,
    KEY_P_CHAIR,
    KEY_P_FASTENERS,
    KEY_P_TABLE,
    KEY_T1,
    WEDNESDAY,
    catalog,
    materials,
    plan,
    window,
)

D = Decimal


def w(a: int | str, b: int | str) -> tuple[Decimal, Decimal]:
    return (D(a), D(b))


def test_s1_all_materials_available() -> None:
    result = plan(materials(chair=D(10)))
    assert result.schedule.estimate_status is EstimateStatus.AVAILABLE
    assert not any(n.node_type is OperationType.PROCUREMENT for n in result.schedule.nodes)
    assert window(result, KEY_T1) == w(0, 5)
    assert window(result, KEY_C1) == w(0, 3)
    assert window(result, KEY_F1) == w(5, 6)
    assert window(result, KEY_F2) == w(6, 7)
    assert window(result, KEY_F3) == w(7, 10)
    assert result.schedule.total_days == D(10)


def test_s2_all_materials_missing() -> None:
    result = plan(materials(table=D(0), chair=D(0), fasteners=D(0)))
    assert window(result, KEY_P_TABLE) == w(0, 3)
    assert window(result, KEY_P_CHAIR) == w(0, 2)
    assert window(result, KEY_P_FASTENERS) == w(0, 1)
    assert window(result, KEY_T1) == w(3, 8)
    assert window(result, KEY_C1) == w(2, 5)
    assert window(result, KEY_F1) == w(8, 9)
    assert window(result, KEY_F2) == w(9, 10)
    assert window(result, KEY_F3) == w(10, 13)
    assert result.schedule.total_days == D(13)


def test_s3_partial_stock_is_sized_to_the_missing_part_and_gives_10() -> None:
    result = plan(materials(chair=D("1.5")))
    [row] = [r for r in result.requirements if r.material_code == "WOOD_CHAIR"]
    assert (row.required, row.planned, row.missing) == (D(4), D("1.5"), D("2.5"))
    assert window(result, KEY_P_CHAIR) == w(0, 2)
    assert window(result, KEY_C1) == w(2, 5)
    assert window(result, KEY_F1) == w(5, 6)
    assert window(result, KEY_F2) == w(6, 7)
    assert window(result, KEY_F3) == w(7, 10)
    assert result.schedule.total_days == D(10)


def test_worked_table_critical_path_and_stage_breakdown() -> None:
    result = plan()  # chair wood missing, the others available (scenario S3)
    s = result.schedule
    assert s.total_days == D(10)
    assert s.critical_path == (KEY_T1, KEY_F1, KEY_F2, KEY_F3)
    # All ties are recorded: T1 chain and P, C1 chain.
    assert set(s.critical_paths) == {
        (KEY_T1, KEY_F1, KEY_F2, KEY_F3),
        (KEY_P_CHAIR, KEY_C1, KEY_F1, KEY_F2, KEY_F3),
    }
    assert s.critical_paths[0] == s.critical_path
    assert s.stage_breakdown == {
        OperationType.PROCUREMENT: D(0),
        OperationType.FABRICATION: D(5),
        OperationType.ASSEMBLY: D(1),
        OperationType.PACKAGING: D(1),
        OperationType.TRANSPORTATION: D(3),
    }
    assert sum(s.stage_breakdown.values()) == s.total_days
    # Procurement runs off the critical path but still shows in the plan windows.
    assert s.stage_windows[OperationType.PROCUREMENT].first_start == D(0)
    assert s.stage_windows[OperationType.PROCUREMENT].last_finish == D(2)
    assert s.stage_windows[OperationType.FABRICATION].last_finish == D(5)


def test_s4_independent_components_run_in_parallel() -> None:
    result = plan(materials(chair=D(10)))
    components_ready = max(
        result.schedule.node_by_key[KEY_T1].ef or D(0), result.schedule.node_by_key[KEY_C1].ef or D(0)
    )
    assert components_ready == D(5)  # max(5, 3), not 8
    assert window(result, KEY_F1)[0] == D(5)


def test_s5_procurement_overlaps_other_component_fabrication() -> None:
    result = plan()
    p_start, p_end = window(result, KEY_P_CHAIR)
    t_start, t_end = window(result, KEY_T1)
    assert p_start is not None and p_end is not None and t_start is not None and t_end is not None
    assert (p_start, p_end) == w(0, 2)
    assert p_start < t_end and t_start < p_end  # the two intervals overlap


def test_s6_final_assembly_waits_for_all_components() -> None:
    result = plan(materials(chair_lead=D(6)))
    assert window(result, KEY_P_CHAIR) == w(0, 6)
    assert window(result, KEY_C1) == w(6, 9)
    assert window(result, KEY_F1) == w(9, 10)  # starts at 9, not 5
    assert window(result, KEY_F2) == w(10, 11)
    assert window(result, KEY_F3) == w(11, 14)
    assert result.schedule.total_days == D(14)


@pytest.mark.parametrize("stock", [materials(), materials(chair=D(10)), materials(table=D(0), chair=D(0))])
def test_s7_s8_packaging_after_assembly_and_transport_after_packaging(stock: dict) -> None:  # type: ignore[type-arg]
    s = plan(stock).schedule.node_by_key
    f1, f2, f3 = s[KEY_F1], s[KEY_F2], s[KEY_F3]
    assert f2.es is not None and f1.ef is not None and f2.es >= f1.ef
    assert f3.es is not None and f2.ef is not None and f3.es >= f2.ef


def test_s9_cyclic_dependency_gives_cycle_error_and_no_schedule() -> None:
    graph = ScheduleGraph(
        (
            ScheduleNode("A", "A", OperationType.FABRICATION, D(1)),
            ScheduleNode("B", "B", OperationType.FABRICATION, D(1)),
        ),
        (("A", "B"), ("B", "A")),
    )
    with pytest.raises(DagValidationError) as err:
        schedule(graph)
    assert err.value.code == "CYCLE"
    assert err.value.issues[0].subjects == ("A", "B")


def test_s10_unknown_lead_time_without_fallback_is_unavailable() -> None:
    result = plan(materials(chair_lead=None))
    s = result.schedule
    assert s.estimate_status is EstimateStatus.UNAVAILABLE
    assert result.estimate_status is EstimateStatus.UNAVAILABLE
    assert result.delivery_date is None
    assert s.total_days is None
    assert s.critical_path == () and s.critical_paths == () and s.stage_breakdown is None
    assert s.known_lower_bound_days == D(10)  # a lower bound only
    assert s.unknown_node_keys == (KEY_P_CHAIR,)
    p, c1, f1 = (s.node_by_key[k] for k in (KEY_P_CHAIR, KEY_C1, KEY_F1))
    assert (p.es, p.ef, p.duration_days) == (D(0), None, None)  # unknown is never zero
    assert (c1.es, c1.ef) == (None, None)
    assert (f1.es, f1.ef) == (None, None)
    assert s.node_by_key[KEY_T1].ef == D(5)  # independent branch stays known


def test_s11_fallback_replaces_unknown_lead_time_and_is_flagged() -> None:
    result = plan(materials(chair_lead=None), fallbacks={OperationType.PROCUREMENT: D(4)})
    s = result.schedule
    assert s.estimate_status is EstimateStatus.AVAILABLE
    assert window(result, KEY_P_CHAIR) == w(0, 4)
    assert window(result, KEY_C1) == w(4, 7)
    assert window(result, KEY_F1) == w(7, 8)
    assert window(result, KEY_F2) == w(8, 9)
    assert window(result, KEY_F3) == w(9, 12)
    assert s.total_days == D(12)
    assert s.fallback_node_keys == (KEY_P_CHAIR,)
    assert s.node_by_key[KEY_P_CHAIR].used_fallback is True
    assert s.node_by_key[KEY_T1].used_fallback is False


def test_s12_zero_duration_packaging_is_a_milestone() -> None:
    result = plan(materials(chair=D(10)), cat=catalog(packaging_days=D(0)))
    assert window(result, KEY_F2) == w(6, 6)
    assert window(result, KEY_F3) == w(6, 9)
    assert result.schedule.total_days == D(9)


def test_s13_no_transport_rate_is_unavailable() -> None:
    result = plan(materials(chair=D(10)), transport=None)
    assert result.schedule.estimate_status is EstimateStatus.UNAVAILABLE
    assert result.delivery_date is None
    assert result.schedule.unknown_node_keys == (KEY_F3,)
    assert result.schedule.known_lower_bound_days == D(7)


def test_s13_fallback_for_transportation_is_used_and_flagged() -> None:
    result = plan(materials(chair=D(10)), transport=None, fallbacks={OperationType.TRANSPORTATION: D(2)})
    assert result.schedule.total_days == D(9)
    assert result.schedule.fallback_node_keys == (KEY_F3,)


def test_s14_weekend_calculation_starts_on_the_following_monday() -> None:
    saturday = date(2026, 11, 28)
    result = plan(materials(chair=D(10)), calculation_date=saturday)
    assert result.start_date == date(2026, 11, 30)
    assert result.delivery_date == date(2026, 12, 11)  # N = 10 from Monday Nov 30


def test_delivery_date_of_the_placeholder_plan() -> None:
    result = plan(materials(chair=D(10)))
    assert result.start_date == WEDNESDAY
    assert result.delivery_date == date(2026, 12, 8)  # Tuesday


def test_unknown_duration_never_becomes_zero_in_totals() -> None:
    graph = ScheduleGraph(
        (
            ScheduleNode("A", "A", OperationType.FABRICATION, D(2)),
            ScheduleNode("B", "B", OperationType.TRANSPORTATION, None),
        ),
        (("A", "B"),),
    )
    result = schedule(graph)
    assert result.total_days is None
    assert result.known_lower_bound_days == D(2)
    assert result.estimate_status is EstimateStatus.UNAVAILABLE


def test_ties_are_broken_by_node_key_in_the_order() -> None:
    graph = ScheduleGraph(
        tuple(ScheduleNode(k, k, OperationType.FABRICATION, D(1)) for k in ("b", "a", "c")),
        (),
    )
    result = schedule(graph)
    assert [n.key for n in result.nodes] == ["a", "b", "c"]
    assert result.critical_path == ("a",)
    assert len(result.critical_paths) == 3
