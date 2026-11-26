"""Admin products and parameters: type-system validation, template id rules, audit rows."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.modules.products.models import Product, ProductParameter
from tests.quotations.conftest import new_quotation

from .conftest import ADMIN, FakeClock, audit_count, audit_rows, fresh_code, product_id


def new_product(client: TestClient, headers: dict[str, str], **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": fresh_code("P").replace("-", "_"),
        "name": "Test product",
        "inventor_template_id": "test-template",
        "inventor_template_version": "V1",
    }
    body.update(overrides)
    response = client.post(f"{ADMIN}/products", json=body, headers=headers)
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result


def parameter_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "depth",
        "display_name": "Depth",
        "data_type": "NUMBER",
        "min_value": 1,
        "max_value": 10,
    }
    body.update(overrides)
    return body


def add_parameter(client: TestClient, headers: dict[str, str], pid: str, **overrides: Any) -> Any:
    return client.post(
        f"{ADMIN}/products/{pid}/parameters", json=parameter_body(**overrides), headers=headers
    )


def issues(response: Any) -> dict[str, str]:
    return {d["field"]: d["issue"] for d in response.json()["error"]["details"]}


# ------------------------------------------------------------------------------------ products
def test_list_includes_components_and_inactive_products(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    inactive = new_product(client, admin_headers)
    listing = client.get(f"{ADMIN}/products", params={"page_size": 100}, headers=admin_headers).json()
    codes = {p["code"]: p for p in listing["items"]}
    assert {"TABLE", "CHAIR", "INTERIOR_STUDY", inactive["code"]} <= set(codes)
    assert codes["TABLE"]["product_type"] == "COMPONENT"
    assert codes[inactive["code"]]["is_active"] is False
    only_components = client.get(
        f"{ADMIN}/products", params={"product_type": "COMPONENT"}, headers=admin_headers
    ).json()
    assert {p["code"] for p in only_components["items"]} == {"TABLE", "CHAIR"}
    only_inactive = client.get(
        f"{ADMIN}/products", params={"is_active": "false"}, headers=admin_headers
    ).json()
    assert [p["code"] for p in only_inactive["items"]] == [inactive["code"]]
    assert (
        client.get(f"{ADMIN}/products", params={"product_type": "OTHER"}, headers=admin_headers).status_code
        == 422
    )


def test_create_update_product_with_audit(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    created = new_product(client, admin_headers, description="d", category="furniture")
    assert created["is_active"] is False
    assert created["parameters"] == []
    rows = audit_rows(session, "PRODUCT", created["id"])
    assert rows[0].action == "PRODUCT_CREATED"
    assert rows[0].before_value is None
    assert rows[0].after_value == {
        "code": created["code"],
        "name": "Test product",
        "description": "d",
        "category": "furniture",
        "product_type": "SELLABLE",
        "image_reference": None,
        "inventor_template_id": "test-template",
        "inventor_template_version": "V1",
        "is_active": False,
    }
    clock.advance(seconds=1)
    patched = client.patch(
        f"{ADMIN}/products/{created['id']}",
        json={"name": "Renamed", "category": None, "inventor_template_version": "V2"},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Renamed"
    assert patched.json()["category"] is None
    assert patched.json()["description"] == "d"
    rows = audit_rows(session, "PRODUCT", created["id"])
    assert rows[-1].action == "PRODUCT_UPDATED"
    assert rows[-1].before_value is not None
    assert rows[-1].after_value is not None
    assert rows[-1].before_value["name"] == "Test product"
    assert rows[-1].before_value["inventor_template_version"] == "V1"
    assert rows[-1].after_value["name"] == "Renamed"
    assert rows[-1].after_value["inventor_template_version"] == "V2"
    assert rows[-1].after_value["category"] is None

    detail = client.get(f"{ADMIN}/products/{created['id']}", headers=admin_headers)
    assert detail.status_code == 200
    assert detail.json()["name"] == "Renamed"
    assert (
        client.get(
            f"{ADMIN}/products/00000000-0000-0000-0000-000000000001", headers=admin_headers
        ).status_code
        == 404
    )


def test_product_validation(client: TestClient, admin_headers: dict[str, str], session: Session) -> None:
    existing = client.post(
        f"{ADMIN}/products",
        json={"code": "TABLE", "name": "x", "product_type": "COMPONENT"},
        headers=admin_headers,
    )
    assert existing.status_code == 409
    assert existing.json()["error"]["code"] == "ALREADY_EXISTS"

    base: dict[str, Any] = {
        "code": "OK_CODE",
        "name": "x",
        "inventor_template_id": "tpl",
        "inventor_template_version": "1",
    }
    for override in (
        {"code": "lower"},
        {"code": "HAS SPACE"},
        {"name": ""},
        {"product_type": "OTHER"},
        {"unknown_field": 1},
        {"inventor_template_id": None},  # SELLABLE needs a template
        {"inventor_template_version": None},
    ):
        response = client.post(f"{ADMIN}/products", json={**base, **override}, headers=admin_headers)
        assert response.status_code == 422, override
    assert session.scalar(select(Product.id).where(Product.code == "OK_CODE")) is None
    # a COMPONENT needs no template
    component = client.post(
        f"{ADMIN}/products",
        json={"code": "PLAIN_PART", "name": "Part", "product_type": "COMPONENT"},
        headers=admin_headers,
    )
    assert component.status_code == 201
    assert component.json()["inventor_template_id"] is None


def test_template_id_is_a_logical_id_never_a_path(client: TestClient, admin_headers: dict[str, str]) -> None:
    pid = new_product(client, admin_headers)["id"]
    for bad in (
        "../etc/passwd",
        "a/b",
        "C:\\templates\\x.ipt",
        "/abs/path",
        ".hidden",
        "UPPER",
        "with space",
        "x" * 101,
        "",
    ):
        response = client.patch(
            f"{ADMIN}/products/{pid}", json={"inventor_template_id": bad}, headers=admin_headers
        )
        assert response.status_code == 422, bad
    for good in ("music-box", "drone.chassis_v2", "a1"):
        response = client.patch(
            f"{ADMIN}/products/{pid}", json={"inventor_template_id": good}, headers=admin_headers
        )
        assert response.status_code == 200, good
    # the code and the type cannot be edited
    for field, value in (("code", "OTHER"), ("product_type", "COMPONENT")):
        assert (
            client.patch(f"{ADMIN}/products/{pid}", json={field: value}, headers=admin_headers).status_code
            == 422
        )
    # a SELLABLE product cannot lose its template
    assert (
        client.patch(
            f"{ADMIN}/products/{pid}", json={"inventor_template_id": None}, headers=admin_headers
        ).status_code
        == 422
    )


# ---------------------------------------------------------------------------------- parameters
def test_parameter_create_audit_and_response(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    pid = new_product(client, admin_headers)["id"]
    response = add_parameter(
        client,
        admin_headers,
        pid,
        inventor_parameter_name="Depth_mm",
        default_value="2.50",
        step_value="0.5",
        unit="mm",
        min_value="1.0",
        display_order=3,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["name"], body["data_type"], body["default_value"]) == ("depth", "NUMBER", "2.5")
    assert (body["min_value"], body["max_value"], body["step_value"]) == ("1", "10", "0.5")
    assert body["inventor_parameter_name"] == "Depth_mm"
    assert body["is_required"] is True
    rows = audit_rows(session, "PRODUCT_PARAMETER", body["id"])
    assert len(rows) == 1
    assert rows[0].action == "PARAMETER_CREATED"
    assert rows[0].before_value is None
    assert rows[0].after_value is not None
    assert rows[0].after_value["product_id"] == pid
    assert rows[0].after_value["name"] == "depth"
    assert rows[0].after_value["default_value"] == "2.5"
    assert rows[0].after_value["min_value"] == "1"
    # the customer-facing definition reads the new parameter
    detail = client.get(f"{ADMIN}/products/{pid}", headers=admin_headers).json()
    assert [p["name"] for p in detail["parameters"]] == ["depth"]
    stored = session.scalars(select(ProductParameter).where(ProductParameter.product_id == pid)).one()
    assert stored.default_value == "2.5"  # a non-integral default is stored as canonical text


def test_parameter_type_system_validation(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    pid = new_product(client, admin_headers)["id"]
    before = audit_count(session)

    def refused(field: str, **overrides: Any) -> None:
        response = add_parameter(client, admin_headers, pid, **overrides)
        assert response.status_code == 422, (overrides, response.text)
        assert response.json()["error"]["code"] == "VALIDATION_FAILED"
        assert any(field in key for key in issues(response)), (field, issues(response))

    refused("name", name="Bad Name")
    refused("name", name="9lives")
    refused("name", name="UPPER")
    refused("name", name="")
    refused("min_value", min_value=10, max_value=1)  # min <= max
    refused("step_value", step_value=0)  # step > 0
    refused("step_value", step_value=-1)
    refused("default_value", default_value=11)  # above max
    refused("default_value", default_value=0)  # below min
    refused("default_value", default_value="abc")
    refused("default_value", default_value=True)
    refused("default_value", default_value=2.5, step_value=2)  # not in step (from min 1: 1, 3, 5, ...)
    refused("options", data_type="ENUM", min_value=None, max_value=None)  # ENUM needs options
    refused("options", data_type="ENUM", min_value=None, max_value=None, options=[])
    refused(
        "options",
        data_type="ENUM",
        min_value=None,
        max_value=None,
        options=[{"value": "a", "label": "A"}, {"value": "a", "label": "B"}],
    )
    refused(
        "default_value",
        data_type="ENUM",
        min_value=None,
        max_value=None,
        options=[{"value": "a", "label": "A"}],
        default_value="b",
    )
    refused("min_value", data_type="BOOLEAN")  # limits only for numbers
    refused(
        "options", data_type="BOOLEAN", min_value=None, max_value=None, options=[{"value": "a", "label": "A"}]
    )
    refused("default_value", data_type="BOOLEAN", min_value=None, max_value=None, default_value="yes")
    refused("min_value", data_type="INTEGER", min_value="1.5", max_value=10)
    refused("default_value", data_type="INTEGER", default_value="2.5")
    refused("data_type", data_type="DATE")
    assert add_parameter(client, admin_headers, pid, bogus=1).status_code == 422
    assert audit_count(session) == before
    assert session.scalars(select(ProductParameter).where(ProductParameter.product_id == pid)).all() == []

    # the valid forms of every type
    assert (
        add_parameter(
            client, admin_headers, pid, name="count", data_type="INTEGER", default_value=3, step_value=1
        ).status_code
        == 201
    )
    assert (
        add_parameter(
            client,
            admin_headers,
            pid,
            name="flag",
            data_type="BOOLEAN",
            min_value=None,
            max_value=None,
            default_value=False,
        ).status_code
        == 201
    )
    enum = add_parameter(
        client,
        admin_headers,
        pid,
        name="finish",
        data_type="ENUM",
        min_value=None,
        max_value=None,
        default_value="b",
        options=[{"value": "a", "label": "A"}, {"value": "b", "label": "B"}],
        is_required=False,
    )
    assert enum.status_code == 201, enum.text
    assert enum.json()["options"] == [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}]
    # optional inventor name
    assert add_parameter(client, admin_headers, pid, name="plain").json()["inventor_parameter_name"] is None
    # duplicate name
    duplicate = add_parameter(client, admin_headers, pid, name="plain")
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "ALREADY_EXISTS"
    # unknown product
    assert add_parameter(client, admin_headers, "00000000-0000-0000-0000-000000000001").status_code == 404


def test_parameter_update_is_validated_as_a_whole_and_audited(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    pid = new_product(client, admin_headers)["id"]
    parameter = add_parameter(client, admin_headers, pid, default_value=5).json()
    url = f"{ADMIN}/products/{pid}/parameters/{parameter['id']}"
    clock.advance(seconds=1)

    ok = client.patch(
        url, json={"max_value": 20, "display_name": "Depth (mm)", "unit": "mm"}, headers=admin_headers
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["max_value"] == "20"
    assert ok.json()["min_value"] == "1"  # not sent, unchanged
    rows = audit_rows(session, "PRODUCT_PARAMETER", parameter["id"])
    assert rows[-1].action == "PARAMETER_UPDATED"
    assert rows[-1].before_value is not None
    assert rows[-1].after_value is not None
    assert rows[-1].before_value["max_value"] == "10"
    assert rows[-1].after_value["max_value"] == "20"
    assert rows[-1].before_value["display_name"] == "Depth"
    assert rows[-1].after_value["display_name"] == "Depth (mm)"

    # the merged definition must stay valid: the default 5 is outside the new range
    refused = client.patch(url, json={"min_value": 8}, headers=admin_headers)
    assert refused.status_code == 422
    assert "body.default_value" in issues(refused)
    assert client.patch(url, json={"max_value": 0}, headers=admin_headers).status_code == 422  # below min
    assert client.patch(url, json={"display_name": None}, headers=admin_headers).status_code == 422
    assert (
        client.patch(url, json={"name": "other"}, headers=admin_headers).status_code == 422
    )  # name is fixed
    # clearing the default is allowed
    cleared = client.patch(url, json={"default_value": None}, headers=admin_headers)
    assert cleared.status_code == 200
    assert cleared.json()["default_value"] is None
    assert (
        client.patch(
            f"{ADMIN}/products/{pid}/parameters/00000000-0000-0000-0000-000000000001",
            json={},
            headers=admin_headers,
        ).status_code
        == 404
    )


def test_data_type_change_is_refused_when_quotations_carry_the_parameter(
    client: TestClient,
    admin_headers: dict[str, str],
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
) -> None:
    study_id = product_id(session, "INTERIOR_STUDY")
    quotation = new_quotation(session, cad_settings, clock)  # configuration holds table_width and wood_finish
    assert quotation.configuration["table_width"] == "1200"
    parameters = client.get(f"{ADMIN}/products/{study_id}", headers=admin_headers).json()["parameters"]
    width = next(p for p in parameters if p["name"] == "table_width")
    response = client.patch(
        f"{ADMIN}/products/{study_id}/parameters/{width['id']}",
        json={"data_type": "INTEGER", "step_value": None},
        headers=admin_headers,
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PARAMETER_IN_USE"
    # other edits of the same parameter are fine (quotations keep their own snapshot)
    ok = client.patch(
        f"{ADMIN}/products/{study_id}/parameters/{width['id']}",
        json={"display_name": "Width"},
        headers=admin_headers,
    )
    assert ok.status_code == 200
    # a parameter no quotation carries can change type
    pid = new_product(client, admin_headers)["id"]
    fresh = add_parameter(client, admin_headers, pid, default_value=5).json()
    changed = client.patch(
        f"{ADMIN}/products/{pid}/parameters/{fresh['id']}",
        json={"data_type": "INTEGER", "min_value": 1, "max_value": 10},
        headers=admin_headers,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["data_type"] == "INTEGER"


def test_type_change_that_breaks_a_formula_is_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    """A parameter used in arithmetic cannot become an ENUM: ENUM values are not formula inputs,
    so the formula would refer to an unknown parameter. The structure validation catches it."""
    study_id = product_id(session, "INTERIOR_STUDY")
    parameters = client.get(f"{ADMIN}/products/{study_id}", headers=admin_headers).json()["parameters"]
    width = next(p for p in parameters if p["name"] == "table_width")
    response = client.patch(
        f"{ADMIN}/products/{study_id}/parameters/{width['id']}",
        json={
            "data_type": "ENUM",
            "min_value": None,
            "max_value": None,
            "step_value": None,
            "default_value": "a",
            "options": [{"value": "a", "label": "A"}],
        },
        headers=admin_headers,
    )
    # no quotation exists yet in this database, so the cheap check passes and the formula check decides
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_PRODUCT_STRUCTURE"
    assert "BAD_FORMULA" in {d["field"] for d in response.json()["error"]["details"]}
