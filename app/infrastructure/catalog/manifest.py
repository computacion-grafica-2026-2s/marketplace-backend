"""Pointer and manifest of the 3D model catalog (``CONTRATO_CATALOGO_3D.md``, schema_version 1).

Pure code: parsing, validation and the exact lookup by ``(template_id, parameters)``. Every value of
``parameters`` is a string; the lookup compares strings only (``"1200"`` never matches ``1200`` or
``"1200.0"``) and ignores the order of the keys.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

from app.infrastructure.catalog.errors import CatalogManifestError

SCHEMA_VERSION = 1
CURRENT_POINTER_PATH = "catalog/current.json"
VERSION_PATTERN = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{7}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_KEY_PATTERN = re.compile(r"^[a-z0-9-]+$")
_PART_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")


def _check_under(value: str, prefix: str) -> str:
    """``value`` must be ``prefix`` plus ONE file name (no ``.``/``..``, no empty or extra segments)."""
    if not value.startswith(prefix):
        raise ValueError(f"is not under {prefix}")
    name = value[len(prefix) :]
    if not _SEGMENT_PATTERN.fullmatch(name) or name.endswith(".") or ".." in name:
        raise ValueError(f"is not a valid file name under {prefix}")
    return value


class _Strict(BaseModel):
    # Unknown fields are ignored: a later additive change of the manifest does not break this reader.
    model_config = ConfigDict(extra="ignore", frozen=True)


class CurrentPointer(_Strict):
    schema_version: Literal[1]
    version: Annotated[StrictStr, Field(pattern=VERSION_PATTERN.pattern)]
    manifest: StrictStr

    @model_validator(mode="after")
    def _manifest_path(self) -> CurrentPointer:
        # Exactly catalog/<version>/manifest.json, nothing else.
        if self.manifest != f"catalog/{self.version}/manifest.json":
            raise ValueError("the pointer must name catalog/<version>/manifest.json")
        return self


class ObjectRef(_Strict):
    path: StrictStr
    size_bytes: Annotated[StrictInt, Field(gt=0)]
    sha256: Annotated[StrictStr, Field(pattern=_SHA256_PATTERN.pattern)]


class Part(_Strict):
    name: Annotated[StrictStr, Field(pattern=_PART_NAME_PATTERN.pattern)]
    label: StrictStr


class ModelEntry(_Strict):
    group: Annotated[StrictStr, Field(pattern=_PART_NAME_PATTERN.pattern)]
    template_id: Annotated[StrictStr, Field(min_length=1)]
    parameters: dict[StrictStr, StrictStr]
    key: Annotated[StrictStr, Field(pattern=_KEY_PATTERN.pattern)]
    pdf: ObjectRef
    glb: ObjectRef
    poster: ObjectRef
    parts: list[Part] = []
    triangles: StrictInt | None = None


LookupKey = tuple[str, frozenset[tuple[str, str]]]


def lookup_key(template_id: str, parameters: Mapping[str, str]) -> LookupKey:
    return template_id, frozenset(parameters.items())


class Manifest(_Strict):
    schema_version: Literal[1]
    version: Annotated[StrictStr, Field(pattern=VERSION_PATTERN.pattern)]
    models: list[ModelEntry]

    _index: dict[LookupKey, ModelEntry] = PrivateAttr(default_factory=dict)
    _templates: frozenset[str] = PrivateAttr(default=frozenset())

    @model_validator(mode="after")
    def _build_index(self) -> Manifest:
        index: dict[LookupKey, ModelEntry] = {}
        for entry in self.models:
            prefix = f"catalog/{self.version}/{entry.group}/"
            for ref in (entry.pdf, entry.glb, entry.poster):
                _check_under(ref.path, prefix)
            key = lookup_key(entry.template_id, entry.parameters)
            if key in index:
                raise ValueError("two models share the same template and parameters")
            index[key] = entry
        self._index = index
        self._templates = frozenset(entry.template_id for entry in self.models)
        return self

    @property
    def published(self) -> bool:
        """False for the stand-in of a bucket without ``catalog/current.json``."""
        return self.version != UNPUBLISHED_VERSION

    def has_template(self, template_id: str) -> bool:
        return template_id in self._templates

    def find(self, template_id: str, parameters: Mapping[str, str]) -> ModelEntry | None:
        """Exact match on the template and on every parameter (strings, any key order)."""
        return self._index.get(lookup_key(template_id, parameters))


UNPUBLISHED_VERSION = "00000000T000000Z-0000000"


def empty_manifest() -> Manifest:
    """Stand-in used while no catalog version has been published (``published`` is false)."""
    return Manifest(schema_version=1, version=UNPUBLISHED_VERSION, models=[])


def _load_json(raw: bytes) -> object:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise CatalogManifestError("the catalog document is not valid JSON") from None


def parse_pointer(raw: bytes) -> CurrentPointer:
    try:
        return CurrentPointer.model_validate(_load_json(raw))
    except ValidationError:
        raise CatalogManifestError(
            "the catalog pointer is not valid or its schema_version is unsupported"
        ) from None


def parse_manifest(raw: bytes) -> Manifest:
    try:
        return Manifest.model_validate(_load_json(raw))
    except ValidationError:
        raise CatalogManifestError(
            "the catalog manifest is not valid or its schema_version is unsupported"
        ) from None
