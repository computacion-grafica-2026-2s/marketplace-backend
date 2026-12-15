"""Read-only access to the 3D model catalog in the S3 bucket (``CONTRATO_CATALOGO_3D.md``).

Knows no feature module (enforced by import-linter). ``build_catalog_service`` is the one place that turns
settings into a store.
"""

from __future__ import annotations

from app.core.clock import Clock, utc_now
from app.core.config import Settings
from app.infrastructure.catalog.ondemand import HttpOnDemandClient, OnDemandClient
from app.infrastructure.catalog.s3 import S3CatalogStore
from app.infrastructure.catalog.service import CatalogService


def build_ondemand_client(settings: Settings) -> OnDemandClient | None:
    """The on-demand build client, or ``None`` when ``CAD_ONDEMAND_ENABLED`` is false."""
    if not settings.CAD_ONDEMAND_ENABLED:
        return None
    assert settings.CAD_ONDEMAND_URL is not None and settings.CAD_ONDEMAND_API_KEY is not None
    return HttpOnDemandClient(
        base_url=str(settings.CAD_ONDEMAND_URL),
        api_key=settings.CAD_ONDEMAND_API_KEY.get_secret_value(),
        timeout_seconds=settings.CAD_ONDEMAND_TIMEOUT_SECONDS,
    )


def build_catalog_service(settings: Settings, clock: Clock = utc_now) -> CatalogService | None:
    """The service for the configured bucket, or ``None`` when ``CATALOG_ENABLED`` is false."""
    if not settings.CATALOG_ENABLED:
        return None
    assert settings.S3_ENDPOINT is not None and settings.S3_BUCKET is not None
    assert settings.S3_ACCESS_KEY_ID is not None and settings.S3_SECRET_ACCESS_KEY is not None
    assert settings.S3_REGION is not None  # guaranteed by the settings validator
    store = S3CatalogStore(
        endpoint=str(settings.S3_ENDPOINT).rstrip("/"),
        bucket=settings.S3_BUCKET,
        access_key_id=settings.S3_ACCESS_KEY_ID.get_secret_value(),
        secret_access_key=settings.S3_SECRET_ACCESS_KEY.get_secret_value(),
        region=settings.S3_REGION,
        addressing_style=settings.S3_ADDRESSING_STYLE,
    )
    return CatalogService(
        store,
        manifest_ttl_seconds=settings.CATALOG_MANIFEST_TTL_SECONDS,
        url_ttl_seconds=settings.CATALOG_URL_TTL_SECONDS,
        clock=clock,
    )
