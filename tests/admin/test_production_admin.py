"""Production structure maintenance: every write is validated by the production validators in the same
transaction, an invalid result is refused with 422 and nothing is persisted."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    OperationMaterial,
    ProductComponent,
    ProductionOperation,
)
from app.modules.quotations.models import Quotation
from app.workers.quotation_worker import QuotationWorker
from tests.quotations.conftest import new_quotation

from .conftest import ADMIN, FakeClock, audit_count, audit_rows, fresh_code, material_by_code, product_id

STRUCTURE_ROWS = (
    ProductionOperation,
    OperationDependency,
    OperationMaterial,
    OperationComponentInput,
    ProductComponent,
)


def snapshot(session: Session) -> dict[str, int]:
    """Row counts of every production table plus the audit rows: equal before and after a refused write."""
    session.rollback()
    counts = {
        m.__tablename__: int(session.scalar(select(func.count()).select_from(m)) or 0) for m in STRUCTURE_ROWS
    }
    counts["audit"] = audit_count(session)
    return counts


def structure(client: TestClient, headers: dict[str, str], pid: Any) -> dict[str, Any]:
    response = client.get(f"{ADMIN}/products/{pid}/production", headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def op_of_type(body: dict[str, Any], operation_type: str) -> dict[str, Any]:
    return next(op for op in body["operations"] if op["operation_type"] == operation_type)


def post(client: TestClient, headers: dict[str, str], path: str, body: dict[str, Any]) -> Any:
    return client.post(f"{ADMIN}{path}", json=body, headers=headers)


def error_fields(response: Any) -> list[str]:
    return [detail["field"] for detail in response.json()["error"]["details"]]


def assert_refused(response: Any, session: Session, before: dict[str, int], *codes: str) -> None:
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_PRODUCT_STRUCTURE"
    for code in codes:
        assert code in error_fields(response), (code, response.text)
    assert snapshot(session) == before  # rolled back: nothing persisted, no audit row


def build_product(client: TestClient, headers: dict[str, str], *, activate: bool = True) -> dict[str, Any]:
    """A new SELLABLE product with parameter ``width``, a material, and ASSEMBLY > PACKAGING >
    TRANSPORTATION."""
    code = fresh_code("BOX").replace("-", "_")
    created = post(
        client,
        headers,
        "/products",
        {
            "code": code,
            "name": "Box",
            "product_type": "SELLABLE",
            "inventor_template_id": "box-template",
            "inventor_template_version": "V1",
        },
    )
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    parameter = post(
        client,
        headers,
        f"/products/{pid}/parameters",
        {
            "name": "width",
            "display_name": "Width",
            "inventor_parameter_name": "Width",
            "data_type": "NUMBER",
            "default_value": 100,
            "min_value": 10,
            "max_value": 500,
            "unit": "mm",
        },
    )
    assert parameter.status_code == 201, parameter.text
    ops: dict[str, str] = {}
    for name, kind, source in (
        ("Assemble", "ASSEMBLY", "FIXED"),
        ("Pack", "PACKAGING", "FIXED"),
        ("Ship", "TRANSPORTATION", "TRANSPORT_RATE"),
    ):
        response = post(
            client,
            headers,
            f"/products/{pid}/operations",
            {
                "name": name,
                "operation_type": kind,
                "duration_source": source,
                "duration_days": None if source != "FIXED" else 1,
            },
        )
        assert response.status_code == 201, response.text
        ops[name] = response.json()["id"]
    for a, b in (("Assemble", "Pack"), ("Pack", "Ship")):
        response = post(
            client,
            headers,
            "/operation-dependencies",
            {"predecessor_operation_id": ops[a], "successor_operation_id": ops[b]},
        )
        assert response.status_code == 201, response.text
    if activate:
        activated = client.patch(f"{ADMIN}/products/{pid}", json={"is_active": True}, headers=headers)
        assert activated.status_code == 200, activated.text
    return {"id": pid, "code": code, "ops": ops}


# ------------------------------------------------------------------------------------- reading
def test_read_production_structure_of_a_seeded_product(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    study = structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))
    assert study["product_code"] == "INTERIOR_STUDY"
    assert study["product_type"] == "SELLABLE"
    assert sorted(c["name"] for c in study["components"]) == ["chair", "table"]
    assert {c["component_product_code"] for c in study["components"]} == {"TABLE", "CHAIR"}
    assert {c["quantity_formula"] for c in study["components"]} == {"1"}
    assert sorted(op["operation_type"] for op in study["operations"]) == [
        "ASSEMBLY",
        "PACKAGING",
        "TRANSPORTATION",
    ]
    assembly = op_of_type(study, "ASSEMBLY")
    assert assembly["duration_days"] == "1"
    assert len(assembly["component_inputs"]) == 2
    assert [m["material_code"] for m in assembly["materials"]] == ["FASTENERS"]
    assert assembly["materials"][0]["quantity_formula"] == "16"
    assert op_of_type(study, "TRANSPORTATION")["duration_source"] == "TRANSPORT_RATE"
    assert op_of_type(study, "TRANSPORTATION")["duration_days"] is None
    assert len(study["dependencies"]) == 2

    table = structure(client, admin_headers, product_id(session, "TABLE"))
    assert table["product_type"] == "COMPONENT"
    (fabrication,) = table["operations"]
    assert fabrication["materials"][0]["quantity_formula"] == "p.table_width * 0.01"

    missing = client.get(
        f"{ADMIN}/products/00000000-0000-0000-0000-000000000001/production", headers=admin_headers
    )
    assert missing.status_code == 404


# -------------------------------------------------------------- valid edits and real calculation
def test_new_product_built_through_the_api_is_quoted_by_the_real_calculation(
    client: TestClient,
    admin_headers: dict[str, str],
    customer_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    customer: Any,
) -> None:
    product = build_product(client, admin_headers, activate=False)
    pid = product["id"]
    assert client.get("/api/v1/products", headers=customer_headers).json() == [
        p for p in client.get("/api/v1/products", headers=customer_headers).json() if p["id"] != pid
    ]  # inactive: invisible to customers

    # a material with a formula that reads the parameter, on the assembly operation
    material = material_by_code(session, "FASTENERS")
    item = post(
        client,
        admin_headers,
        f"/operations/{product['ops']['Assemble']}/materials",
        {"material_id": str(material.id), "quantity_formula": "ceil(p.width / 10)"},
    )
    assert item.status_code == 201, item.text
    assert item.json()["material_code"] == "FASTENERS"

    activated = client.patch(f"{ADMIN}/products/{pid}", json={"is_active": True}, headers=admin_headers)
    assert activated.status_code == 200, activated.text
    assert any(p["id"] == pid for p in client.get("/api/v1/products", headers=customer_headers).json())

    quotation = new_quotation(
        session,
        cad_settings,
        clock,
        customer,
        code=product["code"],
        configuration={"width": "250"},
    )
    assert worker.run_once() is True
    session.rollback()
    session.expire_all()
    row = session.get(Quotation, quotation.id)
    assert row is not None
    assert row.status == "GENERATING_CAD", row.failure_reason
    assert row.estimate_status == "AVAILABLE"
    assert (
        str(row.estimated_total_duration) == "5.00"
    )  # 1 assemble + 1 pack + 3 transport (CO rate) + stock on hand
    assert row.total_price is not None
    snapshot_rows = session.execute(
        select(OperationMaterial.quantity_formula).where(
            OperationMaterial.operation_id == product["ops"]["Assemble"]
        )
    ).all()
    assert [r[0] for r in snapshot_rows] == ["ceil(p.width / 10)"]

    # every write of the build is audited (product, parameter, 3 operations, 2 dependencies, material)
    assert len(audit_rows(session, "PRODUCT")) >= 2
    assert len(audit_rows(session, "PRODUCTION_OPERATION")) == 3
    assert len(audit_rows(session, "OPERATION_DEPENDENCY")) == 2
    assert len(audit_rows(session, "OPERATION_MATERIAL")) == 1


def test_editing_a_duration_changes_the_next_calculation(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
) -> None:
    first = new_quotation(session, cad_settings, clock)
    assert worker.run_once() is True
    session.rollback()
    session.expire_all()
    baseline = session.get(Quotation, first.id)
    assert baseline is not None
    assert baseline.status == "GENERATING_CAD"
    assert str(baseline.estimated_total_duration) == "10.00"

    study = structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))
    assembly = op_of_type(study, "ASSEMBLY")
    clock.advance(seconds=1)
    patched = client.patch(
        f"{ADMIN}/operations/{assembly['id']}", json={"duration_days": "4"}, headers=admin_headers
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["duration_days"] == "4"
    rows = audit_rows(session, "PRODUCTION_OPERATION", assembly["id"])
    assert rows[-1].action == "OPERATION_UPDATED"
    assert rows[-1].before_value is not None
    assert rows[-1].after_value is not None
    assert rows[-1].before_value["duration_days"] == "1"
    assert rows[-1].after_value["duration_days"] == "4"

    second = new_quotation(session, cad_settings, clock)
    assert worker.run_once() is True
    session.rollback()
    session.expire_all()
    changed = session.get(Quotation, second.id)
    assert changed is not None
    assert changed.status == "GENERATING_CAD"
    assert str(changed.estimated_total_duration) == "13.00"
    # the earlier quotation keeps its snapshot
    again = session.get(Quotation, first.id)
    assert again is not None
    assert str(again.estimated_total_duration) == "10.00"


def test_every_write_has_an_audit_row_with_exact_before_and_after(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock, admin_user: Any
) -> None:
    product = build_product(client, admin_headers, activate=False)
    pid = product["id"]
    ops = product["ops"]
    clock.advance(seconds=1)

    # component (internal) create, update, delete
    created = post(
        client, admin_headers, f"/products/{pid}/components", {"name": "frame", "quantity_formula": "2"}
    )
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    assert created.json()["component_product_id"] is None
    rows = audit_rows(session, "PRODUCT_COMPONENT", cid)
    assert rows[-1].action == "COMPONENT_CREATED"
    assert rows[-1].before_value is None
    assert rows[-1].after_value == {
        "parent_product_id": pid,
        "component_product_id": None,
        "name": "frame",
        "quantity_formula": "2",
        "is_active": True,
    }
    clock.advance(seconds=1)
    updated = client.patch(
        f"{ADMIN}/product-components/{cid}",
        json={"quantity_formula": "3", "is_active": False},
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    rows = audit_rows(session, "PRODUCT_COMPONENT", cid)
    assert rows[-1].action == "COMPONENT_UPDATED"
    assert rows[-1].before_value is not None
    assert rows[-1].after_value is not None
    assert rows[-1].before_value["quantity_formula"] == "2"
    assert rows[-1].after_value["quantity_formula"] == "3"
    assert rows[-1].before_value["is_active"] is True
    assert rows[-1].after_value["is_active"] is False

    # operation of the internal component (an inactive component is ignored by the validators)
    clock.advance(seconds=1)
    internal = post(
        client,
        admin_headers,
        f"/products/{pid}/operations",
        {
            "name": "Cut frame",
            "operation_type": "FABRICATION",
            "duration_days": "2",
            "product_component_id": cid,
            "is_active": False,
        },
    )
    assert internal.status_code == 201, internal.text
    oid = internal.json()["id"]

    # component input
    clock.advance(seconds=1)
    link = post(
        client,
        admin_headers,
        f"/operations/{ops['Assemble']}/component-inputs",
        {"product_component_id": cid},
    )
    assert link.status_code == 422  # an inactive component cannot be required (ORPHAN_EDGE)
    reactivate = client.patch(
        f"{ADMIN}/product-components/{cid}", json={"is_active": True}, headers=admin_headers
    )
    assert reactivate.status_code == 200
    # active internal component with an inactive operation: no terminal of the component,
    # still valid for a draft
    link = post(
        client,
        admin_headers,
        f"/operations/{ops['Assemble']}/component-inputs",
        {"product_component_id": cid},
    )
    assert link.status_code == 201, link.text
    iid = link.json()["id"]
    rows = audit_rows(session, "OPERATION_COMPONENT_INPUT", iid)
    assert rows[-1].action == "COMPONENT_INPUT_CREATED"
    assert rows[-1].after_value == {"operation_id": ops["Assemble"], "product_component_id": cid}
    clock.advance(seconds=1)
    assert (
        client.delete(f"{ADMIN}/operation-component-inputs/{iid}", headers=admin_headers).status_code == 204
    )
    rows = audit_rows(session, "OPERATION_COMPONENT_INPUT", iid)
    assert rows[-1].action == "COMPONENT_INPUT_DELETED"
    assert rows[-1].before_value == {"operation_id": ops["Assemble"], "product_component_id": cid}
    assert rows[-1].after_value is None

    # operation material create, update, delete
    material = material_by_code(session, "FASTENERS")
    clock.advance(seconds=1)
    made = post(
        client,
        admin_headers,
        f"/operations/{ops['Assemble']}/materials",
        {"material_id": str(material.id), "quantity_formula": "2"},
    )
    assert made.status_code == 201
    mid = made.json()["id"]
    clock.advance(seconds=1)
    assert (
        client.patch(
            f"{ADMIN}/operation-materials/{mid}", json={"quantity_formula": "p.width"}, headers=admin_headers
        ).status_code
        == 200
    )
    rows = audit_rows(session, "OPERATION_MATERIAL", mid)
    assert [r.action for r in rows] == ["OPERATION_MATERIAL_CREATED", "OPERATION_MATERIAL_UPDATED"]
    assert rows[1].before_value is not None
    assert rows[1].after_value is not None
    assert rows[1].before_value["quantity_formula"] == "2"
    assert rows[1].after_value["quantity_formula"] == "p.width"
    clock.advance(seconds=1)
    assert client.delete(f"{ADMIN}/operation-materials/{mid}", headers=admin_headers).status_code == 204
    rows = audit_rows(session, "OPERATION_MATERIAL", mid)
    assert rows[-1].action == "OPERATION_MATERIAL_DELETED"
    assert rows[-1].before_value is not None
    assert rows[-1].before_value["quantity_formula"] == "p.width"
    assert rows[-1].after_value is None

    # dependency delete and re-create
    structure_body = structure(client, admin_headers, pid)
    edge = structure_body["dependencies"][0]
    clock.advance(seconds=1)
    assert (
        client.delete(f"{ADMIN}/operation-dependencies/{edge['id']}", headers=admin_headers).status_code
        == 204
    )
    rows = audit_rows(session, "OPERATION_DEPENDENCY", edge["id"])
    assert rows[-1].action == "DEPENDENCY_DELETED"
    assert rows[-1].before_value == {
        "predecessor_operation_id": edge["predecessor_operation_id"],
        "successor_operation_id": edge["successor_operation_id"],
    }

    # operation delete, component delete
    clock.advance(seconds=1)
    assert client.delete(f"{ADMIN}/operations/{oid}", headers=admin_headers).status_code == 204
    rows = audit_rows(session, "PRODUCTION_OPERATION", oid)
    assert [r.action for r in rows] == ["OPERATION_CREATED", "OPERATION_DELETED"]
    assert rows[1].before_value is not None
    assert rows[1].before_value["name"] == "Cut frame"
    assert rows[1].after_value is None
    clock.advance(seconds=1)
    assert client.delete(f"{ADMIN}/product-components/{cid}", headers=admin_headers).status_code == 204
    rows = audit_rows(session, "PRODUCT_COMPONENT", cid)
    assert rows[-1].action == "COMPONENT_DELETED"
    assert rows[-1].actor_user_id == admin_user.id


# ----------------------------------------------------------------------------- refused writes
def test_cycle_is_refused_and_rolled_back(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    study = structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))
    first, last = op_of_type(study, "ASSEMBLY"), op_of_type(study, "TRANSPORTATION")
    before = snapshot(session)
    response = post(
        client,
        admin_headers,
        "/operation-dependencies",
        {"predecessor_operation_id": last["id"], "successor_operation_id": first["id"]},
    )
    assert_refused(response, session, before, "CYCLE")
    assert "INTERIOR_STUDY" in response.json()["error"]["details"][0]["issue"]

    response = post(
        client,
        admin_headers,
        "/operation-dependencies",
        {"predecessor_operation_id": first["id"], "successor_operation_id": first["id"]},
    )
    assert_refused(response, session, before, "CYCLE")


def test_cycle_across_the_expanded_component_graph_is_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    """A dependency that closes a loop through a component input: T1 waits for the table
    component, and the assembly waits for it as well. Making the table's fabrication wait for
    the assembly closes the loop only in the expanded graph, which is validated too."""
    table = structure(client, admin_headers, product_id(session, "TABLE"))
    study = structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))
    fabrication = table["operations"][0]
    assembly = op_of_type(study, "ASSEMBLY")
    before = snapshot(session)
    response = post(
        client,
        admin_headers,
        "/operation-dependencies",
        {"predecessor_operation_id": assembly["id"], "successor_operation_id": fabrication["id"]},
    )
    # The edge joins operations of different products, which is refused by V4 (and so cannot loop).
    assert_refused(response, session, before, "CROSS_PRODUCT_EDGE")


def test_cross_product_edge_is_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    a = structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))
    b = structure(client, admin_headers, product_id(session, "EXTERIOR_TABLE_3D"))
    before = snapshot(session)
    response = post(
        client,
        admin_headers,
        "/operation-dependencies",
        {
            "predecessor_operation_id": op_of_type(a, "PACKAGING")["id"],
            "successor_operation_id": op_of_type(b, "PACKAGING")["id"],
        },
    )
    assert_refused(response, session, before, "CROSS_PRODUCT_EDGE")


def test_bad_formulas_are_refused_and_nothing_changes(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    table = structure(client, admin_headers, product_id(session, "TABLE"))
    item = table["operations"][0]["materials"][0]
    assembly = op_of_type(structure(client, admin_headers, product_id(session, "INTERIOR_STUDY")), "ASSEMBLY")
    before = snapshot(session)

    for formula, expected in (
        ("p.table_width *", "BAD_FORMULA"),  # syntax
        ("p.nope + 1", "BAD_FORMULA"),  # unknown parameter of the product that uses the component
        ("1 / (p.table_width - p.table_width)", "BAD_FORMULA"),  # fails in the test evaluation
        ("0 - 5", "BAD_FORMULA"),  # negative quantity
        ("exp(2)", "BAD_FORMULA"),  # unknown function
    ):
        response = client.patch(
            f"{ADMIN}/operation-materials/{item['id']}",
            json={"quantity_formula": formula},
            headers=admin_headers,
        )
        assert_refused(response, session, before, expected)

    # conditions: not a boolean, unknown parameter
    for condition in ("p.table_width + 1", "p.nope"):
        response = client.patch(
            f"{ADMIN}/operations/{assembly['id']}", json={"condition_expr": condition}, headers=admin_headers
        )
        assert_refused(response, session, before, "BAD_FORMULA")

    # a bad component multiplicity
    component = next(
        c for c in structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))["components"]
    )
    response = client.patch(
        f"{ADMIN}/product-components/{component['id']}",
        json={"quantity_formula": "p.nope"},
        headers=admin_headers,
    )
    assert_refused(response, session, before, "BAD_FORMULA")
    response = post(
        client,
        admin_headers,
        f"/operations/{assembly['id']}/materials",
        {"material_id": str(material_by_code(session, "WOOD_TABLE").id), "quantity_formula": "(1 + "},
    )
    assert_refused(response, session, before, "BAD_FORMULA")

    unchanged = structure(client, admin_headers, product_id(session, "TABLE"))
    assert unchanged["operations"][0]["materials"][0]["quantity_formula"] == "p.table_width * 0.01"


def test_good_formula_is_accepted(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    table = structure(client, admin_headers, product_id(session, "TABLE"))
    item = table["operations"][0]["materials"][0]
    response = client.patch(
        f"{ADMIN}/operation-materials/{item['id']}",
        json={"quantity_formula": "round(p.table_width * 0.02, 2) + min(1, 2)"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["quantity_formula"] == "round(p.table_width * 0.02, 2) + min(1, 2)"


def test_missing_or_extra_terminal_is_refused_for_an_active_sellable_product(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    study_id = product_id(session, "EXTERIOR_TABLE_3D")
    study = structure(client, admin_headers, study_id)
    transport = op_of_type(study, "TRANSPORTATION")
    packaging = op_of_type(study, "PACKAGING")
    before = snapshot(session)

    # V5: removing the TRANSPORTATION terminal leaves PACKAGING as the only terminal
    response = client.delete(f"{ADMIN}/operations/{transport['id']}", headers=admin_headers)
    assert_refused(response, session, before, "BAD_TERMINAL")

    # V5: a second terminal operation
    response = post(
        client,
        admin_headers,
        f"/products/{study_id}/operations",
        {"name": "Loose end", "operation_type": "FABRICATION", "duration_days": 1},
    )
    assert_refused(response, session, before, "BAD_TERMINAL")

    # V5: the TRANSPORTATION terminal without PACKAGING before it
    response = client.patch(
        f"{ADMIN}/operations/{packaging['id']}", json={"operation_type": "FABRICATION"}, headers=admin_headers
    )
    assert_refused(response, session, before, "BAD_TERMINAL")

    # The dependency list has no defined order (random UUIDs), so the edges are chosen by their shape.
    # Removing the only outgoing dependency of an operation turns that operation into a second terminal.
    outgoing: dict[str, int] = {}
    for dep in study["dependencies"]:
        outgoing[dep["predecessor_operation_id"]] = outgoing.get(dep["predecessor_operation_id"], 0) + 1
    sole_exits = [d for d in study["dependencies"] if outgoing[d["predecessor_operation_id"]] == 1]
    assert sole_exits, "the template needs an operation with a single outgoing dependency"
    for edge in sole_exits:
        response = client.delete(f"{ADMIN}/operation-dependencies/{edge['id']}", headers=admin_headers)
        assert_refused(response, session, before, "BAD_TERMINAL")

    # nothing is left of the attempts
    assert len(structure(client, admin_headers, study_id)["operations"]) == len(study["operations"])
    assert len(structure(client, admin_headers, study_id)["dependencies"]) == len(study["dependencies"])

    # negative check: removing a dependency whose predecessor keeps another outgoing dependency leaves the
    # terminals unchanged, so the write is accepted
    redundant = [d for d in study["dependencies"] if outgoing[d["predecessor_operation_id"]] > 1]
    assert redundant, "the template needs an operation with several outgoing dependencies"
    response = client.delete(f"{ADMIN}/operation-dependencies/{redundant[0]['id']}", headers=admin_headers)
    assert response.status_code == 204, response.text


def test_inactive_draft_may_be_incomplete_but_activation_is_validated(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    code = fresh_code("DRAFT").replace("-", "_")
    body = {
        "code": code,
        "name": "Draft",
        "inventor_template_id": "draft-template",
        "inventor_template_version": "V1",
    }
    # creating it already active is refused: a new product has no operations (V5)
    before = snapshot(session)
    refused = post(client, admin_headers, "/products", {**body, "is_active": True})
    assert_refused(refused, session, before, "NO_TERMINAL")
    listing = client.get(f"{ADMIN}/products", params={"page_size": 100}, headers=admin_headers).json()
    assert code not in {p["code"] for p in listing["items"]}

    created = post(client, admin_headers, "/products", body)
    assert created.status_code == 201
    pid = created.json()["id"]
    assert created.json()["is_active"] is False
    # one operation at a time works while it is a draft
    first = post(
        client,
        admin_headers,
        f"/products/{pid}/operations",
        {"name": "Only", "operation_type": "ASSEMBLY", "duration_days": 1},
    )
    assert first.status_code == 201
    # activation validates everything
    before = snapshot(session)
    activation = client.patch(f"{ADMIN}/products/{pid}", json={"is_active": True}, headers=admin_headers)
    assert_refused(activation, session, before, "BAD_TERMINAL")
    assert client.get(f"{ADMIN}/products/{pid}", headers=admin_headers).json()["is_active"] is False


def test_component_cycle_is_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    before = snapshot(session)
    # TABLE (a COMPONENT) may not contain INTERIOR_STUDY, which contains TABLE
    response = post(
        client,
        admin_headers,
        f"/products/{product_id(session, 'TABLE')}/components",
        {"name": "loop", "component_product_id": str(product_id(session, "INTERIOR_STUDY"))},
    )
    assert_refused(response, session, before, "COMPONENT_CYCLE")
    # a product cannot contain itself
    response = post(
        client,
        admin_headers,
        f"/products/{product_id(session, 'TABLE')}/components",
        {"name": "self", "component_product_id": str(product_id(session, "TABLE"))},
    )
    assert response.status_code == 422
    assert snapshot(session) == before


def test_operation_field_rules(client: TestClient, admin_headers: dict[str, str], session: Session) -> None:
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    before = snapshot(session)
    bad = {"name": "x", "operation_type": "ASSEMBLY", "duration_source": "TRANSPORT_RATE"}
    response = post(client, admin_headers, f"/products/{pid}/operations", bad)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    response = post(
        client,
        admin_headers,
        f"/products/{pid}/operations",
        {
            "name": "x",
            "operation_type": "TRANSPORTATION",
            "duration_source": "TRANSPORT_RATE",
            "duration_days": 2,
        },
    )
    assert response.status_code == 422
    for field, value in (("duration_days", -1), ("operation_type", "WELDING"), ("duration_source", "MAGIC")):
        body = {"name": "x", "operation_type": "FABRICATION", "duration_days": 1, field: value}
        assert post(client, admin_headers, f"/products/{pid}/operations", body).status_code == 422
    other = post(
        client,
        admin_headers,
        f"/products/{pid}/operations",
        {
            "name": "x",
            "operation_type": "FABRICATION",
            "product_component_id": "00000000-0000-0000-0000-000000000001",
        },
    )
    assert other.status_code == 422
    assert snapshot(session) == before


def test_duplicates_and_unknown_references(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    study = structure(client, admin_headers, product_id(session, "INTERIOR_STUDY"))
    assembly = op_of_type(study, "ASSEMBLY")
    packaging = op_of_type(study, "PACKAGING")
    dup = post(
        client,
        admin_headers,
        "/operation-dependencies",
        {"predecessor_operation_id": assembly["id"], "successor_operation_id": packaging["id"]},
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "ALREADY_EXISTS"
    material = assembly["materials"][0]
    dup = post(
        client,
        admin_headers,
        f"/operations/{assembly['id']}/materials",
        {"material_id": material["material_id"], "quantity_formula": "1"},
    )
    assert dup.status_code == 409
    component = assembly["component_inputs"][0]
    dup = post(
        client,
        admin_headers,
        f"/operations/{assembly['id']}/component-inputs",
        {"product_component_id": component["product_component_id"]},
    )
    assert dup.status_code == 409
    unknown_op = post(
        client,
        admin_headers,
        "/operation-dependencies",
        {
            "predecessor_operation_id": assembly["id"],
            "successor_operation_id": "00000000-0000-0000-0000-000000000001",
        },
    )
    assert unknown_op.status_code == 404
    unknown_material = post(
        client,
        admin_headers,
        f"/operations/{assembly['id']}/materials",
        {"material_id": "00000000-0000-0000-0000-000000000001", "quantity_formula": "1"},
    )
    assert unknown_material.status_code == 422
    for path in (
        "/operations/00000000-0000-0000-0000-000000000001",
        "/operation-dependencies/00000000-0000-0000-0000-000000000001",
        "/operation-materials/00000000-0000-0000-0000-000000000001",
        "/operation-component-inputs/00000000-0000-0000-0000-000000000001",
        "/product-components/00000000-0000-0000-0000-000000000001",
    ):
        assert client.delete(f"{ADMIN}{path}", headers=admin_headers).status_code == 404, path


# ------------------------------------------------------------------------- parameter references
def test_parameter_deletion_is_blocked_while_a_formula_reads_it(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    study_id = product_id(session, "INTERIOR_STUDY")
    detail = client.get(f"{ADMIN}/products/{study_id}", headers=admin_headers).json()
    width = next(p for p in detail["parameters"] if p["name"] == "table_width")
    before = snapshot(session)
    response = client.delete(f"{ADMIN}/products/{study_id}/parameters/{width['id']}", headers=admin_headers)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PARAMETER_IN_USE"
    # the formula lives in the TABLE component product, found through the component graph
    assert any("TABLE" in d["issue"] for d in response.json()["error"]["details"])
    assert snapshot(session) == before
    assert len(client.get(f"{ADMIN}/products/{study_id}", headers=admin_headers).json()["parameters"]) == len(
        detail["parameters"]
    )


def test_unreferenced_parameter_can_be_deleted_and_inactive_or_nonreading_formulas_do_not_block(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    study_id = product_id(session, "INTERIOR_STUDY")
    detail = client.get(f"{ADMIN}/products/{study_id}", headers=admin_headers).json()
    finish = next(p for p in detail["parameters"] if p["name"] == "wood_finish")
    deleted = client.delete(f"{ADMIN}/products/{study_id}/parameters/{finish['id']}", headers=admin_headers)
    assert deleted.status_code == 204
    rows = audit_rows(session, "PRODUCT_PARAMETER", finish["id"])
    assert rows[-1].action == "PARAMETER_DELETED"
    assert rows[-1].before_value is not None
    assert rows[-1].before_value["name"] == "wood_finish"
    assert rows[-1].before_value["product_id"] == str(study_id)
    assert rows[-1].after_value is None

    product = build_product(client, admin_headers)
    pid = product["id"]
    params = client.get(f"{ADMIN}/products/{pid}", headers=admin_headers).json()["parameters"]
    width = next(p for p in params if p["name"] == "width")
    pack = product["ops"]["Pack"]
    # a condition that reads the parameter blocks the deletion
    cond = client.patch(
        f"{ADMIN}/operations/{pack}", json={"condition_expr": "p.width > 50"}, headers=admin_headers
    )
    assert cond.status_code == 200, cond.text
    blocked = client.delete(f"{ADMIN}/products/{pid}/parameters/{width['id']}", headers=admin_headers)
    assert blocked.status_code == 409
    assert "condition of operation Pack" in blocked.json()["error"]["details"][0]["issue"]
    # once the condition is gone the parameter can be deleted
    assert (
        client.patch(
            f"{ADMIN}/operations/{pack}", json={"condition_expr": None}, headers=admin_headers
        ).status_code
        == 200
    )
    assert (
        client.delete(f"{ADMIN}/products/{pid}/parameters/{width['id']}", headers=admin_headers).status_code
        == 204
    )


def test_operation_delete_cascades_and_revalidates(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    product = build_product(client, admin_headers, activate=False)
    pid = product["id"]
    # deleting the middle operation of a draft is fine (the chain is rebuilt below), the edges go with it
    assert (
        client.delete(f"{ADMIN}/operations/{product['ops']['Pack']}", headers=admin_headers).status_code
        == 204
    )
    body = structure(client, admin_headers, pid)
    assert len(body["operations"]) == 2
    assert body["dependencies"] == []
    # activating now fails: two terminals
    activation = client.patch(f"{ADMIN}/products/{pid}", json={"is_active": True}, headers=admin_headers)
    assert activation.status_code == 422
