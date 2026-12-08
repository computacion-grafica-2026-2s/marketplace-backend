"""The ``CatalogStore`` port: read-only access to the catalog bucket.

Implementations: ``S3CatalogStore`` (boto3) and ``FakeCatalogStore`` (in memory, for tests). Both raise
only the errors of ``errors.py``, never provider text.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Protocol

from app.infrastructure.catalog.errors import CatalogIntegrityError

# Documents read without a known size (pointer and manifest) are capped.
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


class CatalogStore(Protocol):
    def get_document(self, path: str) -> bytes:
        """Bytes of a small object (``current.json``, ``manifest.json``), capped at ``MAX_DOCUMENT_BYTES``.

        Raises ``CatalogObjectNotFoundError`` when the object does not exist.
        """
        ...

    def get_object(self, path: str, *, expected_size: int, expected_sha256: str) -> bytes:
        """Bytes of an object whose size and SHA-256 are known (the PDF). Both are verified.

        Raises ``CatalogIntegrityError`` when either differs, and never returns unverified bytes.
        """
        ...

    def presign_get(self, path: str, ttl_seconds: int) -> str:
        """A presigned GET URL valid for ``ttl_seconds``. Computed locally, no request is made."""
        ...


def verify_bytes(data: bytes, *, expected_size: int, expected_sha256: str) -> bytes:
    """``data`` when its size and SHA-256 match, otherwise ``CatalogIntegrityError`` (fixed message)."""
    if len(data) != expected_size:
        raise CatalogIntegrityError("the catalog object size differs from the manifest")
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected_sha256.lower()):
        raise CatalogIntegrityError("the catalog object SHA-256 differs from the manifest")
    return data
