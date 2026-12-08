"""In-memory ``CatalogStore`` for tests (and local experiments). Makes no network call."""

from __future__ import annotations

from urllib.parse import quote

from app.infrastructure.catalog.errors import (
    CatalogError,
    CatalogManifestError,
    CatalogObjectNotFoundError,
)
from app.infrastructure.catalog.store import MAX_DOCUMENT_BYTES, verify_bytes


class FakeCatalogStore:
    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects: dict[str, bytes] = dict(objects or {})
        self.reads: list[str] = []  # paths read, in order (to check caching)
        self.failures: dict[str, CatalogError] = {}  # path -> error raised by the next reads

    def put(self, path: str, data: bytes) -> None:
        self.objects[path] = data

    def fail(self, path: str, error: CatalogError | None) -> None:
        """Make reads of ``path`` raise ``error`` (``None`` removes the failure)."""
        if error is None:
            self.failures.pop(path, None)
        else:
            self.failures[path] = error

    def _read(self, path: str) -> bytes:
        self.reads.append(path)
        failure = self.failures.get(path)
        if failure is not None:
            raise failure
        try:
            return self.objects[path]
        except KeyError:
            raise CatalogObjectNotFoundError() from None

    def get_document(self, path: str) -> bytes:
        data = self._read(path)
        if len(data) > MAX_DOCUMENT_BYTES:
            raise CatalogManifestError("the catalog document is too large")
        return data

    def get_object(self, path: str, *, expected_size: int, expected_sha256: str) -> bytes:
        return verify_bytes(self._read(path), expected_size=expected_size, expected_sha256=expected_sha256)

    def presign_get(self, path: str, ttl_seconds: int) -> str:
        return f"https://bucket.invalid/{quote(path)}?ttl={ttl_seconds}&signature=fake"
