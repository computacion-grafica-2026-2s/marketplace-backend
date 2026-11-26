"""Request and response models for POST /products/{id}/validate-configuration."""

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
