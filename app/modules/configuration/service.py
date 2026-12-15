"""Configuration service: loads definitions through the products service and runs the pure domain."""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.core.exceptions import AppError, ErrorDetail, NotFoundError, UnprocessableError
from app.infrastructure.catalog.errors import CatalogError
from app.infrastructure.catalog.manifest import ModelEntry
from app.infrastructure.catalog.ondemand import (
    OnDemandClient,
    OnDemandModelNotAvailableError,
    OnDemandUnavailableError,
)
from app.infrastructure.catalog.service import CatalogService, ModelLinks
from app.modules.configuration import domain
from app.modules.configuration.domain import ParameterDefinition, TemplateInfo, ValidationResult
from app.modules.products import service as products_service
from app.modules.products.models import Product, ProductParameter

logger = logging.getLogger("app.configuration")

# Templates that can be built to a free size on demand (the cad-worker allowlist; the music box stays a
# standard ENUM catalogue product and is never built on demand).
ONDEMAND_TEMPLATES = frozenset({"interior-study", "exterior-study"})


class ModelPart(Protocol):
    name: str
    label: str


@dataclass(frozen=True)
class _Part:
    name: str
    label: str


@dataclass(frozen=True)
class _OnDemandEntry:
    """The subset of a ``ModelEntry`` the API layer consumes (``parts``) for an on-demand model."""

    parts: Sequence[_Part]


def to_definition(row: ProductParameter) -> ParameterDefinition:
    options = tuple(o["value"] for o in row.options) if row.options is not None else None
    return ParameterDefinition(
        name=row.name,
        data_type=row.data_type,
        display_order=row.display_order,
        is_required=row.is_required,
        default_value=row.default_value,
        min_value=row.min_value,
        max_value=row.max_value,
        step_value=row.step_value,
        unit=row.unit,
        options=options,
        inventor_parameter_name=row.inventor_parameter_name,
    )


def template_info(product: Product) -> TemplateInfo:
    return TemplateInfo(
        code=product.code,
        template_id=product.inventor_template_id,
        template_version=product.inventor_template_version,
    )


def definitions_for(session: Session, product_id: uuid.UUID) -> tuple[Product, list[ParameterDefinition]]:
    """Catalog product (404 when not visible) and its parameter definitions."""
    product, rows = products_service.list_parameters(session, product_id)
    return product, [to_definition(r) for r in rows]


def definitions_for_existing(
    session: Session, product_id: uuid.UUID
) -> tuple[Product, list[ParameterDefinition]] | None:
    """Product and definitions for a stored quotation. No catalog visibility check: the product may
    have been deactivated since the quotation was requested. ``None`` when the product is gone."""
    product = products_service.get_product_any(session, product_id)
    if product is None:
        return None
    rows = products_service.list_parameter_rows(session, product_id)
    return product, [to_definition(r) for r in rows]


class ModelNotAvailableError(NotFoundError):
    """No 3D model for this product and configuration, or the catalog is switched off (404)."""

    code = "MODEL_NOT_AVAILABLE"

    def __init__(self) -> None:
        super().__init__("No hay un modelo 3D disponible para esta configuración.")


class ModelServiceUnavailableError(AppError):
    """The catalog could not be read (503). The message never carries provider text."""

    status_code = 503
    code = "MODEL_SERVICE_UNAVAILABLE"

    def __init__(self) -> None:
        super().__init__("El visor 3D no está disponible por ahora. Inténtalo de nuevo en unos minutos.")


class ConfigurationInvalidError(UnprocessableError):
    def __init__(self, details: list[ErrorDetail]) -> None:
        super().__init__("The request is not valid.", details=details)


def model_for_configuration(
    session: Session,
    catalog: CatalogService | None,
    product_id: uuid.UUID,
    configuration: dict[str, Any],
    ondemand: OnDemandClient | None = None,
) -> tuple[_OnDemandEntry | ModelEntry, ModelLinks, str]:
    """Entry of the 3D catalog and presigned links for a product configuration.

    The configuration goes through the same validation and normalization as ``validate-configuration``.
    Also returns the catalog version the links belong to. The GLB is resolved against the CURRENT version on
    every call, while a quotation PDF stays pinned to the version of its calculation, so the two can differ
    after a new publication: the client compares ``catalog_version`` with the one it already shows.

    The fast path is the exact match in the published manifest (``manifest.find``). When there is no match
    and the template can be built on demand (``interior-study`` / ``exterior-study``) and an on-demand client
    is wired, the cad-worker builds the GLB to the exact size, caches it in S3 and the backend presigns it;
    the response is the same shape, just slower on a cache miss.

    Raises ``ModelNotAvailableError`` (404) when the catalog is off, the template is not producible or the
    configuration cannot be built, and ``ModelServiceUnavailableError`` (503) for a transient failure.
    """
    product, definitions = definitions_for(session, product_id)
    result = domain.validate_configuration(definitions, configuration)
    if not result.valid:
        raise ConfigurationInvalidError(
            [
                ErrorDetail(f"body.configuration.{error.parameter}", f"{error.code}: {error.message}")
                for error in result.errors
            ]
        )
    if catalog is None or not product.inventor_template_id:
        raise ModelNotAvailableError()
    template_id = product.inventor_template_id
    parameters = domain.catalog_parameters(result.normalized)
    try:
        manifest = catalog.manifest()  # one manifest: the links and the reported version agree
        entry = manifest.find(template_id, parameters)
        if entry is not None:
            return entry, catalog.presign(entry), manifest.version
    except CatalogError as exc:
        logger.error("catalog model lookup failed", extra={"outcome": exc.code})
        raise ModelServiceUnavailableError() from None
    # No pre-generated combination: try to build it on demand when the template allows it.
    if ondemand is not None and template_id in ONDEMAND_TEMPLATES:
        return _ondemand_model(catalog, ondemand, template_id, parameters, manifest.version)
    raise ModelNotAvailableError()


def _ondemand_model(
    catalog: CatalogService,
    ondemand: OnDemandClient,
    template_id: str,
    parameters: dict[str, str],
    version: str,
) -> tuple[_OnDemandEntry, ModelLinks, str]:
    """Build (or reuse the cached) GLB on demand and presign it. Maps the client errors to 404/503."""
    try:
        model = ondemand.build(template_id, parameters)
    except OnDemandModelNotAvailableError:
        raise ModelNotAvailableError() from None
    except OnDemandUnavailableError as exc:
        logger.error("on-demand model build failed", extra={"outcome": type(exc).__name__})
        raise ModelServiceUnavailableError() from None
    try:
        links = catalog.presign_glb(model.glb_path)
    except CatalogError as exc:
        logger.error("on-demand model presign failed", extra={"outcome": exc.code})
        raise ModelServiceUnavailableError() from None
    entry = _OnDemandEntry(parts=[_Part(name=part.name, label=part.label) for part in model.parts])
    return entry, links, version


def validate_for_product(
    session: Session, product_id: uuid.UUID, configuration: dict[str, Any]
) -> ValidationResult:
    _product, definitions = definitions_for(session, product_id)
    return domain.validate_configuration(definitions, configuration)
