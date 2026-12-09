"""``CatalogStore`` over an S3-compatible bucket (Railway Buckets) with boto3. Read-only use.

Errors are classified by the error code or the exception class only. The text of the provider is never
copied: it can contain the bucket, the key or request ids. boto3 and botocore are kept at WARNING level so
that no request URL (presigned or not) reaches the logs.
"""

from __future__ import annotations

import logging
from typing import Any

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from app.infrastructure.catalog.errors import (
    CatalogAccessError,
    CatalogError,
    CatalogManifestError,
    CatalogMisconfiguredError,
    CatalogObjectNotFoundError,
    CatalogUnavailableError,
)
from app.infrastructure.catalog.store import MAX_DOCUMENT_BYTES, verify_bytes

logger = logging.getLogger("app.catalog.s3")

CONNECT_TIMEOUT_SECONDS = 5
READ_TIMEOUT_SECONDS = 20
MAX_ATTEMPTS = 2

# Only NoSuchKey means "the object is not there". NoSuchBucket and any other 404 (wrong endpoint, proxy,
# bucket name) are deployment errors and must never look like an empty catalog.
_NOT_FOUND_CODES = frozenset({"NoSuchKey"})
_ACCESS_CODES = frozenset(
    {
        "AccessDenied",
        "403",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "InvalidToken",
        "ExpiredToken",
        "AllAccessDisabled",
    }
)


def classify_client_error(error: ClientError) -> CatalogError:
    """Map a botocore ``ClientError`` to a catalog error without using any provider text."""
    code = str(error.response.get("Error", {}).get("Code", ""))
    status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
    if code in _NOT_FOUND_CODES:
        return CatalogObjectNotFoundError()
    if code == "NoSuchBucket" or status == 404:
        return CatalogMisconfiguredError()
    if code in _ACCESS_CODES or status in (401, 403):
        return CatalogAccessError()
    # 5xx, throttling (SlowDown, 429), request timeouts and anything unknown: a retry can help.
    return CatalogUnavailableError()


def classify_exception(error: Exception) -> CatalogError:
    if isinstance(error, ClientError):
        return classify_client_error(error)
    # Connection errors, timeouts, other botocore failures and anything unexpected: a retry can help.
    return CatalogUnavailableError()


def build_s3_client(
    *,
    endpoint: str,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    addressing_style: str = "auto",
) -> Any:
    """The boto3 S3 client shared by the catalog and the temporary PDF store (same timeouts and retries)."""
    logging.getLogger("boto3").setLevel(logging.WARNING)
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style},
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            read_timeout=READ_TIMEOUT_SECONDS,
            retries={"max_attempts": MAX_ATTEMPTS, "mode": "standard"},
        ),
    )


class S3CatalogStore:
    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str,
        addressing_style: str = "auto",
        client: Any | None = None,
    ) -> None:
        self._bucket = bucket
        # ``client`` is injectable so tests can attach a botocore Stubber.
        self._client = client or build_s3_client(
            endpoint=endpoint,
            region=region,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            addressing_style=addressing_style,
        )

    def _read(self, path: str, limit: int) -> bytes:
        """Read at most ``limit + 1`` bytes of the object (the extra byte reveals an oversized object)."""
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=path)
            body = response["Body"]
            try:
                data: bytes = body.read(limit + 1)
            finally:
                body.close()
        except Exception as exc:
            error = classify_exception(exc)
            # A deployment error (bucket, credentials) is an ERROR line; a transient one is a warning.
            level = (
                logging.WARNING
                if error.retryable or isinstance(error, CatalogObjectNotFoundError)
                else logging.ERROR
            )
            logger.log(level, "catalog read failed", extra={"outcome": error.code})
            raise error from None
        return data

    def get_document(self, path: str) -> bytes:
        data = self._read(path, MAX_DOCUMENT_BYTES)
        if len(data) > MAX_DOCUMENT_BYTES:
            raise CatalogManifestError("the catalog document is too large")
        return data

    def get_object(self, path: str, *, expected_size: int, expected_sha256: str) -> bytes:
        data = self._read(path, expected_size)  # an oversized object is cut and fails the size check
        return verify_bytes(data, expected_size=expected_size, expected_sha256=expected_sha256)

    def presign_get(self, path: str, ttl_seconds: int) -> str:
        try:
            url: str = self._client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self._bucket, "Key": path},
                ExpiresIn=ttl_seconds,
            )
        except Exception as exc:
            error = classify_exception(exc)
            logger.warning("catalog presign failed", extra={"outcome": error.code})
            raise error from None
        return url
