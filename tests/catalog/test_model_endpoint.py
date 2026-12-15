"""POST /api/v1/products/{id}/model."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.catalog.errors import CatalogUnavailableError
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.ondemand import (
    FakeOnDemandClient,
    OnDemandModel,
    OnDemandPart,
    OnDemandUnavailableError,
)
from app.infrastructure.catalog.service import CatalogService
from app.modules.products.models import Product
from tests.cad.conftest import SessionFactory, build_client, user_headers
from tests.catalog.conftest import catalog_parameters_of, default_configuration
from tests.catalog.support import OTHER_VERSION, POINTER_PATH, VERSION, Model, publish
from tests.quotations.conftest import FakeClock, make_user, product_by_code

EXTERIOR = "EXTERIOR_TABLE_3D"
INTERIOR = "INTERIOR_DESK_3D"


def url(session: Session, code: str = EXTERIOR) -> str:
    return f"/api/v1/products/{product_by_code(session, code).id}/model"


@pytest.fixture
def headers(session: Session, cad_settings: Settings) -> dict[str, str]:
    return user_headers(cad_settings, make_user(session, "Viewer"))


@pytest.fixture
def published(session: Session, store: FakeCatalogStore) -> Model:
    model = Model(
        "exterior-study",
        catalog_parameters_of(session, EXTERIOR),
        parts=[
            {"name": "Base_Mesa", "label": "Base de la mesa"},
            {"name": "Sombrilla", "label": "Sombrilla"},
        ],
    )
    publish(store, [model])
    return model


def test_it_returns_presigned_links_expiry_and_parts(
    session: Session,
    catalog_client: TestClient,
    headers: dict[str, str],
    published: Model,
    clock: FakeClock,
) -> None:
    response = catalog_client.post(
        url(session), json={"configuration": default_configuration(session, EXTERIOR)}, headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"catalog_version", "glb_url", "poster_url", "expires_at", "parts"}
    assert body["catalog_version"] == VERSION
    assert "combo-a.glb" in body["glb_url"] and "combo-a.jpg" in body["poster_url"]
    assert datetime.fromisoformat(body["expires_at"]) == clock() + timedelta(seconds=900)
    assert body["parts"] == [
        {"name": "Base_Mesa", "label": "Base de la mesa"},
        {"name": "Sombrilla", "label": "Sombrilla"},
    ]
    assert "pdf" not in response.text  # the PDF is never exposed to the browser


def test_the_configuration_is_normalized_like_validate_configuration(
    session: Session, catalog_client: TestClient, headers: dict[str, str], published: Model
) -> None:
    configuration = default_configuration(session, EXTERIOR)
    messy = {
        name: (f"{value}.0" if isinstance(value, int) else value) for name, value in configuration.items()
    }  # "3000.0" is normalized to "3000"
    messy = dict(reversed(list(messy.items())))  # key order does not matter
    response = catalog_client.post(url(session), json={"configuration": messy}, headers=headers)
    assert response.status_code == 200, response.text


def test_a_combination_without_model_is_404_model_not_available(
    session: Session, catalog_client: TestClient, headers: dict[str, str], published: Model
) -> None:
    configuration = {**default_configuration(session, EXTERIOR), "acabado": "acero"}
    response = catalog_client.post(url(session), json={"configuration": configuration}, headers=headers)

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "MODEL_NOT_AVAILABLE"
    assert error["message"].startswith("No hay un modelo 3D")
    assert error["correlation_id"] and error["details"] == []


def test_a_product_without_models_in_the_manifest_is_404(
    session: Session, catalog_client: TestClient, headers: dict[str, str], published: Model
) -> None:
    response = catalog_client.post(
        url(session, "INTERIOR_STUDY"),
        json={"configuration": {"table_width": 1200, "wood_finish": "oak"}},
        headers=headers,
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MODEL_NOT_AVAILABLE"


def test_with_the_catalog_disabled_it_is_the_same_404(
    session: Session, disabled_client: TestClient, headers: dict[str, str]
) -> None:
    response = disabled_client.post(
        url(session), json={"configuration": default_configuration(session, EXTERIOR)}, headers=headers
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MODEL_NOT_AVAILABLE"


def test_it_is_public_and_returns_only_catalog_fields(
    session: Session, catalog_client: TestClient, published: Model
) -> None:
    response = catalog_client.post(
        url(session), json={"configuration": default_configuration(session, EXTERIOR)}
    )  # no Authorization header
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"catalog_version", "glb_url", "poster_url", "expires_at", "parts"}
    assert "pdf" not in response.text


def test_it_is_limited_per_client_ip(
    session: Session, catalog_client: TestClient, cad_settings: Settings, published: Model
) -> None:
    body = {"configuration": default_configuration(session, EXTERIOR)}
    for _ in range(cad_settings.MODEL_RATE_LIMIT_PER_MINUTE):
        assert catalog_client.post(url(session), json=body).status_code == 200
    blocked = catalog_client.post(url(session), json=body)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert int(blocked.headers["Retry-After"]) >= 1


@pytest.mark.parametrize(
    "body",
    [
        {"configuration": {"acabado": "bronce"}},  # not an option
        {"configuration": {"wall_length": "abc"}},  # not a number
        {"configuration": {"wall_length": 99999}},  # out of range
        {"configuration": {"nope": 1}},  # unknown parameter
    ],
)
def test_an_invalid_configuration_is_422_with_the_parameter_in_the_details(
    session: Session, catalog_client: TestClient, headers: dict[str, str], published: Model, body: Any
) -> None:
    response = catalog_client.post(url(session), json=body, headers=headers)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_FAILED"
    assert error["details"] and all(d["field"].startswith("body.configuration.") for d in error["details"])


@pytest.mark.parametrize("body", [{}, {"configuration": "x"}, {"configuration": {}, "extra": 1}])
def test_a_malformed_body_is_422(
    session: Session, catalog_client: TestClient, headers: dict[str, str], body: Any
) -> None:
    response = catalog_client.post(url(session), json=body, headers=headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_unknown_inactive_and_component_products_answer_like_the_other_endpoints(
    session: Session, catalog_client: TestClient, headers: dict[str, str], published: Model
) -> None:
    unknown = catalog_client.post(
        "/api/v1/products/00000000-0000-4000-8000-000000000000/model",
        json={"configuration": {}},
        headers=headers,
    )
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "NOT_FOUND"

    component_url = url(session, "CHAIR")
    reference = catalog_client.get(component_url.removesuffix("/model"), headers=headers)
    component = catalog_client.post(component_url, json={"configuration": {}}, headers=headers)
    assert component.status_code == reference.status_code == 404
    assert component.json()["error"]["code"] == reference.json()["error"]["code"]
    assert component.json()["error"]["message"] == reference.json()["error"]["message"]

    session.execute(update(Product).where(Product.code == EXTERIOR).values(is_active=False))
    session.commit()
    inactive_url = url(session)
    reference = catalog_client.get(inactive_url.removesuffix("/model"), headers=headers)
    inactive = catalog_client.post(inactive_url, json={"configuration": {}}, headers=headers)
    assert inactive.status_code == reference.status_code == 404
    assert inactive.json()["error"]["code"] == reference.json()["error"]["code"]


def test_a_bucket_outage_is_503_with_a_safe_message(
    session: Session,
    catalog_client: TestClient,
    headers: dict[str, str],
    store: FakeCatalogStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store.fail(POINTER_PATH, CatalogUnavailableError())
    with caplog.at_level(logging.DEBUG):
        response = catalog_client.post(
            url(session),
            json={"configuration": default_configuration(session, EXTERIOR)},
            headers=headers,
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MODEL_SERVICE_UNAVAILABLE"
    assert "CATALOG_UNAVAILABLE" not in response.text


def test_logs_hold_no_presigned_url_or_configuration(
    session: Session,
    catalog_client: TestClient,
    headers: dict[str, str],
    published: Model,
    caplog: pytest.LogCaptureFixture,
) -> None:
    configuration = default_configuration(session, EXTERIOR)
    with caplog.at_level(logging.DEBUG):
        ok = catalog_client.post(url(session), json={"configuration": configuration}, headers=headers)
        missing = catalog_client.post(
            url(session), json={"configuration": {**configuration, "acabado": "acero"}}, headers=headers
        )
    assert ok.status_code == 200 and missing.status_code == 404
    for forbidden in ("bucket.invalid", "signature", "acabado", "wall_length", ok.json()["glb_url"]):
        assert forbidden not in caplog.text


def test_the_response_reports_the_version_when_the_catalog_is_republished(
    session: Session,
    catalog_client: TestClient,
    headers: dict[str, str],
    published: Model,
    store: FakeCatalogStore,
    clock: FakeClock,
) -> None:
    body = {"configuration": default_configuration(session, EXTERIOR)}
    first = catalog_client.post(url(session), json=body, headers=headers).json()
    assert first["catalog_version"] == VERSION
    publish(store, [Model("exterior-study", published.parameters)], OTHER_VERSION)
    clock.advance(seconds=61)  # the manifest TTL expires
    second = catalog_client.post(url(session), json=body, headers=headers).json()
    assert second["catalog_version"] == OTHER_VERSION
    assert OTHER_VERSION in second["glb_url"] and VERSION not in second["glb_url"]  # links of ONE version


# ---------------------------------------------------------------- on-demand (free measurements)
#
# A configuration that is not a pre-generated combination triggers an on-demand build on the cad-worker:
# the GLB is cached in S3 under catalog/ondemand/<group>/<key>.glb and the backend presigns it. These tests
# wire a FakeOnDemandClient and a FakeCatalogStore, so no live worker or S3 is touched.

ONDEMAND_GLB = "catalog/ondemand/muebles_interior/sin-roble-l175-a90.glb"
ONDEMAND_PDF = "catalog/ondemand/muebles_interior/sin-roble-l175-a90.pdf"


def free_interior_configuration(session: Session) -> dict[str, object]:
    """A valid interior configuration with free measurements that is not a pre-generated combination."""
    return {**default_configuration(session, INTERIOR), "largo": "175", "ancho": "90"}


def interior_model() -> OnDemandModel:
    return OnDemandModel(
        group="muebles_interior",
        key="sin-roble-l175-a90",
        glb_path=ONDEMAND_GLB,
        cached=False,
        parts=(
            OnDemandPart(name="Tablero_Escritorio", label="Tablero del escritorio"),
            OnDemandPart(name="Silla", label="Silla"),
        ),
        pdf_path=ONDEMAND_PDF,
        pdf_size_bytes=2048,
        pdf_sha256="a" * 64,
    )


@pytest.fixture
def ondemand() -> FakeOnDemandClient:
    """A fake on-demand client that answers any interior free-measurement request with a cached GLB path."""
    return FakeOnDemandClient(default=interior_model())


@pytest.fixture
def ondemand_client(
    cad_settings: Settings,
    factory: SessionFactory,
    clock: FakeClock,
    catalog: CatalogService,
    ondemand: FakeOnDemandClient,
) -> Iterator[TestClient]:
    """A client with the catalog on AND an on-demand client wired (CAD_ONDEMAND_ENABLED equivalent)."""
    for client in build_client(cad_settings, factory, clock):
        client.app.state.catalog = catalog  # type: ignore[attr-defined]
        client.app.state.ondemand = ondemand  # type: ignore[attr-defined]
        yield client


def test_a_free_measurement_configuration_builds_on_demand_and_presigns_the_glb(
    session: Session,
    ondemand_client: TestClient,
    headers: dict[str, str],
    published: Model,
    ondemand: FakeOnDemandClient,
    clock: FakeClock,
) -> None:
    response = ondemand_client.post(
        url(session, INTERIOR), json={"configuration": free_interior_configuration(session)}, headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"catalog_version", "glb_url", "poster_url", "expires_at", "parts"}
    assert body["catalog_version"] == VERSION  # the version of the published catalog the links belong to
    assert ONDEMAND_GLB in body["glb_url"] and "signature=fake" in body["glb_url"]
    assert body["poster_url"] is None  # an on-demand model is a GLB only, no pre-rendered poster
    assert datetime.fromisoformat(body["expires_at"]) == clock() + timedelta(seconds=900)
    assert body["parts"] == [
        {"name": "Tablero_Escritorio", "label": "Tablero del escritorio"},
        {"name": "Silla", "label": "Silla"},
    ]
    # The worker was called once with the normalized string parameters (numbers as decimal strings).
    assert ondemand.calls == [
        ("interior-study", {"largo": "175", "ancho": "90", "cajon": "sin", "acabado": "roble"})
    ]


def test_with_on_demand_disabled_a_free_measurement_configuration_is_still_404(
    session: Session, catalog_client: TestClient, headers: dict[str, str], published: Model
) -> None:
    """``catalog_client`` has no on-demand client wired: the free size is a plain MODEL_NOT_AVAILABLE."""
    response = catalog_client.post(
        url(session, INTERIOR), json={"configuration": free_interior_configuration(session)}, headers=headers
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MODEL_NOT_AVAILABLE"


def test_a_transient_on_demand_failure_is_503_with_a_safe_message(
    session: Session,
    ondemand_client: TestClient,
    headers: dict[str, str],
    published: Model,
    ondemand: FakeOnDemandClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ondemand.default = OnDemandUnavailableError("the on-demand service failed")
    with caplog.at_level(logging.DEBUG):
        response = ondemand_client.post(
            url(session, INTERIOR),
            json={"configuration": free_interior_configuration(session)},
            headers=headers,
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MODEL_SERVICE_UNAVAILABLE"
    assert "the on-demand service failed" not in response.text  # the provider text never reaches the client


def test_a_non_parametric_template_is_never_built_on_demand(
    session: Session, ondemand_client: TestClient, headers: dict[str, str], published: Model
) -> None:
    """The music box stays a standard ENUM product: a missing combination is 404, not an on-demand build."""
    configuration = {**default_configuration(session, "MUSIC_BOX_3D"), "tamano": "grande"}
    response = ondemand_client.post(
        url(session, "MUSIC_BOX_3D"), json={"configuration": configuration}, headers=headers
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MODEL_NOT_AVAILABLE"
