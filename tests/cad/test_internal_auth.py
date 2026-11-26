"""Who may call /internal/cad: only the worker credential, never a browser JWT, and only when enabled."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import Settings
from tests.cad.conftest import (
    INTERNAL,
    SessionFactory,
    build_client,
    claim,
    result_document,
    user_headers,
)
from tests.quotations.conftest import FakeClock, make_user

JOB = uuid.uuid4()
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("/jobs/claim", {"json": {"worker_id": "w", "supported_contract_versions": ["1.0"]}}),
    (f"/jobs/{JOB}/heartbeat", {"json": {"worker_id": "w"}}),
    (f"/jobs/{JOB}/result", {"files": {"result": (None, json.dumps(result_document(JOB)))}}),
]
IDS = ["claim", "heartbeat", "result"]


@pytest.mark.parametrize(("path", "kwargs"), CALLS, ids=IDS)
def test_missing_credential_gives_401(client: TestClient, path: str, kwargs: dict[str, Any]) -> None:
    response = client.post(f"{INTERNAL}{path}", **kwargs)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_WORKER_CREDENTIAL"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(("path", "kwargs"), CALLS, ids=IDS)
@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer wrong-key",
        "Bearer test-worker-ke",
        "Bearer test-worker-keyx",
        "Bearer ",
        "Basic dGVzdDp0ZXN0",
        "test-worker-key",
    ],
)
def test_wrong_credential_gives_401(
    client: TestClient, path: str, kwargs: dict[str, Any], authorization: str
) -> None:
    response = client.post(f"{INTERNAL}{path}", headers={"Authorization": authorization}, **kwargs)
    assert response.status_code == 401
    assert "test-worker-key" not in response.text


@pytest.mark.parametrize(("path", "kwargs"), CALLS, ids=IDS)
def test_a_valid_browser_jwt_gives_401(
    client: TestClient, session: Session, cad_settings: Settings, path: str, kwargs: dict[str, Any]
) -> None:
    user = make_user(session, "Alice")
    response = client.post(f"{INTERNAL}{path}", headers=user_headers(cad_settings, user), **kwargs)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_WORKER_CREDENTIAL"


def test_the_worker_credential_does_not_open_user_endpoints(
    client: TestClient, worker_headers: dict[str, str]
) -> None:
    assert client.get("/api/v1/quotations", headers=worker_headers).status_code == 401
    assert client.get("/api/v1/auth/me", headers=worker_headers).status_code == 401


def test_the_credential_is_checked_before_the_upload_is_read(
    client: TestClient, worker_headers: dict[str, str]
) -> None:
    """A bad credential with a malformed body is still 401 (not 422): nothing was parsed."""
    response = client.post(
        f"{INTERNAL}/jobs/{JOB}/result",
        content=b"not multipart",
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )
    assert response.status_code == 401
    response = client.post(f"{INTERNAL}/jobs/claim", json={"nonsense": 1})
    assert response.status_code == 401


def test_valid_credential_reaches_the_handler(client: TestClient, worker_headers: dict[str, str]) -> None:
    assert claim(client, worker_headers).status_code == 204


def test_credential_is_never_logged(
    client: TestClient, worker_headers: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("DEBUG"):
        claim(client, worker_headers)
        client.post(f"{INTERNAL}/jobs/claim", headers={"Authorization": "Bearer wrong-key-123"}, json={})
    assert "test-worker-key" not in caplog.text
    assert "wrong-key-123" not in caplog.text


def test_request_bodies_reject_unknown_fields_and_bad_versions(
    client: TestClient, worker_headers: dict[str, str]
) -> None:
    bad_bodies = [
        {"worker_id": "w", "supported_contract_versions": ["1.0"], "extra": 1},
        {"worker_id": "w", "supported_contract_versions": []},
        {"worker_id": "w", "supported_contract_versions": ["one"]},
        {"worker_id": "", "supported_contract_versions": ["1.0"]},
        {"worker_id": "a b", "supported_contract_versions": ["1.0"]},
    ]
    for body in bad_bodies:
        response = client.post(f"{INTERNAL}/jobs/claim", json=body, headers=worker_headers)
        assert response.status_code == 422, body
        assert response.json()["error"]["code"] == "VALIDATION_FAILED"


# ----------------------------------------------------------------------------------- switches


@pytest.mark.parametrize("flag", ["INTERNAL_API_ENABLED", "CAD_WORKER_ENABLED"])
@pytest.mark.parametrize(("path", "kwargs"), CALLS, ids=IDS)
def test_routes_are_absent_when_switched_off(
    cad_settings: Settings,
    factory: SessionFactory,
    clock: FakeClock,
    worker_headers: dict[str, str],
    flag: str,
    path: str,
    kwargs: dict[str, Any],
) -> None:
    off = cad_settings.model_copy(update={flag: False})
    for test_client in build_client(off, factory, clock):
        # With and without the credential: the route does not exist, so there is nothing to probe.
        for headers in (worker_headers, {}):
            response = test_client.post(f"{INTERNAL}{path}", headers=headers, **kwargs)
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "NOT_FOUND"
        assert not any("/internal/" in route for route in test_client.get("/openapi.json").json()["paths"])


def test_routes_are_present_by_default(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert f"{INTERNAL}/jobs/claim" in paths
    assert f"{INTERNAL}/jobs/{{job_id}}/result" in paths
    assert f"{INTERNAL}/jobs/{{job_id}}/heartbeat" in paths
