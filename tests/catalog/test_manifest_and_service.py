"""Manifest validation, exact lookup, TTL cache, version change and verified reads (no database)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.infrastructure.catalog.errors import (
    CatalogIntegrityError,
    CatalogManifestError,
    CatalogObjectNotFoundError,
    CatalogUnavailableError,
)
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.catalog.manifest import parse_manifest, parse_pointer
from app.infrastructure.catalog.service import CatalogService
from tests.catalog.support import (
    OTHER_VERSION,
    POINTER_PATH,
    VERSION,
    Model,
    manifest_document,
    pdf_bytes,
    pointer_document,
    publish,
    sha256,
)

NOW = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def exterior(**parameters: str) -> Model:
    return Model("exterior-study", parameters or {"forma": "rectangular", "capacidad": "6"})


def service_for(store: FakeCatalogStore, clock: Clock | None = None, ttl: int = 60) -> CatalogService:
    return CatalogService(store, manifest_ttl_seconds=ttl, url_ttl_seconds=900, clock=clock or Clock())


# ------------------------------------------------------------------------------------------ parsing


def test_a_valid_manifest_parses() -> None:
    manifest = parse_manifest(json.dumps(manifest_document([exterior()])).encode())
    assert manifest.version == VERSION
    assert manifest.has_template("exterior-study")
    assert not manifest.has_template("music-box")


@pytest.mark.parametrize("version", [0, 2, "1", None])
def test_an_unsupported_schema_version_is_refused(version: object) -> None:
    document = manifest_document([exterior()])
    document["schema_version"] = version
    with pytest.raises(CatalogManifestError):
        parse_manifest(json.dumps(document).encode())
    pointer = pointer_document()
    pointer["schema_version"] = version
    with pytest.raises(CatalogManifestError):
        parse_pointer(json.dumps(pointer).encode())


def test_a_manifest_that_is_not_json_or_has_bad_fields_is_refused() -> None:
    with pytest.raises(CatalogManifestError):
        parse_manifest(b"not json")
    document = manifest_document([exterior()])
    document["models"][0]["pdf"]["sha256"] = "XYZ"
    with pytest.raises(CatalogManifestError):
        parse_manifest(json.dumps(document).encode())


@pytest.mark.parametrize("path", ["../secret.pdf", "/catalog/x.pdf", "other/x.pdf", "catalog/a//b.pdf"])
def test_paths_outside_the_catalog_are_refused(path: str) -> None:
    document = manifest_document([exterior()])
    document["models"][0]["glb"]["path"] = path
    with pytest.raises(CatalogManifestError):
        parse_manifest(json.dumps(document).encode())


def test_two_entries_for_the_same_combination_are_refused() -> None:
    first, second = exterior(), exterior()
    second.key = "combo-b"
    with pytest.raises(CatalogManifestError):
        parse_manifest(json.dumps(manifest_document([first, second])).encode())


# ------------------------------------------------------------------------------------------- lookup


def test_lookup_is_exact_and_ignores_the_order_of_keys() -> None:
    model = Model("exterior-study", {"forma": "rectangular", "capacidad": "6", "ancho": "1200"})
    manifest = parse_manifest(json.dumps(manifest_document([model])).encode())
    same = {"ancho": "1200", "capacidad": "6", "forma": "rectangular"}
    assert manifest.find("exterior-study", same) is not None
    assert manifest.find("exterior-study", {**same, "ancho": "1200.0"}) is None  # strings only
    assert manifest.find("exterior-study", {**same, "forma": "Rectangular"}) is None
    assert manifest.find("exterior-study", {"forma": "rectangular", "capacidad": "6"}) is None  # key missing
    assert manifest.find("exterior-study", {**same, "extra": "x"}) is None  # extra key
    assert manifest.find("music-box", same) is None


def test_a_number_is_never_equal_to_its_string() -> None:
    manifest = parse_manifest(json.dumps(manifest_document([Model("t", {"ancho": "1200"})])).encode())
    assert manifest.find("t", {"ancho": 1200}) is None  # type: ignore[dict-item]


# ----------------------------------------------------------------------------------------- service


def test_the_manifest_is_cached_for_the_ttl_and_read_again_after_it() -> None:
    store, clock = FakeCatalogStore(), Clock()
    publish(store, [exterior()])
    service = service_for(store, clock, ttl=60)

    assert service.has_template("exterior-study")
    assert service.has_template("exterior-study")
    assert store.reads == [POINTER_PATH, f"catalog/{VERSION}/manifest.json"]

    clock.now += timedelta(seconds=61)
    assert service.has_template("exterior-study")
    # Same version: only the small pointer is read again, the manifest is not downloaded twice.
    assert store.reads[2:] == [POINTER_PATH]


def test_a_changed_current_version_is_picked_up_after_the_ttl() -> None:
    store, clock = FakeCatalogStore(), Clock()
    publish(store, [exterior()])
    service = service_for(store, clock)
    assert service.find_model("exterior-study", {"forma": "rectangular", "capacidad": "6"}) is not None

    publish(store, [Model("exterior-study", {"forma": "hexagonal", "capacidad": "4"})], OTHER_VERSION)
    # Still inside the TTL: the old manifest answers.
    assert service.find_model("exterior-study", {"forma": "hexagonal", "capacidad": "4"}) is None
    clock.now += timedelta(seconds=61)
    assert service.find_model("exterior-study", {"forma": "hexagonal", "capacidad": "4"}) is not None
    assert service.find_model("exterior-study", {"forma": "rectangular", "capacidad": "6"}) is None
    assert service.manifest().version == OTHER_VERSION


def test_a_pointer_to_a_manifest_of_another_version_is_refused() -> None:
    store = FakeCatalogStore()
    publish(store, [exterior()], point=False)
    store.put(POINTER_PATH, json.dumps(pointer_document(OTHER_VERSION)).encode())
    store.put(f"catalog/{OTHER_VERSION}/manifest.json", json.dumps(manifest_document([exterior()])).encode())
    with pytest.raises(CatalogManifestError):
        service_for(store).manifest()


def test_a_bucket_without_current_json_is_an_empty_catalog() -> None:
    service = service_for(FakeCatalogStore())
    assert service.has_template("exterior-study") is False
    assert service.find_model("exterior-study", {}) is None


def test_a_missing_manifest_object_is_an_error() -> None:
    store = FakeCatalogStore()
    store.put(POINTER_PATH, json.dumps(pointer_document()).encode())
    with pytest.raises(CatalogObjectNotFoundError):
        service_for(store).manifest()


def test_an_outage_serves_the_cached_manifest_but_fails_without_one() -> None:
    store, clock = FakeCatalogStore(), Clock()
    publish(store, [exterior()])
    service = service_for(store, clock)
    assert service.has_template("exterior-study")

    store.fail(POINTER_PATH, CatalogUnavailableError())
    clock.now += timedelta(seconds=61)
    assert service.has_template("exterior-study")  # stale but available

    fresh = service_for(store)
    with pytest.raises(CatalogUnavailableError):
        fresh.manifest()


def test_fetch_returns_verified_bytes_and_rejects_a_wrong_sha256_or_size() -> None:
    store, model = FakeCatalogStore(), exterior()
    publish(store, [model])
    service = service_for(store)
    entry = service.find_model("exterior-study", model.parameters)
    assert entry is not None
    assert service.fetch_verified(entry.pdf.path, entry.pdf.size_bytes, entry.pdf.sha256) == model.pdf

    with pytest.raises(CatalogIntegrityError):
        service.fetch_verified(entry.pdf.path, entry.pdf.size_bytes, sha256(b"other"))
    with pytest.raises(CatalogIntegrityError):
        service.fetch_verified(entry.pdf.path, entry.pdf.size_bytes + 1, entry.pdf.sha256)
    store.put(entry.pdf.path, pdf_bytes("tampered"))  # same location, other bytes
    with pytest.raises(CatalogIntegrityError):
        service.fetch_verified(entry.pdf.path, entry.pdf.size_bytes, entry.pdf.sha256)


def test_fetching_an_absent_object_raises_not_found() -> None:
    store = FakeCatalogStore()
    publish(store, [exterior()])
    with pytest.raises(CatalogObjectNotFoundError):
        service_for(store).fetch_verified("catalog/missing.pdf", 10, sha256(b"x"))


def test_presign_returns_links_for_the_glb_and_the_poster_with_the_expiry() -> None:
    store, clock, model = FakeCatalogStore(), Clock(), exterior()
    publish(store, [model])
    service = service_for(store, clock)
    entry = service.find_model("exterior-study", model.parameters)
    assert entry is not None
    links = service.presign(entry)
    assert links.poster_url is not None
    assert "combo-a.glb" in links.glb_url and "combo-a.jpg" in links.poster_url
    assert links.expires_at == NOW + timedelta(seconds=900)


# ------------------------------------------------------------------------------ path prefix (hostile)
def _doc_with_path(path: str, field: str = "pdf") -> bytes:
    document = manifest_document([exterior()])
    document["models"][0][field]["path"] = path
    return json.dumps(document).encode()


GOOD = f"catalog/{VERSION}/muebles_exterior/"


@pytest.mark.parametrize(
    "path",
    [
        "catalog/current.json",
        f"catalog/{OTHER_VERSION}/muebles_exterior/combo-a.pdf",  # another version
        f"catalog/{VERSION}/otro_grupo/combo-a.pdf",  # another group
        f"catalog/{VERSION}/combo-a.pdf",  # no group
        f"catalog/{VERSION}/muebles_exterior/../combo-a.pdf",
        f"catalog/{VERSION}/muebles_exterior/../../{OTHER_VERSION}/muebles_exterior/combo-a.pdf",
        f"{GOOD}sub/combo-a.pdf",  # nested
        f"{GOOD}/combo-a.pdf",  # empty segment
        f"{GOOD}",  # no file name
        f"{GOOD}..",
        f"{GOOD}.",
        f"{GOOD}a..pdf",
        f"{GOOD}.hidden",
        f"catalog//{VERSION}/muebles_exterior/combo-a.pdf",
        f"/catalog/{VERSION}/muebles_exterior/combo-a.pdf",
        f"catalog/{VERSION}/muebles_exterior/combo a.pdf",
        f"catalog/{VERSION}/muebles_exterior/combo%2e%2e.pdf",
        f"catalog/{VERSION}/muebles_exterior\\combo-a.pdf",
        f"catalog/{VERSION}/muebles_exterior/combo-a.pdf\n",
        f"s3://other/{GOOD}combo-a.pdf",
        f"catalog/{VERSION[:-1]}/muebles_exterior/combo-a.pdf",
    ],
)
@pytest.mark.parametrize("field", ["pdf", "glb", "poster"])
def test_a_path_outside_the_group_prefix_is_refused(path: str, field: str) -> None:
    with pytest.raises(CatalogManifestError):
        parse_manifest(_doc_with_path(path, field))


def test_a_group_with_path_characters_is_refused() -> None:
    document = manifest_document([exterior()])
    document["models"][0]["group"] = "a/../b"
    with pytest.raises(CatalogManifestError):
        parse_manifest(json.dumps(document).encode())


@pytest.mark.parametrize(
    "manifest_path",
    [
        "catalog/current.json",
        f"catalog/{OTHER_VERSION}/manifest.json",
        f"catalog/{VERSION}/../{VERSION}/manifest.json",
        f"catalog/{VERSION}/other.json",
        f"catalog/{VERSION}/manifest.json/",
        f"catalog/{VERSION}//manifest.json",
        "catalog/../secret.json",
    ],
)
def test_the_pointer_must_name_exactly_its_own_manifest(manifest_path: str) -> None:
    document = {**pointer_document(), "manifest": manifest_path}
    with pytest.raises(CatalogManifestError):
        parse_pointer(json.dumps(document).encode())
