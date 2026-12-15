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

OK_PDF_PATH = "catalog/ondemand/muebles_interior/con-roble-l175-a90.pdf"
OK_PDF_SHA256 = "b" * 64

OK_BODY = {
    "key": "con-roble-l175-a90",
    "group": "muebles_interior",
    "glb_path": "catalog/ondemand/muebles_interior/con-roble-l175-a90.glb",
    "cached": False,
    "parts": [
        {"name": "Tablero_Escritorio", "label": "Tablero del escritorio"},
        {"name": "Silla", "label": "Silla"},
    ],
    "pdf_path": OK_PDF_PATH,
    "pdf_size_bytes": 24680,
    "pdf_sha256": OK_PDF_SHA256,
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
        pdf_path=OK_PDF_PATH,
        pdf_size_bytes=24680,
        pdf_sha256=OK_PDF_SHA256,
    )
    # The PDF reference the quotation flow consumes is parsed from the snake_case service fields.
    assert (model.pdf_path, model.pdf_size_bytes, model.pdf_sha256) == (OK_PDF_PATH, 24680, OK_PDF_SHA256)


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


def test_a_response_without_the_pdf_fields_is_retryable() -> None:
    # A service that still answers the Part-3 shape (no PDF) is a deployment mismatch: treat it as a
    # transient/operational failure (not a "model not available"), so the quotation is retried, not failed.
    body = {k: v for k, v in OK_BODY.items() if not k.startswith("pdf_")}
    handler = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    with pytest.raises(OnDemandUnavailableError):
        client_with(handler).build("interior-study", {"largo": "175"})


def test_fake_client_seeding_default_and_errors() -> None:
    model = OnDemandModel(
        group="g",
        key="k",
        glb_path="catalog/ondemand/g/k.glb",
        cached=True,
        parts=(),
        pdf_path="catalog/ondemand/g/k.pdf",
        pdf_size_bytes=1234,
        pdf_sha256="c" * 64,
    )
    fake = FakeOnDemandClient(default=model)
    assert fake.build("exterior-study", {"largo": "200"}) is model
    assert fake.calls == [("exterior-study", {"largo": "200"})]

    fake.set("interior-study", {"largo": "80"}, OnDemandUnavailableError("down"))
    with pytest.raises(OnDemandUnavailableError):
        fake.build("interior-study", {"largo": "80"})

    empty = FakeOnDemandClient()
    with pytest.raises(OnDemandModelNotAvailableError):
        empty.build("interior-study", {"largo": "80"})
