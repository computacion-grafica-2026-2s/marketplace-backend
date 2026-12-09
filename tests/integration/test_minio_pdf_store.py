"""``S3PdfStore`` against a real MinIO. Marked ``integration``: excluded from the default run and from CI.

Run it with a disposable server (credentials are throwaway test values, nothing here is a real secret):

    docker run -d --name minio_t10 -p 127.0.0.1:59010:9000 -p 127.0.0.1:59011:9001 \\
      -e MINIO_ROOT_USER=testadmin -e MINIO_ROOT_PASSWORD=testadmin-secret \\
      bitnamilegacy/minio:2025.7.23-debian-12-r5
    uv run pytest -m integration tests/integration

``MINIO_TEST_ENDPOINT``, ``MINIO_TEST_ACCESS_KEY`` and ``MINIO_TEST_SECRET_KEY`` override the defaults. When
the server is not reachable the tests are skipped, not failed.
"""

from __future__ import annotations

import hashlib
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.infrastructure.catalog.errors import CatalogIntegrityError, CatalogObjectNotFoundError
from app.infrastructure.catalog.s3 import build_s3_client
from app.infrastructure.pdf_store.base import PDF_REF_PATTERN
from app.infrastructure.pdf_store.errors import (
    PdfStoreAccessError,
    PdfStoreMisconfiguredError,
    PdfStoreUnavailableError,
)
from app.infrastructure.pdf_store.s3 import S3PdfStore

pytestmark = pytest.mark.integration

ENDPOINT = os.environ.get("MINIO_TEST_ENDPOINT", "http://127.0.0.1:59010")
ACCESS_KEY = os.environ.get("MINIO_TEST_ACCESS_KEY", "testadmin")
SECRET_KEY = os.environ.get("MINIO_TEST_SECRET_KEY", "testadmin-secret")
PDF = b"%PDF-1.7\n% minio integration document\n%%EOF\n"
CATALOG_PDF = "catalog/20261208T153000Z-ab12cd3/muebles_exterior/combo-a.pdf"


@pytest.fixture(scope="module")
def raw() -> Any:
    client = build_s3_client(
        endpoint=ENDPOINT, region="us-east-1", access_key_id=ACCESS_KEY, secret_access_key=SECRET_KEY
    )
    try:
        client.list_buckets()
    except Exception as exc:  # no server: skip, do not fail
        pytest.skip(f"MinIO is not reachable at {ENDPOINT}: {type(exc).__name__}")
    return client


@pytest.fixture
def bucket(raw: Any) -> Iterator[str]:
    name = f"t10-{uuid.uuid4().hex[:12]}"
    raw.create_bucket(Bucket=name)
    yield name
    token = None
    while True:  # empty the bucket (it may hold more than 1000 objects), then remove it
        page = raw.list_objects_v2(Bucket=name, **({"ContinuationToken": token} if token else {}))
        keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if keys:
            raw.delete_objects(Bucket=name, Delete={"Objects": keys})
        token = page.get("NextContinuationToken")
        if not page.get("IsTruncated"):
            break
    raw.delete_bucket(Bucket=name)


def make_store(bucket: str, **overrides: Any) -> S3PdfStore:
    arguments: dict[str, Any] = {
        "endpoint": ENDPOINT,
        "bucket": bucket,
        "access_key_id": ACCESS_KEY,
        "secret_access_key": SECRET_KEY,
        "region": "us-east-1",
    }
    arguments.update(overrides)
    return S3PdfStore(**arguments)


def keys_of(raw: Any, bucket: str, prefix: str = "") -> list[str]:
    found: list[str] = []
    token = None
    while True:
        page = raw.list_objects_v2(
            Bucket=bucket, Prefix=prefix, **({"ContinuationToken": token} if token else {})
        )
        found += [item["Key"] for item in page.get("Contents", [])]
        token = page.get("NextContinuationToken")
        if not page.get("IsTruncated"):
            return sorted(found)


def test_write_and_read_back_including_a_large_pdf(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    ref = store.put(PDF)
    assert PDF_REF_PATTERN.fullmatch(ref)
    assert store.read(ref) == PDF
    head = raw.head_object(Bucket=bucket, Key=f"tmp/{ref}")
    assert head["ContentType"] == "application/pdf"
    assert head["Metadata"]["sha256"] == hashlib.sha256(PDF).hexdigest()
    big = b"%PDF-1.4\n" + os.urandom(4_000_000) + b"\n%%EOF\n"
    big_ref = store.put(big)
    assert store.read(big_ref) == big
    assert keys_of(raw, bucket) == sorted([f"tmp/{ref}", f"tmp/{big_ref}"])


def test_a_missing_key_is_nosuchkey_on_the_wire_and_none_in_the_store(raw: Any, bucket: str) -> None:
    with pytest.raises(ClientError) as raised:
        raw.get_object(Bucket=bucket, Key="tmp/" + "e" * 32 + ".pdf")
    assert raised.value.response["Error"]["Code"] == "NoSuchKey"
    assert raised.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
    store = make_store(bucket)
    assert store.read("e" * 32 + ".pdf") is None
    # DeleteObject of a missing key succeeds (that is why the store checks existence for its result).
    raw.delete_object(Bucket=bucket, Key="tmp/" + "e" * 32 + ".pdf")


def test_delete_is_idempotent_and_leaves_other_objects(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    raw.put_object(Bucket=bucket, Key=CATALOG_PDF, Body=PDF)
    ref = store.put(PDF)
    assert store.delete(ref) is True
    assert store.delete(ref) is False
    assert store.read(ref) is None
    assert keys_of(raw, bucket) == [CATALOG_PDF]


def test_server_side_copy_keeps_the_original_and_verifies_the_copy(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    raw.put_object(Bucket=bucket, Key=CATALOG_PDF, Body=PDF, ContentType="application/pdf")
    digest = hashlib.sha256(PDF).hexdigest()
    ref = store.copy_catalog_object(CATALOG_PDF, expected_size=len(PDF), expected_sha256=digest)
    assert store.read(ref) == PDF
    assert raw.get_object(Bucket=bucket, Key=CATALOG_PDF)["Body"].read() == PDF
    head = raw.head_object(Bucket=bucket, Key=f"tmp/{ref}")
    assert head["Metadata"]["sha256"] == digest and head["ContentType"] == "application/pdf"
    # The cleanup of the copy never touches the original.
    assert store.delete(ref) is True
    assert keys_of(raw, bucket) == [CATALOG_PDF]


def test_a_copy_with_the_wrong_hash_or_size_is_refused_and_removed(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    raw.put_object(Bucket=bucket, Key=CATALOG_PDF, Body=PDF)
    with pytest.raises(CatalogIntegrityError):
        store.copy_catalog_object(CATALOG_PDF, expected_size=len(PDF), expected_sha256="0" * 64)
    with pytest.raises(CatalogIntegrityError):
        store.copy_catalog_object(
            CATALOG_PDF, expected_size=len(PDF) + 1, expected_sha256=hashlib.sha256(PDF).hexdigest()
        )
    assert keys_of(raw, bucket, "tmp/") == []


def test_a_copy_of_a_missing_catalog_object_is_not_found(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    with pytest.raises(CatalogObjectNotFoundError):
        store.copy_catalog_object("catalog/v/g/nothing.pdf", expected_size=1, expected_sha256="0" * 64)
    assert keys_of(raw, bucket) == []


def test_the_sweep_pages_through_more_than_one_thousand_objects(raw: Any, bucket: str) -> None:
    refs = [f"{number:032x}.pdf" for number in range(1250)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda ref: raw.put_object(Bucket=bucket, Key=f"tmp/{ref}", Body=PDF), refs))
    raw.put_object(Bucket=bucket, Key=CATALOG_PDF, Body=PDF)
    raw.put_object(Bucket=bucket, Key="tmp/notes.txt", Body=b"x")
    raw.put_object(Bucket=bucket, Key=f"tmp/nested/{refs[0]}", Body=PDF)
    assert len(keys_of(raw, bucket, "tmp/")) == 1252  # the listing itself needs a second page
    store = make_store(bucket)
    # Everything is brand new: a cutoff in the past removes nothing (LastModified is the age).
    assert store.sweep(datetime.now(UTC) - timedelta(hours=1)) == []
    removed = store.sweep(datetime.now(UTC) + timedelta(hours=1))
    assert sorted(removed) == refs
    assert keys_of(raw, bucket) == sorted([CATALOG_PDF, "tmp/notes.txt", f"tmp/nested/{refs[0]}"])


def test_the_sweep_with_a_small_page_size(raw: Any, bucket: str) -> None:
    refs = [f"{number:032x}.pdf" for number in range(25)]
    for ref in refs:
        raw.put_object(Bucket=bucket, Key=f"tmp/{ref}", Body=PDF)
    store = make_store(bucket, list_page_size=4)
    assert sorted(store.sweep(datetime.now(UTC) + timedelta(hours=1))) == refs
    assert keys_of(raw, bucket) == []


def test_last_modified_is_what_the_sweep_compares(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    ref = store.put(PDF)
    modified = raw.head_object(Bucket=bucket, Key=f"tmp/{ref}")["LastModified"]
    assert store.sweep(modified - timedelta(seconds=1)) == []
    assert store.sweep(modified + timedelta(seconds=1)) == [ref]


def test_the_objects_are_private(raw: Any, bucket: str) -> None:
    store = make_store(bucket)
    ref = store.put(PDF)
    for url in (f"{ENDPOINT}/{bucket}/tmp/{ref}", f"{ENDPOINT}/{bucket}?list-type=2"):
        with pytest.raises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(url, timeout=5)  # noqa: S310 (a local test server)
        assert raised.value.code == 403
    acl = raw.get_object_acl(Bucket=bucket, Key=f"tmp/{ref}")
    assert not [grant for grant in acl["Grants"] if "URI" in grant["Grantee"]]  # no AllUsers grant


def test_wrong_bucket_wrong_key_and_no_server_are_classified(raw: Any, bucket: str) -> None:
    ref = "f" * 32 + ".pdf"
    with pytest.raises(PdfStoreMisconfiguredError) as missing_bucket:
        make_store(f"nobucket-{uuid.uuid4().hex[:8]}").put(PDF)
    assert missing_bucket.value.retryable is False
    with pytest.raises(PdfStoreAccessError) as bad_key:
        make_store(bucket, secret_access_key="wrong-secret-value").read(ref)
    assert bad_key.value.retryable is False
    with pytest.raises(PdfStoreAccessError):
        make_store(bucket, access_key_id="unknownkey", secret_access_key="wrong-secret-value").put(PDF)
    with pytest.raises(PdfStoreUnavailableError) as no_server:
        make_store(bucket, endpoint="http://127.0.0.1:1").read(ref)
    assert no_server.value.retryable is True
    for error in (missing_bucket.value, bad_key.value, no_server.value):
        assert bucket not in str(error) and "wrong-secret-value" not in str(error)
