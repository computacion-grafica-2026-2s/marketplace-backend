"""Catalog errors. The messages are fixed texts of this application.

No message carries provider text, a path, a URL or a credential, so any of them can be logged or stored in
``jobs.last_error``. ``retryable`` tells a job handler whether trying again can help.
"""

from __future__ import annotations


class CatalogError(Exception):
    """Base class of every catalog failure."""

    code = "CATALOG_ERROR"
    retryable = False

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.code)


class CatalogUnavailableError(CatalogError):
    """Network failure, timeout, throttling or a 5xx answer of the bucket: trying again can help."""

    code = "CATALOG_UNAVAILABLE"
    retryable = True


class CatalogAccessError(CatalogError):
    """The bucket refused the credentials (configuration problem). Not fixed by a retry."""

    code = "CATALOG_ACCESS_DENIED"


class CatalogMisconfiguredError(CatalogError):
    """The bucket or the endpoint does not exist (``NoSuchBucket``, a 404 that is not ``NoSuchKey``).

    A configuration problem of the deployment: never read as "empty catalog", not fixed by a retry.
    """

    code = "CATALOG_MISCONFIGURED"


class CatalogObjectNotFoundError(CatalogError):
    """The object does not exist in the bucket (S3 ``NoSuchKey`` only)."""

    code = "CATALOG_OBJECT_NOT_FOUND"


class CatalogIntegrityError(CatalogError):
    """The bytes read do not match the size or SHA-256 of the manifest. Never retried."""

    code = "CATALOG_INTEGRITY"


class CatalogManifestError(CatalogError):
    """``current.json`` or ``manifest.json`` is malformed or has an unsupported ``schema_version``."""

    code = "CATALOG_MANIFEST_INVALID"
