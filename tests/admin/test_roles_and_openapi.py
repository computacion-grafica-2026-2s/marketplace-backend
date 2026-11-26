"""Role checks on EVERY admin route (from the route table), pagination bounds and the OpenAPI document.

The parametrized test is built from ``app.routes``: a new route under ``/api/v1/admin`` that does not use
``require_admin`` makes it fail (a customer would not get 403), so a route cannot be added without a role
check.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app

from .conftest import ADMIN

_ADMIN_PREFIX = "/api/v1/admin"
_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _admin_routes() -> list[tuple[str, str]]:
    app = create_app(
        Settings(
            _env_file=None,
            APP_ENV="test",
            APP_SECRET_KEY="test-secret-not-for-production-use-only",
            APP_BASE_URL="http://localhost:3000",
            CORS_ALLOWED_ORIGINS="http://localhost:3000",
            DATABASE_URL="postgresql+psycopg://user:pw@127.0.0.1:1/none",
            EMAIL_HOST="localhost",
            EMAIL_PORT=1025,
            EMAIL_FROM="quotations@example.invalid",
            CAD_WORKER_API_KEY="test-worker-key",
        )
    )
    # The route table of the generated OpenAPI document (FastAPI's own ``app.routes`` wraps included routers).
    pairs = {
        (method.upper(), path)
        for path, item in app.openapi()["paths"].items()
        if path.startswith(_ADMIN_PREFIX)
        for method in item
    }
    return sorted(pairs)


ROUTES = _admin_routes()


def _url(path: str) -> str:
    out = path
    while "{" in out:
        start = out.index("{")
        end = out.index("}")
        out = out[:start] + str(uuid.uuid4()) + out[end + 1 :]
    return out


def _call(client: TestClient, method: str, path: str, headers: dict[str, str] | None) -> Any:
    kwargs: dict[str, Any] = {"headers": headers or {}}
    if method in {"POST", "PUT", "PATCH"}:
        kwargs["json"] = {}
    return client.request(method, _url(path), **kwargs)


def test_route_table_is_complete() -> None:
    """The admin surface of the OpenAPI draft and the B9 scope exists."""
    paths = {path.removeprefix(_ADMIN_PREFIX) for _method, path in ROUTES}
    for expected in (
        "/products",
        "/products/{product_id}",
        "/products/{product_id}/parameters",
        "/products/{product_id}/production",
        "/materials",
        "/materials/{material_id}",
        "/materials/{material_id}/prices",
        "/prices",
        "/pricing-parameters",
        "/inventory/{material_id}",
        "/transport-rates",
        "/quotations",
        "/quotations/{quotation_id}",
        "/quotations/{quotation_id}/recalculate",
        "/orders",
        "/orders/{order_id}",
        "/orders/{order_id}/status",
        "/jobs",
        "/jobs/{job_id}/retry",
        "/reports/stock-reconciliation",
        "/audit-log",
    ):
        assert expected in paths, expected
    assert len(ROUTES) >= 41


@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p}" for m, p in ROUTES])
def test_role_check_on_every_admin_route(
    client: TestClient,
    admin_headers: dict[str, str],
    customer_headers: dict[str, str],
    method: str,
    path: str,
) -> None:
    anonymous = _call(client, method, path, None)
    assert anonymous.status_code == 401, anonymous.text
    assert anonymous.json()["error"]["code"] == "UNAUTHENTICATED"

    customer = _call(client, method, path, customer_headers)
    assert customer.status_code == 403, customer.text
    assert customer.json()["error"]["code"] == "FORBIDDEN"

    admin = _call(client, method, path, admin_headers)
    assert admin.status_code not in (401, 403), admin.text
    assert admin.status_code < 500, admin.text


@pytest.mark.parametrize(
    "path",
    [
        "/materials",
        "/quotations",
        "/orders",
        "/jobs",
        "/audit-log",
        "/products",
        f"/materials/{uuid.uuid4()}/prices",
    ],
)
def test_pagination_bounds(client: TestClient, admin_headers: dict[str, str], path: str) -> None:
    ok = client.get(f"{ADMIN}{path}", params={"page_size": 100}, headers=admin_headers)
    assert ok.status_code in (200, 404)
    for params in ({"page_size": 101}, {"page_size": 0}, {"page": 0}, {"page": -1}):
        response = client.get(f"{ADMIN}{path}", params=params, headers=admin_headers)
        assert response.status_code == 422, (path, params, response.text)
        assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_page_envelope(client: TestClient, admin_headers: dict[str, str]) -> None:
    body = client.get(f"{ADMIN}/materials", params={"page_size": 2}, headers=admin_headers).json()
    assert set(body) == {"items", "page", "page_size", "total"}
    assert body["page"] == 1
    assert body["page_size"] == 2
    assert len(body["items"]) == 2
    assert body["total"] >= 3


def test_openapi_has_admin_tags_paths_and_typed_models(client: TestClient) -> None:
    document = client.get("/openapi.json").json()
    admin_operations: list[tuple[str, str, dict[str, Any]]] = []
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if path.startswith(_ADMIN_PREFIX):
                admin_operations.append((method.upper(), path, operation))
    assert {(m, p) for m, p, _ in admin_operations} == set(ROUTES)
    for method, path, operation in admin_operations:
        assert "admin" in operation["tags"], (method, path)
        assert operation.get("summary"), (method, path)
        if method in {"GET"} or (method in _MUTATING and operation["responses"].get("204") is None):
            ok = [code for code in operation["responses"] if code.startswith("2")]
            assert ok, (method, path)
            content = operation["responses"][ok[0]].get("content", {})
            schema = content.get("application/json", {}).get("schema", {})
            assert schema, f"{method} {path} has no typed response model"
        if (
            method in {"POST", "PUT", "PATCH"}
            and "{" not in path.rsplit("/", 1)[-1]
            and "requestBody" in operation
        ):
            assert "$ref" in operation["requestBody"]["content"]["application/json"]["schema"]
    assert "admin" in {tag for _m, _p, op in admin_operations for tag in op["tags"]}


def test_response_models_have_no_secret_fields(client: TestClient) -> None:
    """No response schema of the admin API has a field that could carry a secret, hash, token or payload."""
    document = client.get("/openapi.json").json()
    forbidden = ("password", "secret", "token", "hash", "payload", "api_key", "credential")
    used: set[str] = set()

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                used.add(ref.rsplit("/", 1)[1])
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    for path, item in document["paths"].items():
        if not path.startswith(_ADMIN_PREFIX):
            continue
        for operation in item.values():
            for response in operation["responses"].values():
                collect(response)
    # Follow references between schemas.
    schemas = document["components"]["schemas"]
    queue = list(used)
    while queue:
        name = queue.pop()
        before = set(used)
        collect(schemas[name])
        queue.extend(used - before)
    assert used
    for name in sorted(used):
        for field in schemas[name].get("properties", {}):
            assert not any(word in field.lower() for word in forbidden), (name, field)
