"""Admin panel: formulas that read ENUM options (p.<parameter>_<option>) and the rules around them."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from .conftest import ADMIN, material_by_code, product_id
from .test_production_admin import assert_refused, post, snapshot, structure


def operation(body: dict[str, Any], name: str) -> dict[str, Any]:
    return next(op for op in body["operations"] if op["name"] == name)


def exterior(client: TestClient, headers: dict[str, str], session: Session) -> dict[str, Any]:
    return structure(client, headers, product_id(session, "EXTERIOR_TABLE_3D"))


def parameter(client: TestClient, headers: dict[str, str], session: Session, name: str) -> dict[str, Any]:
    detail = client.get(
        f"{ADMIN}/products/{product_id(session, 'EXTERIOR_TABLE_3D')}", headers=headers
    ).json()
    return next(p for p in detail["parameters"] if p["name"] == name)


def test_the_seeded_formulas_read_options_and_the_structure_is_valid(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    body = exterior(client, admin_headers, session)
    umbrella = operation(body, "Fabricación de la sombrilla")
    assert umbrella["condition_expr"] == "not p.sombrilla_ninguna"
    formulas = {m["material_code"]: m["quantity_formula"] for m in umbrella["materials"]}
    assert formulas["CANOPY_FABRIC"] == "3 * p.capacidad_4 + 4 * p.capacidad_6 + 5 * p.capacidad_8"


def test_a_formula_may_read_an_option(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    assembly = operation(exterior(client, admin_headers, session), "Ensamble y anclaje")
    fasteners = next(m for m in assembly["materials"] if m["material_code"] == "FASTENERS")
    response = client.patch(
        f"{ADMIN}/operation-materials/{fasteners['id']}",
        json={"quantity_formula": "10 * p.capacidad_8 + 5 * p.forma_hexagonal + 20"},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    condition = client.patch(
        f"{ADMIN}/operations/{assembly['id']}",
        json={"condition_expr": "p.sombrilla_abierta or p.sombrilla_cerrada"},
        headers=admin_headers,
    )
    assert condition.status_code == 200, condition.text
    added = post(
        client,
        admin_headers,
        f"/operations/{assembly['id']}/materials",
        {
            "material_id": str(material_by_code(session, "WOOD_TABLE").id),
            "quantity_formula": "p.acabado_madera",
        },
    )
    assert added.status_code == 201, added.text


def test_an_option_that_does_not_exist_is_refused_with_its_name(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    assembly = operation(exterior(client, admin_headers, session), "Ensamble y anclaje")
    fasteners = next(m for m in assembly["materials"] if m["material_code"] == "FASTENERS")
    before = snapshot(session)
    for formula in ("p.capacidad_5", "p.sombrilla_nada * 2", "p.Capacidad_4", "p.forma_octagonal"):
        response = client.patch(
            f"{ADMIN}/operation-materials/{fasteners['id']}",
            json={"quantity_formula": formula},
            headers=admin_headers,
        )
        assert_refused(response, session, before, "BAD_FORMULA")
        issue = response.json()["error"]["details"][0]["issue"]
        assert "unknown parameter" in issue and formula.split()[0] in issue, issue
    # the same in a condition
    response = client.patch(
        f"{ADMIN}/operations/{assembly['id']}",
        json={"condition_expr": "p.sombrilla_nada"},
        headers=admin_headers,
    )
    assert_refused(response, session, before, "BAD_FORMULA")
    assert "p.sombrilla_nada" in response.json()["error"]["details"][0]["issue"]


def test_the_enum_parameter_itself_is_not_a_formula_value(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    assembly = operation(exterior(client, admin_headers, session), "Ensamble y anclaje")
    fasteners = next(m for m in assembly["materials"] if m["material_code"] == "FASTENERS")
    before = snapshot(session)
    response = client.patch(
        f"{ADMIN}/operation-materials/{fasteners['id']}",
        json={"quantity_formula": "p.capacidad * 2"},
        headers=admin_headers,
    )
    assert_refused(response, session, before, "BAD_FORMULA")
    assert "p.capacidad'" in response.json()["error"]["details"][0]["issue"]


def test_removing_an_option_that_a_formula_reads_is_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    forma = parameter(client, admin_headers, session, "forma")
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    before = snapshot(session)
    response = client.patch(
        f"{ADMIN}/products/{pid}/parameters/{forma['id']}",
        json={"options": [{"value": "rectangular", "label": "Rectangular"}]},
        headers=admin_headers,
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_PRODUCT_STRUCTURE"
    assert any("p.forma_hexagonal" in d["issue"] for d in response.json()["error"]["details"])
    assert snapshot(session) == before
    assert len(parameter(client, admin_headers, session, "forma")["options"]) == 2


def test_adding_an_option_is_accepted_and_can_be_used_at_once(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    acabado = parameter(client, admin_headers, session, "acabado")
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    options = [*acabado["options"], {"value": "aluminio-pulido", "label": "Aluminio pulido"}]
    response = client.patch(
        f"{ADMIN}/products/{pid}/parameters/{acabado['id']}", json={"options": options}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    pack = operation(exterior(client, admin_headers, session), "Empaque")
    added = post(
        client,
        admin_headers,
        f"/operations/{pack['id']}/materials",
        {
            "material_id": str(material_by_code(session, "FASTENERS").id),
            "quantity_formula": "2 * p.acabado_aluminio_pulido + 1",  # the hyphen became an underscore
        },
    )
    assert added.status_code == 201, added.text


def test_deleting_an_enum_parameter_is_blocked_while_a_formula_reads_one_of_its_options(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    capacidad = parameter(client, admin_headers, session, "capacidad")
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    before = snapshot(session)
    response = client.delete(f"{ADMIN}/products/{pid}/parameters/{capacidad['id']}", headers=admin_headers)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PARAMETER_IN_USE"
    assert any(
        "Ensamble" in d["issue"] or "sombrilla" in d["issue"] for d in response.json()["error"]["details"]
    )
    assert snapshot(session) == before


def new_parameter(name: str, *values: str) -> dict[str, Any]:
    return {
        "name": name,
        "display_name": name.title(),
        "data_type": "ENUM",
        "options": [{"value": v, "label": v} for v in values],
        "default_value": values[0],
    }


def test_options_of_one_parameter_that_give_the_same_name_are_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    before = snapshot(session)
    response = client.post(
        f"{ADMIN}/products/{pid}/parameters",
        json=new_parameter("barniz", "mate", "semi-brillo", "semi_brillo"),
        headers=admin_headers,
    )
    assert response.status_code == 422, response.text
    detail = response.json()["error"]["details"][0]
    assert detail["field"] == "body.options"
    assert "p.barniz_semi_brillo" in detail["issue"]
    assert snapshot(session) == before


def test_parameters_of_one_product_that_would_define_the_same_name_are_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    """``capacidad`` has the option "4" (p.capacidad_4): a boolean called ``capacidad_4`` would collide."""
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    before = snapshot(session)
    response = client.post(
        f"{ADMIN}/products/{pid}/parameters",
        json={"name": "capacidad_4", "display_name": "Cuatro", "data_type": "BOOLEAN", "is_required": False},
        headers=admin_headers,
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_PRODUCT_STRUCTURE"
    details = response.json()["error"]["details"]
    assert details[0]["field"] == "ENUM_FLAG_COLLISION"
    assert "p.capacidad_4" in details[0]["issue"]
    assert "option '4' of 'capacidad'" in details[0]["issue"]
    assert snapshot(session) == before


def test_options_of_two_enum_parameters_that_give_the_same_name_are_refused(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    """acabado + "madera_tratada" and acabado_madera + "tratada" are both p.acabado_madera_tratada."""
    acabado = parameter(client, admin_headers, session, "acabado")
    pid = product_id(session, "EXTERIOR_TABLE_3D")
    options = [*acabado["options"], {"value": "madera_tratada", "label": "Madera tratada"}]
    response = client.patch(
        f"{ADMIN}/products/{pid}/parameters/{acabado['id']}", json={"options": options}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    before = snapshot(session)
    clash = client.post(
        f"{ADMIN}/products/{pid}/parameters",
        json=new_parameter("acabado_madera", "tratada"),
        headers=admin_headers,
    )
    assert clash.status_code == 422, clash.text
    detail = clash.json()["error"]["details"][0]
    assert detail["field"] == "ENUM_FLAG_COLLISION"
    assert "p.acabado_madera_tratada" in detail["issue"]
    assert snapshot(session) == before
