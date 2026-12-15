"""Catalog and configuration endpoints against a seeded database."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import get_session
from app.main import API_PREFIX, create_app
from app.modules.authentication import tokens
from app.modules.configuration import domain, service
from app.modules.products.models import Product, ProductParameter
from app.modules.users.models import User
from scripts import seed
from tests import db_utils
from tests.test_configuration_domain import cad_job, schema_errors

SELLABLE = {
    "INTERIOR_DESK_3D",
    "EXTERIOR_TABLE_3D",
    "MUSIC_BOX_3D",
    "DRONE_CHASSIS",
    "DRONE_CHASSIS_LIGHT",
    "DRONE_CHASSIS_HEAVY",
}
PRODUCTS = f"{API_PREFIX}/products"


@pytest.fixture(scope="module")
def seeded_engine() -> Iterator[Engine]:
    with db_utils.temporary_database("mp_catalog") as url:
        db_utils.alembic_upgrade(url)
        engine = create_engine(url)
        with Session(engine) as session:
            seed.seed_reference_data(session)
            session.commit()
        yield engine
        engine.dispose()


@pytest.fixture
def client(settings: Settings, seeded_engine: Engine) -> Iterator[TestClient]:
    app = create_app(settings)
    factory = sessionmaker(bind=seeded_engine, autoflush=False, expire_on_commit=False)

    def override() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def db(seeded_engine: Engine) -> Iterator[Session]:
    with Session(seeded_engine) as session:
        yield session


@pytest.fixture
def auth(client: TestClient, db: Session, settings: Settings) -> dict[str, str]:
    user = User(name="Cat Customer", email=f"cat-{uuid.uuid4().hex[:8]}@example.com", password_hash="x")
    db.add(user)
    db.commit()
    token, _ = tokens.create_access_token(
        settings.APP_SECRET_KEY.get_secret_value(), user_id=user.id, role=user.role
    )
    return {"Authorization": f"Bearer {token}"}


def product_id(db: Session, code: str) -> str:
    return str(db.scalars(select(Product.id).where(Product.code == code)).one())


def error_code(response: Any) -> str:
    code: str = response.json()["error"]["code"]
    return code


# ---------------------------------------------------------------- GET /products


def test_list_returns_exactly_the_sellable_products(client: TestClient, auth: dict[str, str]) -> None:
    response = client.get(PRODUCTS, headers=auth)
    assert response.status_code == 200
    body = response.json()
    assert {p["code"] for p in body} == SELLABLE
    assert len(body) == len(SELLABLE)
    assert set(seed.RETIRED_PRODUCT_CODES).isdisjoint(p["code"] for p in body)
    assert set(body[0]) == {"id", "code", "name", "description", "category", "image_reference"}
    assert all(p["description"] and "PLACEHOLDER" not in p["description"] for p in body)


def test_inactive_products_are_hidden_and_restored(
    client: TestClient, auth: dict[str, str], db: Session
) -> None:
    product = db.scalars(select(Product).where(Product.code == "MUSIC_BOX_3D")).one()
    product.is_active = False
    db.commit()
    try:
        codes = {p["code"] for p in client.get(PRODUCTS, headers=auth).json()}
        assert codes == SELLABLE - {"MUSIC_BOX_3D"}
        assert client.get(f"{PRODUCTS}/{product.id}", headers=auth).status_code == 404
    finally:
        product.is_active = True
        db.commit()
    assert len(client.get(PRODUCTS, headers=auth).json()) == len(SELLABLE)


def test_retired_products_are_hidden_from_the_public_endpoints(
    client: TestClient, auth: dict[str, str], db: Session
) -> None:
    """A database seeded before the 3D catalog still has the old products: the seed hides them, twice."""
    legacy = [
        Product(
            code=code,
            name=f"Legacy {code}",
            category="CAJA_MUSICAL" if "MUSIC" in code else "MUEBLE_EXTERIOR",
            product_type="SELLABLE",
            inventor_template_id="music-box",
            is_active=True,
        )
        for code in seed.RETIRED_PRODUCT_CODES
    ]
    db.add_all(legacy)
    db.commit()
    try:
        before = {p["code"] for p in client.get(PRODUCTS, headers=auth).json()}
        assert set(seed.RETIRED_PRODUCT_CODES) <= before  # the old products are listed until the seed runs
        for _ in range(2):
            seed.seed_reference_data(db)
            db.commit()
            body = client.get(PRODUCTS, headers=auth).json()
            assert {p["code"] for p in body} == SELLABLE
        for product in legacy:
            db.refresh(product)
            assert product.is_active is False
            assert client.get(f"{PRODUCTS}/{product.id}", headers=auth).status_code == 404
    finally:
        for product in legacy:
            db.delete(product)
        db.commit()


def test_get_product(client: TestClient, auth: dict[str, str], db: Session) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    response = client.get(f"{PRODUCTS}/{pid}", headers=auth)
    assert response.status_code == 200
    assert response.json()["id"] == pid
    assert response.json()["code"] == "INTERIOR_DESK_3D"
    assert response.json()["name"] == "Escritorio de estudio con silla"
    assert "inventor_template_id" not in response.json()  # internal data stays internal


def test_component_products_are_not_visible(client: TestClient, auth: dict[str, str], db: Session) -> None:
    """The seed has no component products any more: one is created here, active, and still hidden."""
    component = Product(
        code="PART_X", name="Part", category="PLACEHOLDER", product_type="COMPONENT", is_active=True
    )
    db.add(component)
    db.commit()
    try:
        pid = str(component.id)
        for path in ("", "/parameters"):
            response = client.get(f"{PRODUCTS}/{pid}{path}", headers=auth)
            assert response.status_code == 404
            assert error_code(response) == "NOT_FOUND"
        posted = client.post(
            f"{PRODUCTS}/{pid}/validate-configuration", json={"configuration": {}}, headers=auth
        )
        assert posted.status_code == 404
    finally:
        db.delete(component)
        db.commit()


def test_unknown_product_and_malformed_id(client: TestClient, auth: dict[str, str]) -> None:
    assert client.get(f"{PRODUCTS}/{uuid.uuid4()}", headers=auth).status_code == 404
    assert client.get(f"{PRODUCTS}/not-a-uuid", headers=auth).status_code == 422


def test_catalog_endpoints_are_public(client: TestClient, db: Session) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    calls = [
        client.get(PRODUCTS),
        client.get(f"{PRODUCTS}/{pid}"),
        client.get(f"{PRODUCTS}/{pid}/parameters"),
        client.post(f"{PRODUCTS}/{pid}/validate-configuration", json={"configuration": {}}),
        client.get(PRODUCTS, headers={"Authorization": "Bearer garbage"}),  # an invalid token is ignored
    ]
    for response in calls:
        assert response.status_code == 200, response.text


def test_public_catalog_lists_only_active_sellable_products(client: TestClient, db: Session) -> None:
    db.execute(update(Product).where(Product.code == "MUSIC_BOX_3D").values(is_active=False))
    db.commit()
    try:
        codes = {p["code"] for p in client.get(PRODUCTS).json()}
        assert codes == SELLABLE - {"MUSIC_BOX_3D"}
        hidden = product_id(db, "MUSIC_BOX_3D")
        assert client.get(f"{PRODUCTS}/{hidden}").status_code == 404
        assert client.get(f"{PRODUCTS}/{hidden}/parameters").status_code == 404
    finally:
        db.execute(update(Product).where(Product.code == "MUSIC_BOX_3D").values(is_active=True))
        db.commit()


PRIVATE_WORDS = ("cost", "price", "stock", "inventory", "formula", "margin", "supplier", "material")


def test_public_catalog_does_not_leak_private_fields(client: TestClient, db: Session) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    listing = client.get(PRODUCTS).json()
    assert listing and all(
        set(p) == {"id", "code", "name", "description", "category", "image_reference"} for p in listing
    )
    assert set(client.get(f"{PRODUCTS}/{pid}").json()) == {
        "id",
        "code",
        "name",
        "description",
        "category",
        "image_reference",
    }
    parameters = client.get(f"{PRODUCTS}/{pid}/parameters").json()
    assert parameters
    for row in parameters:
        assert set(row) == {
            "name",
            "display_name",
            "data_type",
            "default_value",
            "min_value",
            "max_value",
            "step_value",
            "unit",
            "options",
            "is_required",
            "display_order",
        }
    keys = {key for p in listing for key in p} | {key for row in parameters for key in row}
    assert not [k for k in keys if any(word in k for word in PRIVATE_WORDS)]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", f"{API_PREFIX}/quotations"),
        ("post", f"{API_PREFIX}/quotations"),
        ("get", f"{API_PREFIX}/orders"),
        ("get", f"{API_PREFIX}/auth/me"),
        ("get", f"{API_PREFIX}/admin/products"),
        ("get", f"{API_PREFIX}/admin/orders"),
    ],
)
def test_private_routes_still_require_authentication(client: TestClient, method: str, path: str) -> None:
    response = client.request(method, path)
    assert response.status_code == 401, (path, response.text)
    assert error_code(response) == "UNAUTHENTICATED"


# ---------------------------------------------------------------- parameters


def test_parameters_for_the_interior_desk(client: TestClient, auth: dict[str, str], db: Session) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    response = client.get(f"{PRODUCTS}/{pid}/parameters", headers=auth)
    assert response.status_code == 200
    params = response.json()
    # largo/ancho are now free measurements (NUMBER, cm) for the on-demand build; cajon/acabado stay ENUM.
    assert [p["name"] for p in params] == ["largo", "ancho", "cajon", "acabado"]
    assert [p["display_order"] for p in params] == sorted(p["display_order"] for p in params)
    assert params[0] == {
        "name": "largo",
        "display_name": "Ancho del escritorio",
        "data_type": "NUMBER",
        "default_value": "160",
        "min_value": "80",
        "max_value": "200",
        "step_value": "1",
        "unit": "cm",
        "options": None,
        "is_required": True,
        "display_order": 10,
    }
    assert params[1] == {
        "name": "ancho",
        "display_name": "Fondo del escritorio",
        "data_type": "NUMBER",
        "default_value": "60",
        "min_value": "40",
        "max_value": "100",
        "step_value": "1",
        "unit": "cm",
        "options": None,
        "is_required": True,
        "display_order": 20,
    }
    assert params[2]["options"] == [
        {"value": "sin", "label": "Sin cajón"},
        {"value": "con", "label": "Con cajón"},
    ]
    assert [o["label"] for o in params[3]["options"]] == ["Roble", "Nogal", "Blanco"]
    assert "inventor_parameter_name" not in params[0]


def test_parameters_of_a_numeric_product(client: TestClient, auth: dict[str, str], db: Session) -> None:
    pid = product_id(db, "DRONE_CHASSIS")
    params = client.get(f"{PRODUCTS}/{pid}/parameters", headers=auth).json()
    assert params[0] == {
        "name": "arm_length",
        "display_name": "Largo del brazo",
        "data_type": "NUMBER",
        "default_value": "250",
        "min_value": "100",
        "max_value": "400",
        "step_value": "10",
        "unit": "mm",
        "options": None,
        "is_required": True,
        "display_order": 10,
    }


# ---------------------------------------------------------------- validate-configuration


def validate(client: TestClient, auth: dict[str, str], pid: str, configuration: dict[str, Any]) -> Any:
    return client.post(
        f"{PRODUCTS}/{pid}/validate-configuration", json={"configuration": configuration}, headers=auth
    )


def test_validate_valid_configuration_and_defaults(
    client: TestClient, auth: dict[str, str], db: Session
) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    response = validate(
        client, auth, pid, {"largo": "175", "ancho": "90", "cajon": "con", "acabado": "nogal"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "valid": True,
        "normalized_configuration": {"acabado": "nogal", "ancho": "90", "cajon": "con", "largo": "175"},
        "errors": [],
    }


@pytest.mark.parametrize("length", ["250", 250, 250.0])
def test_validate_normalizes_equivalent_numbers_identically(
    client: TestClient, auth: dict[str, str], db: Session, length: Any
) -> None:
    pid = product_id(db, "DRONE_CHASSIS")
    response = validate(client, auth, pid, {"arm_length": length, "frame_material": "aluminium"})
    assert response.json()["normalized_configuration"]["arm_length"] == "250"


def test_validate_reports_errors_per_parameter_with_http_200(
    client: TestClient, auth: dict[str, str], db: Session
) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    response = validate(
        client, auth, pid, {"largo": 55, "ancho": 90, "cajon": "si", "acabado": "pino", "nope": 1}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["normalized_configuration"] is None
    assert {(e["parameter"], e["code"]) for e in body["errors"]} == {
        ("largo", "OUT_OF_RANGE"),  # 55 cm is below the 80 cm minimum
        ("cajon", "INVALID_OPTION"),
        ("acabado", "INVALID_OPTION"),
        ("nope", "UNKNOWN_PARAMETER"),
    }
    assert all(e["message"] for e in body["errors"])
    missing = validate(client, auth, pid, {}).json()
    assert {(e["parameter"], e["code"]) for e in missing["errors"]} == {
        ("largo", "REQUIRED"),
        ("ancho", "REQUIRED"),
        ("cajon", "REQUIRED"),
        ("acabado", "REQUIRED"),
    }


def test_validate_request_body_shape(client: TestClient, auth: dict[str, str], db: Session) -> None:
    pid = product_id(db, "INTERIOR_DESK_3D")
    url = f"{PRODUCTS}/{pid}/validate-configuration"
    assert client.post(url, json={}, headers=auth).status_code == 422
    assert client.post(url, json={"configuration": [1]}, headers=auth).status_code == 422
    extra = client.post(url, json={"configuration": {}, "price": 1}, headers=auth)
    assert extra.status_code == 422
    assert error_code(extra) == "VALIDATION_FAILED"


def test_validate_persists_nothing(client: TestClient, auth: dict[str, str], db: Session) -> None:
    before = db.scalars(select(ProductParameter.id)).all()
    pid = product_id(db, "INTERIOR_DESK_3D")
    validate(client, auth, pid, {"largo": "120", "ancho": "60", "cajon": "sin", "acabado": "roble"})
    assert db.scalars(select(ProductParameter.id)).all() == before


def test_every_error_code_is_reachable_through_the_api_and_seeded_rules(
    client: TestClient, auth: dict[str, str], db: Session
) -> None:
    """One request per code, using seeded parameters (rules come from the rows)."""
    drone = product_id(db, "DRONE_CHASSIS")
    cases: dict[str, tuple[dict[str, Any], str]] = {
        "REQUIRED": ({}, "frame_material"),
        "OUT_OF_RANGE": ({"arm_length": 50, "frame_material": "aluminium"}, "arm_length"),
        "NOT_IN_STEP": ({"arm_length": 255, "frame_material": "aluminium"}, "arm_length"),
        "NOT_INTEGER": ({"arm_length": 250, "arm_count": 4.5, "frame_material": "aluminium"}, "arm_count"),
        "INVALID_OPTION": ({"arm_length": 250, "frame_material": "wood"}, "frame_material"),
        "WRONG_TYPE": ({"arm_length": "wide", "frame_material": "aluminium"}, "arm_length"),
        "UNKNOWN_PARAMETER": ({"arm_length": 250, "frame_material": "aluminium", "x": 1}, "x"),
    }
    for code, (configuration, parameter) in cases.items():
        errors = validate(client, auth, drone, configuration).json()["errors"]
        assert {"parameter": parameter, "code": code} in [
            {"parameter": e["parameter"], "code": e["code"]} for e in errors
        ], code


# ---------------------------------------------------------------- CAD mapping on seeded data


@pytest.mark.parametrize("code", sorted(SELLABLE))
def test_seeded_products_map_to_a_valid_cad_job(db: Session, code: str) -> None:
    """Defaults plus required values for every product, mapped from database rows."""
    product = db.scalars(select(Product).where(Product.code == code)).one()
    _, definitions = service.definitions_for(db, product.id)
    required: dict[str, Any] = {}
    for definition in definitions:
        if definition.is_required:
            required[definition.name] = (
                definition.options[0] if definition.options else definition.default_value
            )
    result = domain.validate_configuration(definitions, required)
    assert result.valid, result.errors
    parts = domain.map_to_cad_parts(service.template_info(product), definitions, result.normalized)
    assert schema_errors(cad_job(parts)) == []
    assert 2 <= len(parts["parameters"]) <= 6
    # Variants share one of the four Inventor templates (the CAD worker allowlist).
    assert parts["product"]["template_id"] in {
        "interior-study",
        "exterior-study",
        "music-box",
        "drone-chassis",
    }


def test_numeric_cad_parameter_carries_its_unit_and_inventor_name(db: Session) -> None:
    product = db.scalars(select(Product).where(Product.code == "DRONE_CHASSIS")).one()
    _, definitions = service.definitions_for(db, product.id)
    result = domain.validate_configuration(
        definitions, {"arm_length": "250.0", "frame_material": "aluminium"}
    )
    parts = domain.map_to_cad_parts(service.template_info(product), definitions, result.normalized)
    assert parts["parameters"][0] == {
        "name": "arm_length",
        "inventor_parameter_name": "Arm_Length",
        "value": 250,
        "unit": "mm",
    }
