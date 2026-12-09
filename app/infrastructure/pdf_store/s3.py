"""``TempPdfStore`` over a prefix of a private S3 bucket (``TEMP_PDF_STORE=s3``).

Why it exists: on platforms where every service has its own disk (Railway), the backend, the quotation worker
and the email worker cannot share ``CAD_TEMP_DIRECTORY``. The bucket is the one place all of them reach.

Same guarantees as the directory store:

* The object name is generated here (``secrets.token_hex(16)`` plus ``.pdf``) under the configured prefix.
  Nothing from a request becomes part of a key. Every reference is checked against ``PDF_REF_PATTERN`` before
  it is read or deleted, so a hostile value (``../x``, a path, a wildcard) never reaches the bucket.
* A write is one ``PutObject`` (or one ``CopyObject``): S3 shows the object only when it is complete, so a
  reader never sees a partial PDF. There is no temporary name to clean up.
* Delete is idempotent: a missing object is not an error.
* The orphan sweep lists only the prefix (paginated), considers only names that match the pattern and are
  older than the limit by ``LastModified``, and never touches anything else (the catalog lives under
  ``catalog/``, which the settings refuse as a prefix).
* A read is capped at ``max_bytes`` and, when the object carries the SHA-256 recorded at write time, checked
  against it. A mismatch reads as "missing": the callers already verify against the job's own hash too.

Privacy: the PDFs hold the customer's configuration. Objects are written without an ACL (they inherit the
bucket's private default), no public or presigned URL is ever produced for them, and downloads go through
the backend (``app/modules/cad/download.py``).

Errors are classified like the catalog's (``app.infrastructure.catalog.s3``): the error code or exception
class only, never provider text. Logs carry a fixed message and the outcome code, never a key, a URL or a
bucket name.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from app.infrastructure.catalog.errors import (
    CatalogAccessError,
    CatalogError,
    CatalogIntegrityError,
    CatalogMisconfiguredError,
    CatalogObjectNotFoundError,
)
from app.infrastructure.catalog.s3 import build_s3_client, classify_exception
from app.infrastructure.catalog.store import verify_bytes
from app.infrastructure.pdf_store.base import PDF_MAGIC, is_valid_ref
from app.infrastructure.pdf_store.errors import (
    PdfStoreAccessError,
    PdfStoreError,
    PdfStoreMisconfiguredError,
    PdfStoreUnavailableError,
)

logger = logging.getLogger("app.pdf_store.s3")

CATALOG_PREFIX = "catalog/"
DEFAULT_LIST_PAGE_SIZE = 1000
SHA256_METADATA_KEY = "sha256"
# CopyObject is missing or refused by some S3-compatible servers: those answers switch to download and upload.
_COPY_UNSUPPORTED_CODES = frozenset(
    {"NotImplemented", "XNotImplemented", "InvalidRequest", "InvalidArgument"}
)


def _to_store_error(error: CatalogError) -> PdfStoreError:
    if isinstance(error, CatalogAccessError):
        return PdfStoreAccessError()
    if isinstance(error, CatalogMisconfiguredError):
        return PdfStoreMisconfiguredError()
    return PdfStoreUnavailableError()


def _log_failure(operation: str, error: CatalogError) -> None:
    level = logging.WARNING if error.retryable else logging.ERROR  # a deployment error is an ERROR line
    logger.log(level, f"temporary pdf {operation} failed", extra={"outcome": error.code})


class S3PdfStore:
    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str,
        prefix: str = "tmp/",
        catalog_bucket: str | None = None,
        addressing_style: str = "auto",
        max_bytes: int = 10_485_760,
        list_page_size: int = DEFAULT_LIST_PAGE_SIZE,
        client: Any | None = None,
    ) -> None:
        if not prefix.endswith("/") or prefix.startswith(("/", CATALOG_PREFIX)) or "//" in prefix:
            raise ValueError("the temporary PDF prefix is not valid")
        if ".." in prefix.split("/"):
            raise ValueError("the temporary PDF prefix is not valid")
        if not 1 <= list_page_size <= DEFAULT_LIST_PAGE_SIZE:
            raise ValueError("the list page size must be between 1 and 1000")
        self._bucket = bucket
        self._catalog_bucket = catalog_bucket or bucket
        self._prefix = prefix
        self._max_bytes = max_bytes
        self._page_size = list_page_size
        # ``client`` is injectable so tests can use a fake or a botocore Stubber.
        self._client = client or build_s3_client(
            endpoint=endpoint,
            region=region,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            addressing_style=addressing_style,
        )

    # ------------------------------------------------------------------ port

    def is_valid_ref(self, ref: str) -> bool:
        return is_valid_ref(ref)

    def put(self, content: bytes) -> str:
        ref = f"{secrets.token_hex(16)}.pdf"
        self._put(self._key(ref), content)
        return ref

    def read(self, ref: str) -> bytes | None:
        if not is_valid_ref(ref):
            return None
        try:
            data, metadata = self._get(self._bucket, self._key(ref), self._max_bytes)
        except CatalogObjectNotFoundError:
            return None
        except CatalogError as error:
            raise _to_store_error(error) from None
        if len(data) > self._max_bytes:
            logger.warning("temporary pdf is larger than the limit, treated as missing")
            return None
        recorded = metadata.get(SHA256_METADATA_KEY)
        if recorded is not None and not hmac.compare_digest(hashlib.sha256(data).hexdigest(), recorded):
            logger.warning("temporary pdf differs from the hash recorded at write time, treated as missing")
            return None
        return data

    def delete(self, ref: str) -> bool:
        if not is_valid_ref(ref):
            raise ValueError("invalid temporary PDF reference")
        key = self._key(ref)
        try:
            existed = self._exists(key)
            # DeleteObject succeeds for a missing key, so the check above only feeds the result.
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise self._failure("delete", exc) from None
        return existed

    def sweep(self, older_than: datetime) -> list[str]:
        """Remove the stored PDFs last modified before ``older_than`` (paginated, prefix only)."""
        if older_than.tzinfo is None:
            older_than = older_than.replace(tzinfo=UTC)
        removed: list[str] = []
        token: str | None = None
        while True:
            arguments: dict[str, Any] = {
                "Bucket": self._bucket,
                "Prefix": self._prefix,
                "MaxKeys": self._page_size,
            }
            if token is not None:
                arguments["ContinuationToken"] = token
            try:
                page = self._client.list_objects_v2(**arguments)
                for item in page.get("Contents", []):
                    ref = str(item["Key"])[len(self._prefix) :]
                    if not is_valid_ref(ref) or item["LastModified"] >= older_than:
                        continue
                    self._client.delete_object(Bucket=self._bucket, Key=self._key(ref))
                    removed.append(ref)
            except Exception as exc:
                raise self._failure("sweep", exc) from None
            if not page.get("IsTruncated"):
                return removed
            token = page.get("NextContinuationToken")
            if not token:
                return removed

    # ------------------------------------------------------------------ server-side copy

    def copy_catalog_object(self, source_path: str, *, expected_size: int, expected_sha256: str) -> str:
        """Copy a catalog PDF to a new temporary object and verify it (see ``ServerSideCopy``).

        ``CopyObject`` moves the bytes inside the provider. Because nothing downloaded them yet, the copy is
        read back and checked (size, SHA-256, ``%PDF-``) before its reference is returned; a failed copy is
        deleted. When the server cannot copy (``NotImplemented`` and similar), the object is downloaded,
        verified and uploaded instead.
        """
        parts = source_path.split("/")
        if not source_path.startswith(CATALOG_PREFIX) or ".." in parts or "" in parts:
            raise CatalogObjectNotFoundError()  # manifest paths live under catalog/; nothing is requested
        ref = f"{secrets.token_hex(16)}.pdf"
        key = self._key(ref)
        try:
            self._client.copy_object(
                Bucket=self._bucket,
                Key=key,
                CopySource={"Bucket": self._catalog_bucket, "Key": source_path},
                MetadataDirective="REPLACE",
                ContentType="application/pdf",
                Metadata={SHA256_METADATA_KEY: expected_sha256.lower()},
            )
        except Exception as exc:
            if _copy_is_unsupported(exc):
                return self._copy_by_download(source_path, ref, expected_size, expected_sha256)
            error = classify_exception(exc)
            _log_failure("copy", error)
            if isinstance(error, CatalogObjectNotFoundError):
                raise error from None  # the source object is not there
            # A refusal or a missing bucket most likely concerns the write side (the key of the catalog is
            # often read-only), so it is reported as a temporary store problem.
            raise _to_store_error(error) from None
        try:
            data, _ = self._get(self._bucket, key, expected_size)
            self._check_pdf(data, expected_size, expected_sha256)
        except BaseException:
            self._delete_quietly(key)
            raise
        return ref

    def _copy_by_download(self, source_path: str, ref: str, expected_size: int, expected_sha256: str) -> str:
        data, _ = self._get(self._catalog_bucket, source_path, expected_size)
        self._check_pdf(data, expected_size, expected_sha256)
        self._put(self._key(ref), data)
        return ref

    @staticmethod
    def _check_pdf(data: bytes, expected_size: int, expected_sha256: str) -> None:
        verify_bytes(data, expected_size=expected_size, expected_sha256=expected_sha256)
        if not data.startswith(PDF_MAGIC):
            raise CatalogIntegrityError("the catalog object is not a PDF document")

    # ------------------------------------------------------------------ internals

    def _key(self, ref: str) -> str:
        return f"{self._prefix}{ref}"

    def _put(self, key: str, content: bytes) -> None:
        try:
            self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=content,
                ContentType="application/pdf",
                Metadata={SHA256_METADATA_KEY: hashlib.sha256(content).hexdigest()},
            )
        except Exception as exc:
            raise self._failure("write", exc) from None

    def _get(self, bucket: str, key: str, limit: int) -> tuple[bytes, dict[str, str]]:
        """At most ``limit + 1`` bytes (the extra byte reveals an oversized object) and the object metadata.

        Raises ``CatalogObjectNotFoundError`` for ``NoSuchKey`` and other ``CatalogError`` otherwise.
        """
        try:
            response = self._client.get_object(Bucket=bucket, Key=key)
            body = response["Body"]
            try:
                data: bytes = body.read(limit + 1)
            finally:
                body.close()
            metadata = {str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()}
        except Exception as exc:
            error = classify_exception(exc)
            if not isinstance(error, CatalogObjectNotFoundError):
                _log_failure("read", error)
            raise error from None
        return data, metadata

    def _exists(self, key: str) -> bool:
        page = self._client.list_objects_v2(Bucket=self._bucket, Prefix=key, MaxKeys=1)
        return any(item["Key"] == key for item in page.get("Contents", []))

    def _delete_quietly(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            logger.warning(
                "temporary pdf copy could not be removed", extra={"outcome": classify_exception(exc).code}
            )

    def _failure(self, operation: str, exc: Exception) -> PdfStoreError:
        error = classify_exception(exc)
        _log_failure(operation, error)
        return _to_store_error(error)


def _copy_is_unsupported(exc: Exception) -> bool:
    if not isinstance(exc, ClientError):
        return False
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
    return code in _COPY_UNSUPPORTED_CODES or status == 501
