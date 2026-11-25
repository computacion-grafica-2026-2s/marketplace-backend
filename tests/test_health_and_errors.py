"""/health, /health/ready, the error envelope, correlation ids and log hygiene."""

import json
import logging
import re
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.correlation import CORRELATION_ID_HEADER
from app.core.database import get_session
from app.core.exceptions import AppError, ErrorDetail, NotFoundError
from app.core.logging import JsonFormatter
from app.core.middleware import redact_path
from app.main import API_PREFIX, create_app


def build_client(settings: Settings, engine: Engine | None = None) -> TestClient:
    app = create_app(settings)
    if engine is not None:
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

        def override() -> Iterator[Session]:
            with factory() as session:
                yield session

        app.dependency_overrides[get_session] = override
    return TestClient(app, raise_server_exceptions=False)


def add_probe_routes(app: FastAPI) -> None:
    class Body(BaseModel):
        quantity: int

    @app.get("/probe/not-found")
    def not_found() -> None:
        raise NotFoundError("Probe not found.")

    @app.get("/probe/domain")
    def domain() -> None:
        raise AppError(
            "Nope.", code="INVALID_STATUS", status_code=409, details=[ErrorDetail("status", "bad")]
        )

    @app.get("/probe/boom")
    def boom() -> None:
        raise RuntimeError("secret internal detail SELECT * FROM users")

    @app.post("/probe/body")
    def body(payload: Body) -> Body:
        return payload

    @app.get("/probe/confirmations/{token}")
    def with_token(token: str) -> dict[str, str]:
        return {"ok": "yes"}


@pytest.fixture
def client(settings: Settings) -> TestClient:
    test_client = build_client(settings)
    add_probe_routes(test_client.app)  # type: ignore[arg-type]
    return test_client


def test_health_reports_process_up(client: TestClient) -> None:
    response = client.get(f"{API_PREFIX}/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_ready_when_database_reachable(settings: Settings, migrated_db_url: URL) -> None:
    engine = create_engine(migrated_db_url)
    try:
        response = build_client(settings, engine).get(f"{API_PREFIX}/health/ready")
    finally:
        engine.dispose()
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok"}


def test_health_ready_returns_503_when_database_unreachable(settings: Settings) -> None:
    engine = create_engine(
        "postgresql+psycopg://user:pw@127.0.0.1:1/none", connect_args={"connect_timeout": 2}
    )
    try:
        response = build_client(settings, engine).get(f"{API_PREFIX}/health/ready")
    finally:
        engine.dispose()
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unreachable"}
    assert "pw" not in response.text


def test_unknown_route_uses_error_envelope(client: TestClient) -> None:
    response = client.get("/api/v1/nope")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "NOT_FOUND"
    assert error["correlation_id"] == response.headers[CORRELATION_ID_HEADER]
    assert error["details"] == []


def test_domain_exception_maps_to_status_code_and_details(client: TestClient) -> None:
    response = client.get("/probe/domain")
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "INVALID_STATUS",
        "message": "Nope.",
        "correlation_id": response.headers[CORRELATION_ID_HEADER],
        "details": [{"field": "status", "issue": "bad"}],
    }


def test_not_found_domain_exception(client: TestClient) -> None:
    response = client.get("/probe/not-found")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_validation_error_does_not_echo_submitted_values(client: TestClient) -> None:
    response = client.post("/probe/body", json={"quantity": "super-secret-value"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_FAILED"
    assert error["details"][0]["field"] == "body.quantity"
    assert "super-secret-value" not in response.text


def test_unexpected_error_returns_generic_500_and_logs_server_side(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="app.errors"):
        response = client.get("/probe/boom")
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["correlation_id"] == response.headers[CORRELATION_ID_HEADER]
    assert "secret internal detail" not in response.text
    assert "Traceback" not in response.text
    assert any("secret internal detail" in (r.exc_text or str(r.exc_info)) for r in caplog.records)


def test_correlation_id_is_generated_and_echoed(client: TestClient) -> None:
    generated = client.get(f"{API_PREFIX}/health").headers[CORRELATION_ID_HEADER]
    assert re.fullmatch(r"[0-9a-f]{32}", generated)
    echoed = client.get(f"{API_PREFIX}/health", headers={CORRELATION_ID_HEADER: "req-123.abc"})
    assert echoed.headers[CORRELATION_ID_HEADER] == "req-123.abc"


def test_unsafe_correlation_id_is_replaced(client: TestClient) -> None:
    response = client.get(f"{API_PREFIX}/health", headers={CORRELATION_ID_HEADER: "bad id;\t<script>"})
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers[CORRELATION_ID_HEADER])


def test_access_log_is_json_and_never_contains_body_token_or_query(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    token = "tkn_" + "A1b2C3d4" * 6
    with caplog.at_level(logging.INFO):
        client.post("/probe/body", json={"quantity": 1, "password": "hunter2-password"})
        client.get(f"/probe/confirmations/{token}?secret=query-secret")
        client.get(f"/unknown/{token}")
    lines = [json.loads(JsonFormatter().format(r)) for r in caplog.records]
    access = [line for line in lines if line["logger"] == "app.access"]
    assert len(access) == 3
    # Nothing else logged during these requests (for example an HTTP client) may leak either.
    output = json.dumps(lines)
    assert "hunter2-password" not in output
    assert token not in output
    assert "query-secret" not in output
    paths = [line["path"] for line in access]
    assert "/probe/confirmations/{token}" in paths
    assert "/unknown/{redacted}" in paths
    for line in access:
        assert re.fullmatch(r"[0-9a-f]{32}", line["correlation_id"])
        assert {"method", "status", "duration_ms"} <= line.keys()


def test_redact_path_keeps_uuids_and_short_segments() -> None:
    assert redact_path("/api/v1/quotations/6f1c5f0e-8d8f-4c3e-9a55-0d8d6a2f7b11/status") == (
        "/api/v1/quotations/6f1c5f0e-8d8f-4c3e-9a55-0d8d6a2f7b11/status"
    )
    assert redact_path("/api/v1/confirmations/" + "x" * 43) == "/api/v1/confirmations/{redacted}"
