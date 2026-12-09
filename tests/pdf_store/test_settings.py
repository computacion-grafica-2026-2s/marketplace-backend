"""``TEMP_PDF_STORE`` settings: defaults, required S3 values, prefix and bucket checks."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, format_validation_error
from app.infrastructure.pdf_store import build_pdf_store
from app.infrastructure.pdf_store.directory import DirectoryPdfStore
from app.infrastructure.pdf_store.s3 import S3PdfStore
from tests.test_config import S3_ENV


def _set_s3(monkeypatch: pytest.MonkeyPatch, skip: str | None = None) -> None:
    for name, value in S3_ENV.items():
        if name != skip:
            monkeypatch.setenv(name, value)


def test_the_default_is_the_directory_store_and_needs_no_s3_values(settings: Settings) -> None:
    assert settings.TEMP_PDF_STORE == "directory"
    assert settings.TEMP_PDF_S3_PREFIX == "tmp/" and settings.TEMP_PDF_S3_BUCKET is None
    store = build_pdf_store(settings)
    assert isinstance(store, DirectoryPdfStore) and store.directory == Path(settings.CAD_TEMP_DIRECTORY)


def test_s3_with_every_value_builds_the_s3_store_and_hides_the_secrets(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("TEMP_PDF_STORE", "s3")
    _set_s3(monkeypatch)
    loaded = Settings(_env_file=None)
    assert loaded.TEMP_PDF_STORE == "s3" and loaded.CATALOG_ENABLED is False  # independent of the catalog
    assert loaded.temp_pdf_s3_bucket == "bucket-name"
    assert isinstance(build_pdf_store(loaded), S3PdfStore)
    assert "secret-example-only" not in repr(loaded)


@pytest.mark.parametrize("missing", sorted(S3_ENV))
def test_s3_names_the_missing_variable_never_a_value(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], missing: str
) -> None:
    monkeypatch.setenv("TEMP_PDF_STORE", "s3")
    _set_s3(monkeypatch, skip=missing)
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    message = format_validation_error(raised.value)
    assert missing in message and "TEMP_PDF_STORE" in message
    assert not any(value in message for value in S3_ENV.values())


def test_the_directory_store_ignores_the_s3_values(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("TEMP_PDF_S3_PREFIX", "ignored/")
    assert Settings(_env_file=None).TEMP_PDF_STORE == "directory"


def test_an_unknown_store_stops_startup(monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]) -> None:
    monkeypatch.setenv("TEMP_PDF_STORE", "ftp")
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    assert "TEMP_PDF_STORE" in format_validation_error(raised.value)


@pytest.mark.parametrize(
    "bad",
    ["scratchzq", "/scratchzq/", "catalog/zq/", "../zq/", "a/../zq/", "zq//b/", "zq /x/", "", "zq\u00e9/"],
)
def test_a_bad_prefix_stops_startup_and_the_message_never_shows_it(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], bad: str
) -> None:
    monkeypatch.setenv("TEMP_PDF_STORE", "s3")
    _set_s3(monkeypatch)
    monkeypatch.setenv("TEMP_PDF_S3_PREFIX", bad)
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    message = format_validation_error(raised.value)
    assert "TEMP_PDF_S3_PREFIX" in message and (bad == "" or bad not in message)


def test_a_separate_bucket_is_used_for_the_temporary_pdfs_only(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("TEMP_PDF_STORE", "s3")
    _set_s3(monkeypatch)
    monkeypatch.setenv("TEMP_PDF_S3_BUCKET", "scratch-bucket")
    loaded = Settings(_env_file=None)
    assert loaded.temp_pdf_s3_bucket == "scratch-bucket" and loaded.S3_BUCKET == "bucket-name"
    monkeypatch.setenv("TEMP_PDF_S3_BUCKET", "")
    assert Settings(_env_file=None).temp_pdf_s3_bucket == "bucket-name"


@pytest.mark.parametrize("bad", ["UPPERZQ", "zq", "has zq space", "-startzq", "endzq-", "x" * 64])
def test_a_bad_separate_bucket_name_stops_startup(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], bad: str
) -> None:
    monkeypatch.setenv("TEMP_PDF_STORE", "s3")
    _set_s3(monkeypatch)
    monkeypatch.setenv("TEMP_PDF_S3_BUCKET", bad)
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    message = format_validation_error(raised.value)
    assert "TEMP_PDF_S3_BUCKET" in message and bad not in message
