"""``CatalogService``: cached manifest, exact lookup, presigned links and the verified PDF.

Cache (decision): the parsed manifest is kept for ``manifest_ttl`` seconds. When the time is up,
``catalog/current.json`` is read again (a few bytes). The large ``manifest.json`` is read again only when
the version changed. When the bucket is unreachable and a manifest is already cached, the cached one keeps
being served (a log line says so); with nothing cached the error propagates.

A bucket without ``catalog/current.json`` (nothing published yet) behaves as an empty catalog.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.clock import Clock, utc_now
from app.infrastructure.catalog.errors import (
    CatalogManifestError,
    CatalogObjectNotFoundError,
    CatalogUnavailableError,
)
from app.infrastructure.catalog.manifest import (
    CURRENT_POINTER_PATH,
    Manifest,
    ModelEntry,
    empty_manifest,
    parse_manifest,
    parse_pointer,
)
from app.infrastructure.catalog.store import CatalogStore

logger = logging.getLogger("app.catalog")


@dataclass(frozen=True)
class ModelLinks:
    glb_url: str
    # None for an on-demand model: it is a GLB only, with no pre-rendered poster (the viewer renders live).
    poster_url: str | None
    expires_at: datetime


class CatalogService:
    def __init__(
        self,
        store: CatalogStore,
        *,
        manifest_ttl_seconds: int = 60,
        url_ttl_seconds: int = 900,
        clock: Clock = utc_now,
    ) -> None:
        self._store = store
        self._manifest_ttl = timedelta(seconds=manifest_ttl_seconds)
        self._url_ttl_seconds = url_ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._manifest: Manifest | None = None
        self._checked_at: datetime | None = None

    # ------------------------------------------------------------------ manifest

    def manifest(self) -> Manifest:
        """The active manifest (cached). Raises ``CatalogError`` subclasses."""
        now = self._clock()
        with self._lock:
            if (
                self._manifest is not None
                and self._checked_at is not None
                and now - self._checked_at < self._manifest_ttl
            ):
                return self._manifest
            try:
                manifest = self._refresh()
            except CatalogUnavailableError:
                if self._manifest is None:
                    raise
                logger.warning("catalog unreachable, serving the cached manifest")
                self._checked_at = now  # do not hit a failing bucket on every call
                return self._manifest
            self._manifest = manifest
            self._checked_at = now
            return manifest

    def _refresh(self) -> Manifest:
        try:
            pointer = parse_pointer(self._store.get_document(CURRENT_POINTER_PATH))
        except CatalogObjectNotFoundError:
            logger.warning("catalog has no current.json: treated as an empty catalog")
            return empty_manifest()
        if self._manifest is not None and self._manifest.version == pointer.version:
            return self._manifest  # same version: versions are immutable, nothing to download
        manifest = parse_manifest(self._store.get_document(pointer.manifest))
        if manifest.version != pointer.version:
            raise CatalogManifestError("the manifest version differs from the pointer")
        logger.info("catalog manifest loaded", extra={"catalog_version": manifest.version})
        return manifest

    # ------------------------------------------------------------------ lookup

    def has_template(self, template_id: str) -> bool:
        return self.manifest().has_template(template_id)

    def find_model(self, template_id: str, parameters: Mapping[str, str]) -> ModelEntry | None:
        return self.manifest().find(template_id, parameters)

    # ------------------------------------------------------------------ links and bytes

    def presign(self, entry: ModelEntry) -> ModelLinks:
        """Presigned GET URLs of the GLB and the poster (computed locally, no request)."""
        issued = self._clock()
        ttl = self._url_ttl_seconds
        return ModelLinks(
            glb_url=self._store.presign_get(entry.glb.path, ttl),
            poster_url=self._store.presign_get(entry.poster.path, ttl),
            expires_at=issued + timedelta(seconds=ttl),
        )

    def presign_glb(self, glb_path: str) -> ModelLinks:
        """Presigned GET URL of a single GLB (an on-demand model: no poster). Computed locally."""
        issued = self._clock()
        ttl = self._url_ttl_seconds
        return ModelLinks(
            glb_url=self._store.presign_get(glb_path, ttl),
            poster_url=None,
            expires_at=issued + timedelta(seconds=ttl),
        )

    def fetch_verified(self, path: str, size_bytes: int, sha256: str) -> bytes:
        """Bytes of an object (the PDF) with size and SHA-256 verified against the manifest values."""
        return self._store.get_object(path, expected_size=size_bytes, expected_sha256=sha256)
