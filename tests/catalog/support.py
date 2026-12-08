"""Builders for catalog tests: a manifest, the objects of a bucket and a ``FakeCatalogStore`` holding them."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from app.infrastructure.catalog.fake import FakeCatalogStore

VERSION = "20261208T153000Z-ab12cd3"
OTHER_VERSION = "20261209T100000Z-ef45ab6"
POINTER_PATH = "catalog/current.json"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pdf_bytes(label: str = "model") -> bytes:
    return f"%PDF-1.7\n% catalog test document {label}\n%%EOF\n".encode()


@dataclass
class Model:
    """One manifest entry plus the bytes of its three objects."""

    template_id: str
    parameters: dict[str, str]
    key: str = "combo-a"
    group: str = "muebles_exterior"
    version: str = VERSION
    pdf: bytes = field(default_factory=pdf_bytes)
    glb: bytes = b"glTF-fake-binary"
    poster: bytes = b"\xff\xd8\xff-fake-jpeg"
    parts: list[dict[str, str]] = field(
        default_factory=lambda: [{"name": "Base_Mesa", "label": "Base de la mesa"}]
    )

    def path(self, extension: str) -> str:
        return f"catalog/{self.version}/{self.group}/{self.key}.{extension}"

    def entry(self) -> dict[str, Any]:
        def ref(extension: str, data: bytes) -> dict[str, Any]:
            return {"path": self.path(extension), "size_bytes": len(data), "sha256": sha256(data)}

        return {
            "group": self.group,
            "template_id": self.template_id,
            "parameters": self.parameters,
            "key": self.key,
            "pdf": ref("pdf", self.pdf),
            "glb": ref("glb", self.glb),
            "poster": ref("jpg", self.poster),
            "parts": self.parts,
            "triangles": 100,
        }


def manifest_document(models: list[Model], version: str = VERSION) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "version": version,
        "generated_at": "2026-12-08T15:30:00Z",
        "generator": {"name": "catalog-builder", "git_sha": version[-7:]},
        "models": [model.entry() for model in models],
    }


def pointer_document(version: str = VERSION) -> dict[str, Any]:
    return {"schema_version": 1, "version": version, "manifest": f"catalog/{version}/manifest.json"}


def publish(
    store: FakeCatalogStore, models: list[Model], version: str = VERSION, *, point: bool = True
) -> None:
    """Upload a version to the fake bucket. ``point`` writes ``current.json`` last, as the builder does."""
    for model in models:
        model.version = version
        store.put(model.path("pdf"), model.pdf)
        store.put(model.path("glb"), model.glb)
        store.put(model.path("jpg"), model.poster)
    store.put(f"catalog/{version}/manifest.json", json.dumps(manifest_document(models, version)).encode())
    if point:
        store.put(POINTER_PATH, json.dumps(pointer_document(version)).encode())
