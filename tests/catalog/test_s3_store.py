"""``S3CatalogStore`` with botocore's Stubber: no network, no real bucket."""

from __future__ import annotations

import io
import logging
import socket
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.awsrequest import AWSResponse
from botocore.response import StreamingBody
from botocore.stub import Stubber
from urllib3.response import HTTPResponse

from app.infrastructure.catalog.errors import (
    CatalogAccessError,
    CatalogError,
    CatalogIntegrityError,
    CatalogManifestError,
    CatalogMisconfiguredError,
    CatalogObjectNotFoundError,
    CatalogUnavailableError,
)
from app.infrastructure.catalog.s3 import S3CatalogStore
from tests.catalog.support import pdf_bytes, sha256

BUCKET = "test-bucket"
ACCESS_KEY = "AKIATESTONLYNOTREAL"
SECRET_KEY = "secret-key-test-only-not-real"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a catalog test tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def store() -> S3CatalogStore:
    return S3CatalogStore(
        endpoint="https://storage.example.invalid",
        bucket=BUCKET,
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET_KEY,
        region="us-east-1",
    )


@pytest.fixture
def stub(store: S3CatalogStore) -> Iterator[Stubber]:
    stubber = Stubber(store._client)
    stubber.activate()
    yield stubber
    stubber.deactivate()


def body(data: bytes) -> dict[str, Any]:
    return {"Body": StreamingBody(io.BytesIO(data), len(data))}


def test_get_object_returns_verified_bytes(store: S3CatalogStore, stub: Stubber) -> None:
    data = pdf_bytes()
    stub.add_response("get_object", body(data), {"Bucket": BUCKET, "Key": "catalog/v/a.pdf"})
    assert store.get_object("catalog/v/a.pdf", expected_size=len(data), expected_sha256=sha256(data)) == data
    stub.assert_no_pending_responses()


def test_a_wrong_sha256_is_an_integrity_error(store: S3CatalogStore, stub: Stubber) -> None:
    data = pdf_bytes()
    stub.add_response("get_object", body(data), {"Bucket": BUCKET, "Key": "k"})
    with pytest.raises(CatalogIntegrityError):
        store.get_object("k", expected_size=len(data), expected_sha256=sha256(b"other"))


def test_a_larger_object_than_declared_is_cut_and_refused(store: S3CatalogStore, stub: Stubber) -> None:
    data = pdf_bytes()
    stub.add_response("get_object", body(data + b"x" * 1000), {"Bucket": BUCKET, "Key": "k"})
    with pytest.raises(CatalogIntegrityError):
        store.get_object("k", expected_size=len(data), expected_sha256=sha256(data))


@pytest.mark.parametrize(
    ("code", "status", "expected"),
    [
        ("NoSuchKey", 404, CatalogObjectNotFoundError),
        ("NoSuchBucket", 404, CatalogMisconfiguredError),
        ("404", 404, CatalogMisconfiguredError),
        ("NotFound", 404, CatalogMisconfiguredError),
        ("SomethingElse", 404, CatalogMisconfiguredError),
        ("SignatureDoesNotMatch", 403, CatalogAccessError),
        ("403", 403, CatalogAccessError),
        ("Unauthorized", 401, CatalogAccessError),
        ("AccessDenied", 403, CatalogAccessError),
        ("InvalidAccessKeyId", 403, CatalogAccessError),
        ("InternalError", 500, CatalogUnavailableError),
        ("SlowDown", 503, CatalogUnavailableError),
        ("RequestTimeout", 400, CatalogUnavailableError),
    ],
)
def test_provider_errors_are_classified_without_provider_text(
    store: S3CatalogStore,
    stub: Stubber,
    caplog: pytest.LogCaptureFixture,
    code: str,
    status: int,
    expected: type[CatalogError],
) -> None:
    provider_text = f"secret provider text {BUCKET} request-id-123"
    stub.add_client_error(
        "get_object", service_error_code=code, service_message=provider_text, http_status_code=status
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(expected) as raised:
        store.get_document("catalog/current.json")
    assert provider_text not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert provider_text not in caplog.text
    assert raised.value.retryable is (expected is CatalogUnavailableError)
    assert isinstance(raised.value, expected) and type(raised.value) is expected


def test_an_oversized_document_is_refused(
    store: S3CatalogStore, stub: Stubber, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.infrastructure.catalog.s3.MAX_DOCUMENT_BYTES", 10)
    stub.add_response("get_object", body(b"x" * 50), {"Bucket": BUCKET, "Key": "k"})
    with pytest.raises(CatalogManifestError):
        store.get_document("k")


def test_a_presigned_url_is_generated_offline_and_has_the_ttl(
    store: S3CatalogStore, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        url = store.presign_get("catalog/v/group/key.glb", 900)
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https" and "storage.example.invalid" in parsed.netloc
    assert parsed.path.endswith("/catalog/v/group/key.glb")
    assert query["X-Amz-Expires"] == ["900"]
    assert "X-Amz-Signature" in query
    assert SECRET_KEY not in url
    # Neither the credentials nor the URL reach the logs.
    assert SECRET_KEY not in caplog.text and "X-Amz-Signature" not in caplog.text


def test_an_unreachable_endpoint_is_a_retryable_store_error(
    store: S3CatalogStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from botocore.exceptions import EndpointConnectionError

    def refuse(**_kwargs: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://secret.invalid")

    monkeypatch.setattr(store._client, "get_object", refuse)
    with pytest.raises(CatalogUnavailableError) as raised:
        store.get_document("catalog/current.json")
    assert raised.value.retryable and "secret.invalid" not in str(raised.value)


@pytest.mark.parametrize("code", ["NoSuchBucket", "AccessDenied", "InvalidAccessKeyId", "404"])
def test_a_misconfigured_bucket_is_never_an_empty_catalog(
    store: S3CatalogStore, stub: Stubber, caplog: pytest.LogCaptureFixture, code: str
) -> None:
    from app.infrastructure.catalog.service import CatalogService

    stub.add_client_error(
        "get_object",
        service_error_code=code,
        service_message="provider text",
        http_status_code=403 if code in ("AccessDenied", "InvalidAccessKeyId") else 404,
    )
    with caplog.at_level(logging.WARNING), pytest.raises(CatalogError) as raised:
        CatalogService(store).manifest()  # no cached manifest: the error propagates, no empty manifest
    assert not isinstance(raised.value, CatalogObjectNotFoundError)
    assert "provider text" not in caplog.text
    assert any(r.levelno >= logging.ERROR and r.outcome == raised.value.code for r in caplog.records)  # type: ignore[attr-defined]


def test_only_no_such_key_on_current_json_is_an_unpublished_catalog(
    store: S3CatalogStore, stub: Stubber
) -> None:
    from app.infrastructure.catalog.service import CatalogService

    stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
    assert CatalogService(store).manifest().models == []


@pytest.mark.parametrize(
    ("style", "prefix"),
    [
        ("virtual", f"https://{BUCKET}.storage.example.invalid/catalog/v/a.glb?"),
        ("path", f"https://storage.example.invalid/{BUCKET}/catalog/v/a.glb?"),
        ("auto", f"https://storage.example.invalid/{BUCKET}/catalog/v/a.glb?"),
    ],
)
def test_presigned_urls_use_the_requested_addressing_style(style: str, prefix: str) -> None:
    styled = S3CatalogStore(
        endpoint="https://storage.example.invalid",
        bucket=BUCKET,
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET_KEY,
        region="us-east-1",
        addressing_style=style,
    )
    assert styled.presign_get("catalog/v/a.glb", 900).startswith(prefix)


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        ("virtual", f"https://{BUCKET}.storage.example.invalid/catalog/current.json"),
        ("path", f"https://storage.example.invalid/{BUCKET}/catalog/current.json"),
    ],
)
def test_reads_use_the_requested_addressing_style(style: str, expected: str) -> None:
    styled = S3CatalogStore(
        endpoint="https://storage.example.invalid",
        bucket=BUCKET,
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET_KEY,
        region="us-east-1",
        addressing_style=style,
    )
    sent: list[str] = []

    def answer(request: Any, **_kwargs: Any) -> AWSResponse:
        sent.append(request.url)  # the request is built and signed; no connection is opened
        raw = HTTPResponse(body=io.BytesIO(b"{}"), status=200, preload_content=False)
        return AWSResponse(request.url, 200, {}, raw)

    styled._client.meta.events.register("before-send.s3.GetObject", answer)
    assert styled.get_document("catalog/current.json") == b"{}"
    assert sent == [expected]
