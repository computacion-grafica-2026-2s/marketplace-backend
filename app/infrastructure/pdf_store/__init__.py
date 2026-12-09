"""Temporary PDF storage behind the ``TempPdfStore`` port, chosen by ``TEMP_PDF_STORE``.

Knows no feature module (enforced by import-linter). ``build_pdf_store`` is the one place that turns settings
into a store. Modules import ``app.infrastructure.pdf_store.base`` (the port).
"""

from __future__ import annotations

from app.core.config import Settings
from app.infrastructure.pdf_store.base import TempPdfStore
from app.infrastructure.pdf_store.directory import DirectoryPdfStore
from app.infrastructure.pdf_store.s3 import S3PdfStore


def build_pdf_store(settings: Settings) -> TempPdfStore:
    """The store the settings select: a directory (default) or a prefix of the S3 bucket."""
    if settings.TEMP_PDF_STORE == "directory":
        return DirectoryPdfStore(settings.CAD_TEMP_DIRECTORY)
    assert settings.S3_ENDPOINT is not None and settings.S3_BUCKET is not None
    assert settings.S3_ACCESS_KEY_ID is not None and settings.S3_SECRET_ACCESS_KEY is not None
    assert settings.S3_REGION is not None  # guaranteed by the settings validator
    return S3PdfStore(
        endpoint=str(settings.S3_ENDPOINT).rstrip("/"),
        bucket=settings.temp_pdf_s3_bucket,
        catalog_bucket=settings.S3_BUCKET,
        access_key_id=settings.S3_ACCESS_KEY_ID.get_secret_value(),
        secret_access_key=settings.S3_SECRET_ACCESS_KEY.get_secret_value(),
        region=settings.S3_REGION,
        prefix=settings.TEMP_PDF_S3_PREFIX,
        addressing_style=settings.S3_ADDRESSING_STYLE,
        max_bytes=settings.CAD_MAX_PDF_BYTES,
    )
