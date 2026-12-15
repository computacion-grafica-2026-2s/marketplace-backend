"""The on-demand HTTP client adapter (``app.infrastructure.catalog.ondemand``). No DB, no live worker.

A mocked httpx transport stands in for the cad-worker on-demand service so the request shape, the bearer
credential and the error mapping are all checked here.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.infrastructure.catalog.ondemand import (
    ONDEMAND_PATH,
    FakeOnDemandClient,
    HttpOnDemandClient,
    OnDemandModel,
    OnDemandModelNotAvailableError,
    OnDemandPart,
    OnDemandUnavailableError,
)

BASE_URL = "https://cad-ondemand.invalid"
API_KEY = "shared-bearer-key"

OK_BODY = {
    "key": "con-roble-l175-a90",
    "group": "muebles_interior",
    "glb_path": "catalog/ondemand/muebles_interior/con-roble-l175-a90.glb",
    "cached": False,
    "parts": [
        {"name": "Tablero_Escritorio", "label": "Tablero del escritorio"},
        {"name": "Silla", "label": "Silla"},
    ],
}


def client_with(handler: httpx.MockTransport) -> HttpOnDemandClient:
    return HttpOnDemandClient(base_url=BASE_URL, api_key=API_KEY, timeout_seconds=5.0, transport=handler)


def test_it_posts_the_contract_request_with_the_bearer_credential() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=OK_BODY)

    model = client_with(httpx.MockTransport(handler)).build(
        "interior-study", {"largo": "175", "ancho": "90", "cajon": "con", "acabado": "roble"}
    )

    assert seen["url"] == BASE_URL + ONDEMAND_PATH
    assert seen["auth"] == f"Bearer {API_KEY}"
    assert seen["body"] == {
        "template_id": "interior-study",
        "parameters": {"largo": "175", "ancho": "90", "cajon": "con", "acabado": "roble"},
    }
    assert model == OnDemandModel(
        group="muebles_interior",
        key="con-roble-l175-a90",
        glb_path="catalog/ondemand/muebles_interior/con-roble-l175-a90.glb",
        cached=False,
        parts=(
            OnDemandPart(name="Tablero_Escritorio", label="Tablero del escritorio"),
            OnDemandPart(name="Silla", label="Silla"),
        ),
    )


@pytest.mark.parametrize("status", [400, 404])
def test_unknown_template_or_invalid_params_is_not_retryable(status: int) -> None:
    handler = httpx.MockTransport(lambda request: httpx.Response(status, json={"detail": "nope"}))
    with pytest.raises(OnDemandModelNotAvailableError):
        client_with(handler).build("interior-study", {"largo": "175"})


@pytest.mark.parametrize("status", [401, 500, 502, 503])
def test_credential_build_and_storage_errors_are_retryable(status: int) -> None:
    handler = httpx.MockTransport(lambda request: httpx.Response(status, json={"detail": "boom"}))
    with pytest.raises(OnDemandUnavailableError):
        client_with(handler).build("interior-study", {"largo": "175"})


def test_a_timeout_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("too slow", request=request)

    with pytest.raises(OnDemandUnavailableError):
        client_with(httpx.MockTransport(handler)).build("interior-study", {"largo": "175"})


def test_a_connection_error_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(OnDemandUnavailableError):
        client_with(httpx.MockTransport(handler)).build("interior-study", {"largo": "175"})


def test_a_malformed_answer_is_retryable() -> None:
    handler = httpx.MockTransport(lambda request: httpx.Response(200, content=b"not json"))
    with pytest.raises(OnDemandUnavailableError):
        client_with(handler).build("interior-study", {"largo": "175"})


def test_repr_never_carries_the_credential() -> None:
    text = repr(HttpOnDemandClient(base_url=BASE_URL, api_key=API_KEY))
    assert API_KEY not in text
    assert BASE_URL in text


def test_fake_client_seeding_default_and_errors() -> None:
    model = OnDemandModel(group="g", key="k", glb_path="catalog/ondemand/g/k.glb", cached=True, parts=())
    fake = FakeOnDemandClient(default=model)
    assert fake.build("exterior-study", {"largo": "200"}) is model
    assert fake.calls == [("exterior-study", {"largo": "200"})]

    fake.set("interior-study", {"largo": "80"}, OnDemandUnavailableError("down"))
    with pytest.raises(OnDemandUnavailableError):
        fake.build("interior-study", {"largo": "80"})

    empty = FakeOnDemandClient()
    with pytest.raises(OnDemandModelNotAvailableError):
        empty.build("interior-study", {"largo": "80"})
