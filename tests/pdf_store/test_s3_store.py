"""``S3PdfStore`` against an in-memory S3 client: names, atomic writes, reads, deletes, sweep and copy."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta

import pytest
from botocore.exceptions import ConnectTimeoutError

from app.infrastructure.catalog.errors import (
    CatalogIntegrityError,
    CatalogObjectNotFoundError,
)
from app.infrastructure.pdf_store.base import PDF_REF_PATTERN, ServerSideCopy
from app.infrastructure.pdf_store.directory import DirectoryPdfStore
from app.infrastructure.pdf_store.errors import (
    PdfStoreAccessError,
    PdfStoreError,
    PdfStoreMisconfiguredError,
    PdfStoreUnavailableError,
)
from app.infrastructure.pdf_store.s3 import S3PdfStore
from tests.pdf_store.fake_s3 import FakeS3Client, client_error

BUCKET = "private-bucket-name"
PDF = b"%PDF-1.7\n% temp test document\n%%EOF\n"
HOSTILE = [
    "../" + "a" * 32 + ".pdf",
    "tmp/" + "a" * 32 + ".pdf",
    "a" * 32 + ".pdf/",
    "a" * 32 + ".PDF",
    "A" * 32 + ".pdf",
    "a" * 31 + ".pdf",
    "*",
    "",
    "..",
    "a" * 32 + ".pdf\n",
    "catalog/current.json",
    "%2e%2e%2fx.pdf",
]


def make_store(client: FakeS3Client, **overrides: object) -> S3PdfStore:
    arguments: dict[str, object] = {
        "endpoint": "https://storage.example.invalid",
        "bucket": BUCKET,
        "access_key_id": "AKIAEXAMPLEONLY",
        "secret_access_key": "secret-example-only",
        "region": "us-east-1",
        "client": client,
    }
    arguments.update(overrides)
    return S3PdfStore(**arguments)  # type: ignore[arg-type]


@pytest.fixture
def client() -> FakeS3Client:
    return FakeS3Client()


def test_put_generates_the_name_and_writes_one_complete_private_object(client: FakeS3Client) -> None:
    store = make_store(client)
    refs = {store.put(PDF) for _ in range(20)}
    assert len(refs) == 20 and all(PDF_REF_PATTERN.fullmatch(ref) for ref in refs)
    assert client.keys(BUCKET) == sorted(f"tmp/{ref}" for ref in refs)
    stored = client.objects[(BUCKET, f"tmp/{next(iter(refs))}")]
    assert stored.data == PDF and stored.content_type == "application/pdf"
    assert stored.metadata == {"sha256": hashlib.sha256(PDF).hexdigest()}
    # One request per write and nothing else: no multipart pieces, no ACL (the fake rejects the argument).
    assert {call[0] for call in client.calls} == {"put_object"} and len(client.calls) == 20


def test_a_failed_write_leaves_no_object_and_raises_a_classified_error(client: FakeS3Client) -> None:
    store = make_store(client)
    client.fail_next("put_object", ConnectTimeoutError(endpoint_url="https://secret.example.invalid/x"))
    with pytest.raises(PdfStoreUnavailableError) as raised:
        store.put(PDF)
    assert raised.value.retryable is True and "secret.example" not in str(raised.value)
    assert client.keys(BUCKET) == []


def test_read_returns_the_bytes_and_none_when_missing(client: FakeS3Client) -> None:
    store = make_store(client)
    ref = store.put(PDF)
    assert store.read(ref) == PDF
    assert store.read("b" * 32 + ".pdf") is None  # NoSuchKey, not an error


def test_read_treats_bytes_that_differ_from_the_recorded_hash_as_missing(client: FakeS3Client) -> None:
    store = make_store(client)
    ref = store.put(PDF)
    client.objects[(BUCKET, f"tmp/{ref}")].data = PDF + b"tampered"
    assert store.read(ref) is None


def test_read_is_capped_at_the_size_limit(client: FakeS3Client) -> None:
    store = make_store(client, max_bytes=len(PDF) - 1)
    ref = store.put(PDF)
    assert store.read(ref) is None


@pytest.mark.parametrize("ref", HOSTILE)
def test_a_hostile_reference_never_reaches_the_bucket(client: FakeS3Client, ref: str) -> None:
    store = make_store(client)
    client.seed(BUCKET, "catalog/current.json", b"{}")
    assert store.is_valid_ref(ref) is False
    assert store.read(ref) is None
    with pytest.raises(ValueError):
        store.delete(ref)
    assert client.calls == []
    assert client.keys(BUCKET) == ["catalog/current.json"]


def test_delete_is_idempotent_and_says_whether_something_was_removed(client: FakeS3Client) -> None:
    store = make_store(client)
    ref = store.put(PDF)
    client.seed(BUCKET, "catalog/v1/g/original.pdf", PDF)
    assert store.delete(ref) is True
    assert store.delete(ref) is False
    assert client.keys(BUCKET) == ["catalog/v1/g/original.pdf"]  # the catalog object stays


def test_delete_does_not_take_a_longer_key_for_the_object(client: FakeS3Client) -> None:
    store = make_store(client)
    ref = "c" * 32 + ".pdf"
    client.seed(BUCKET, f"tmp/{ref}.bak", PDF)  # shares the listing prefix of the reference
    assert store.delete(ref) is False


def test_sweep_removes_old_valid_names_under_the_prefix_only(client: FakeS3Client) -> None:
    store = make_store(client)
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    old, fresh = now - timedelta(hours=30), now - timedelta(hours=1)
    stale_ref, fresh_ref = "1" * 32 + ".pdf", "2" * 32 + ".pdf"
    client.seed(BUCKET, f"tmp/{stale_ref}", PDF, old)
    client.seed(BUCKET, f"tmp/{fresh_ref}", PDF, fresh)
    # Old objects that are not stored PDFs, and the catalog, must survive.
    client.seed(BUCKET, "tmp/notes.txt", b"x", old)
    client.seed(BUCKET, f"tmp/sub/{stale_ref}", PDF, old)
    client.seed(BUCKET, f"tmp/{stale_ref}.bak", PDF, old)
    client.seed(BUCKET, f"catalog/{stale_ref}", PDF, old)
    client.seed(BUCKET, f"other/{stale_ref}", PDF, old)
    assert store.sweep(now - timedelta(hours=24)) == [stale_ref]
    assert client.keys(BUCKET) == sorted(
        [
            f"tmp/{fresh_ref}",
            "tmp/notes.txt",
            f"tmp/sub/{stale_ref}",
            f"tmp/{stale_ref}.bak",
            f"catalog/{stale_ref}",
            f"other/{stale_ref}",
        ]
    )


def test_sweep_pages_through_more_than_one_thousand_objects(client: FakeS3Client) -> None:
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    for number in range(2300):
        client.seed(BUCKET, f"tmp/{number:032x}.pdf", PDF, now - timedelta(hours=48))
    for number in range(2300, 2310):
        client.seed(BUCKET, f"tmp/{number:032x}.pdf", PDF, now)
    store = make_store(client)  # default page size 1000
    removed = store.sweep(now - timedelta(hours=24))
    assert len(removed) == 2300 and len(set(removed)) == 2300
    assert len(client.keys(BUCKET)) == 10
    assert len(client.operations("list_objects_v2")) == 3


def test_sweep_works_with_a_small_page_size_and_a_naive_cutoff(client: FakeS3Client) -> None:
    store = make_store(client, list_page_size=2)
    old = datetime(2026, 1, 1, tzinfo=UTC)
    for number in range(7):
        client.seed(BUCKET, f"tmp/{number:032x}.pdf", PDF, old)
    assert len(store.sweep(datetime(2026, 6, 1))) == 7  # naive means UTC
    assert client.keys(BUCKET) == []
    assert len(client.operations("list_objects_v2")) == 4


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (client_error("AccessDenied", 403), PdfStoreAccessError),
        (client_error("InvalidAccessKeyId", 403), PdfStoreAccessError),
        (client_error("SignatureDoesNotMatch", 403), PdfStoreAccessError),
        (client_error("NoSuchBucket", 404), PdfStoreMisconfiguredError),
        (client_error("SlowDown", 503), PdfStoreUnavailableError),
        (client_error("InternalError", 500), PdfStoreUnavailableError),
        (ConnectTimeoutError(endpoint_url="https://x.invalid"), PdfStoreUnavailableError),
    ],
)
def test_errors_are_classified_without_provider_text(
    client: FakeS3Client, caplog: pytest.LogCaptureFixture, error: Exception, expected: type[PdfStoreError]
) -> None:
    store = make_store(client)
    ref = "d" * 32 + ".pdf"
    client.seed(BUCKET, f"tmp/{ref}", PDF)
    caplog.set_level(logging.DEBUG)
    for operation in ("get_object", "put_object", "list_objects_v2"):
        client.fail_next(operation, error)
    with pytest.raises(expected) as read_error:
        store.read(ref)
    with pytest.raises(expected):
        store.put(PDF)
    with pytest.raises(expected):
        store.delete(ref)
    assert read_error.value.retryable is (expected is PdfStoreUnavailableError)
    assert client.keys(BUCKET) == [f"tmp/{ref}"]
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    assert "provider text" not in logged and BUCKET not in logged
    assert "secret.example" not in logged and "AKIAEXAMPLEONLY" not in logged


def test_the_prefix_must_stay_out_of_the_catalog(client: FakeS3Client) -> None:
    for bad in ("catalog/", "catalog/tmp/", "tmp", "/tmp/", "tmp//x/", "a/../b/"):
        with pytest.raises(ValueError):
            make_store(client, prefix=bad)
    assert make_store(client, prefix="scratch/pdfs/").put(PDF)
    assert client.keys(BUCKET)[0].startswith("scratch/pdfs/")


# ------------------------------------------------------------------ server-side copy


def _catalog_pdf(client: FakeS3Client, bucket: str = BUCKET) -> tuple[str, int, str]:
    path = "catalog/20261208T153000Z-ab12cd3/muebles_exterior/combo-a.pdf"
    client.seed(bucket, path, PDF)
    return path, len(PDF), hashlib.sha256(PDF).hexdigest()


def test_the_store_offers_server_side_copy_and_the_directory_store_does_not(
    client: FakeS3Client, tmp_path: object
) -> None:
    assert isinstance(make_store(client), ServerSideCopy)
    assert not isinstance(DirectoryPdfStore(tmp_path), ServerSideCopy)  # type: ignore[arg-type]


def test_copy_uses_copy_object_then_verifies_by_reading_back(client: FakeS3Client) -> None:
    store = make_store(client)
    path, size, digest = _catalog_pdf(client)
    ref = store.copy_catalog_object(path, expected_size=size, expected_sha256=digest)
    assert PDF_REF_PATTERN.fullmatch(ref)
    assert [call[0] for call in client.calls] == ["copy_object", "get_object"]
    assert client.objects[(BUCKET, f"tmp/{ref}")].data == PDF
    assert client.objects[(BUCKET, path)].data == PDF  # the original is untouched
    assert store.read(ref) == PDF


def test_copy_from_a_separate_catalog_bucket(client: FakeS3Client) -> None:
    store = make_store(client, bucket="temp-bucket", catalog_bucket="catalog-bucket")
    path, size, digest = _catalog_pdf(client, "catalog-bucket")
    ref = store.copy_catalog_object(path, expected_size=size, expected_sha256=digest)
    assert client.keys("temp-bucket") == [f"tmp/{ref}"] and client.keys("catalog-bucket") == [path]


@pytest.mark.parametrize("which", ["size", "sha256", "magic"])
def test_a_copy_that_fails_verification_is_deleted_and_never_returned(
    client: FakeS3Client, which: str
) -> None:
    store = make_store(client)
    path, size, digest = _catalog_pdf(client)
    if which == "magic":
        body = b"NOT-A-PDF-but-has-the-right-hash"
        client.seed(BUCKET, path, body)
        size, digest = len(body), hashlib.sha256(body).hexdigest()
    elif which == "size":
        size += 1
    else:
        digest = "0" * 64
    with pytest.raises(CatalogIntegrityError) as raised:
        store.copy_catalog_object(path, expected_size=size, expected_sha256=digest)
    assert raised.value.retryable is False
    assert client.keys(BUCKET, "tmp/") == []


def test_copy_of_a_missing_source_is_not_found_and_leaves_nothing(client: FakeS3Client) -> None:
    store = make_store(client)
    with pytest.raises(CatalogObjectNotFoundError):
        store.copy_catalog_object("catalog/v/g/missing.pdf", expected_size=1, expected_sha256="0" * 64)
    assert client.keys(BUCKET) == []


@pytest.mark.parametrize(
    "path",
    [
        "tmp/" + "a" * 32 + ".pdf",
        "../catalog/x.pdf",
        "catalog/../tmp/x.pdf",
        "catalog//x.pdf",
        "",
        "/catalog/x",
    ],
)
def test_copy_only_reads_paths_under_catalog(client: FakeS3Client, path: str) -> None:
    store = make_store(client)
    with pytest.raises(CatalogObjectNotFoundError):
        store.copy_catalog_object(path, expected_size=1, expected_sha256="0" * 64)
    assert client.calls == []


def test_copy_falls_back_to_download_and_upload_when_the_server_cannot_copy(client: FakeS3Client) -> None:
    store = make_store(client)
    path, size, digest = _catalog_pdf(client)
    client.fail_next("copy_object", client_error("NotImplemented", 501, "CopyObject"))
    ref = store.copy_catalog_object(path, expected_size=size, expected_sha256=digest)
    assert [call[0] for call in client.calls] == ["copy_object", "get_object", "put_object"]
    assert store.read(ref) == PDF


def test_copy_fallback_still_verifies_the_source(client: FakeS3Client) -> None:
    store = make_store(client)
    path, size, _ = _catalog_pdf(client)
    client.fail_next("copy_object", client_error("NotImplemented", 501, "CopyObject"))
    with pytest.raises(CatalogIntegrityError):
        store.copy_catalog_object(path, expected_size=size, expected_sha256="0" * 64)
    assert client.keys(BUCKET, "tmp/") == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (client_error("AccessDenied", 403, "CopyObject"), PdfStoreAccessError),
        (client_error("NoSuchBucket", 404, "CopyObject"), PdfStoreMisconfiguredError),
        (client_error("SlowDown", 503, "CopyObject"), PdfStoreUnavailableError),
    ],
)
def test_copy_errors_are_classified(
    client: FakeS3Client, error: Exception, expected: type[Exception]
) -> None:
    store = make_store(client)
    path, size, digest = _catalog_pdf(client)
    client.fail_next("copy_object", error)
    with pytest.raises(expected):
        store.copy_catalog_object(path, expected_size=size, expected_sha256=digest)
    assert client.keys(BUCKET, "tmp/") == []
