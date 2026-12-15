"""Request and response models for POST /products/{id}/validate-configuration."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class ConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configuration: dict[str, Any]


class ConfigurationErrorResponse(BaseModel):
    parameter: str
    code: str
    message: str


class ConfigurationValidationResponse(BaseModel):
    valid: bool
    # Numbers are canonical decimal strings, ENUM strings, BOOLEAN booleans. Null when invalid.
    normalized_configuration: dict[str, str | bool] | None
    errors: list[ConfigurationErrorResponse]


class ModelPartResponse(BaseModel):
    name: str
    label: str


class ProductModelResponse(BaseModel):
    """Presigned, short-lived links to the 3D model of a configuration (POST /products/{id}/model)."""

    # Catalog version the links belong to. A quotation PDF stays on the version of its calculation, so the
    # client can detect a different (newer) version by comparing this value.
    catalog_version: str
    glb_url: str
    # None for an on-demand model (a free-measurement build): it is a GLB only, with no pre-rendered poster.
    # A pre-generated catalog combination always carries one.
    poster_url: str | None
    expires_at: datetime
    parts: list[ModelPartResponse]
