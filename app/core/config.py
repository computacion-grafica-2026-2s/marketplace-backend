"""Application settings, loaded from environment variables (and an optional ``.env`` file).

Every variable listed in ``env-examples/backend.env.example`` of the platform repository is
declared here. Variables without a default are required: a missing one stops startup with a
message that names the variable (never its value).
"""

import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    AnyHttpUrl,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

TEMPLATE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
TEMP_PDF_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*/")
BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
PLACEHOLDER_SECRET = "replace_me"
MIN_PRODUCTION_SECRET_LENGTH = 32
MIN_PROXY_SECRET_LENGTH = 16
WEEKDAY_CODES = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
# Brevo: an attachment of a transactional email must be smaller than 4 MB. Kept below it on purpose.
BREVO_MAX_ATTACHMENT_BYTES = 3_500_000


class SettingsError(RuntimeError):
    """Raised when the environment does not contain a valid configuration."""


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Application
    APP_ENV: Literal["development", "test", "staging", "production"]
    APP_SECRET_KEY: SecretStr = Field(min_length=1)
    APP_BASE_URL: AnyHttpUrl
    # Empty (the default): no cross-origin access. Not needed when the frontend proxies the API (same origin).
    CORS_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Database
    DATABASE_URL: SecretStr = Field(min_length=1)

    # Email (behind the EmailSender interface). "smtp" needs EMAIL_HOST and EMAIL_PORT; "brevo" sends
    # over the Brevo HTTPS API and needs EMAIL_API_KEY.
    EMAIL_PROVIDER: Literal["smtp", "brevo"] = "smtp"
    EMAIL_HOST: str | None = None
    EMAIL_PORT: int | None = Field(default=None, gt=0, le=65535)
    EMAIL_USERNAME: str | None = None
    EMAIL_PASSWORD: SecretStr | None = None
    # "Display name <address>" or a bare address. With Brevo the address must be a verified sender.
    EMAIL_FROM: str = Field(min_length=3)
    EMAIL_USE_STARTTLS: bool = False
    EMAIL_API_KEY: SecretStr | None = None
    EMAIL_API_BASE_URL: AnyHttpUrl = AnyHttpUrl("https://api.brevo.com/v3")
    EMAIL_MAX_ATTACHMENT_BYTES: int = Field(default=10_485_760, gt=0)
    # Connect and read timeout of one SMTP conversation, in seconds.
    EMAIL_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=600)
    # Lifetime of the signed download link used when the PDF is too large to attach.
    DOWNLOAD_LINK_TTL_MINUTES: int = Field(default=60, gt=0, le=10080)
    # Public origin of THIS API, used in download links. Empty: the links use APP_BASE_URL (the frontend
    # origin), which then must forward /api/ to the backend.
    API_PUBLIC_URL: AnyHttpUrl | None = None

    # CAD coordination
    CAD_WORKER_ENABLED: bool = True
    CAD_TEMP_DIRECTORY: Path = Path("/var/lib/marketplace/tmp")
    CAD_PDF_RETENTION_HOURS: int = Field(default=24, gt=0)
    CAD_WORKER_API_KEY: SecretStr = Field(min_length=1)
    CAD_CONTRACT_VERSION: str = Field(default="1.0", pattern=r"^[0-9]+\.[0-9]+$")
    CAD_JOB_LOCK_TIMEOUT_SECONDS: int = Field(default=1800, gt=0)
    CAD_MAX_PDF_BYTES: int = Field(default=10_485_760, gt=0)
    # Internal API for CAD workers (/api/v1/internal/cad). False hides the routes (404).
    INTERNAL_API_ENABLED: bool = True

    # 3D model catalog (CONTRATO_CATALOGO_3D.md). Off by default. With CATALOG_ENABLED=true the S3_* values
    # are required (the check below names the variable, never the value). Read-only use at runtime.
    CATALOG_ENABLED: bool = False
    S3_ENDPOINT: AnyHttpUrl | None = None
    S3_BUCKET: str | None = None
    S3_ACCESS_KEY_ID: SecretStr | None = None
    S3_SECRET_ACCESS_KEY: SecretStr | None = None
    S3_REGION: str | None = None
    # auto: botocore decides (virtual-hosted for AWS hostnames, path for other endpoints).
    # virtual: bucket in the hostname (Railway documents this style).
    # path: bucket in the URL path (older buckets may need it).
    S3_ADDRESSING_STYLE: Literal["auto", "virtual", "path"] = "auto"
    # On-demand 3D model generation (CONTRATO_CATALOGO_3D.md, free measurements). When a configuration is not
    # a pre-generated combination the backend asks the cad-worker on-demand HTTP service to build the GLB to
    # the exact size, caches it in S3 (catalog/ondemand/<group>/<key>.glb) and presigns it. Off by default,
    # so without it the endpoint keeps the 404 MODEL_NOT_AVAILABLE behaviour. With it on, CAD_ONDEMAND_URL
    # and CAD_ONDEMAND_API_KEY are required (the check names the variable, never its value). It reuses the
    # catalog S3 bucket, so CATALOG_ENABLED (and the S3_* values) must also be on.
    CAD_ONDEMAND_ENABLED: bool = False
    CAD_ONDEMAND_URL: AnyHttpUrl | None = None
    CAD_ONDEMAND_API_KEY: SecretStr | None = None
    # Connect and read timeout of one on-demand build request, in seconds. A cache miss builds synchronously,
    # so this is generous; a timeout surfaces as MODEL_SERVICE_UNAVAILABLE (503), never a 500.
    CAD_ONDEMAND_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=600)

    # Comma-separated template ids (for example music-box,exterior-study,interior-study) whose quotations must
    # use a model of the catalog: without a published catalog they fail with CATALOG_NOT_PUBLISHED and without
    # the combination with MODEL_NOT_FOUND, never with the CAD worker. Empty (default): nothing is required.
    CATALOG_REQUIRED_TEMPLATES: Annotated[list[str], NoDecode] = []
    # How long a parsed manifest is reused before catalog/current.json is read again.
    CATALOG_MANIFEST_TTL_SECONDS: int = Field(default=60, gt=0)
    # Lifetime of the presigned GLB and poster URLs.
    CATALOG_URL_TTL_SECONDS: int = Field(default=900, gt=0, le=604800)

    # Where the temporary quotation PDFs wait for the email and the signed download.
    # directory (default): CAD_TEMP_DIRECTORY, which the backend and both workers must share.
    # s3: a prefix of the private bucket, so the three processes need no shared disk. Needs all five S3_*
    # values (the bucket of the catalog, unless TEMP_PDF_S3_BUCKET names another one).
    TEMP_PDF_STORE: Literal["directory", "s3"] = "directory"
    TEMP_PDF_S3_PREFIX: str = "tmp/"
    TEMP_PDF_S3_BUCKET: str | None = None

    # Business defaults (docs/00-assumptions.md)
    QUOTATION_VALIDITY_DAYS: int = Field(default=7, gt=0)
    DEFAULT_CURRENCY: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    WORKING_DAYS: Annotated[list[str], NoDecode] = ["MON", "TUE", "WED", "THU", "FRI"]
    CONFIRMATION_SHORTFALL_POLICY: Literal["REJECT"] = "REJECT"
    CONFIRMATION_REQUIRES_REVIEW: bool = False
    # GET and POST /confirmations/{token} share this limit per client IP (in-process, single process only).
    CONFIRMATION_RATE_LIMIT_PER_MINUTE: int = Field(default=20, gt=0)
    # POST /products/{id}/model (public, signs URLs) per client IP per minute (in-process, one process).
    MODEL_RATE_LIMIT_PER_MINUTE: int = Field(default=60, gt=0)
    # POST /quotations per authenticated user per hour (in-process, single process only). 0 disables it.
    QUOTATION_RATE_LIMIT_PER_HOUR: int = Field(default=10, ge=0)
    # Trusted reverse proxy (the frontend). Empty (default): the client IP is the TCP peer and
    # X-Forwarded-For is ignored. Set: a request with a matching X-Proxy-Secret header takes its client IP
    # from X-Forwarded-For.
    TRUSTED_PROXY_SECRET: SecretStr | None = None
    # Background workers (docs/phase3/04-reliability-and-security-policy.md)
    WORKER_POLL_INTERVAL_SECONDS: float = Field(default=2.0, gt=0, le=3600)
    JOB_LOCK_TIMEOUT_SECONDS: int = Field(default=600, gt=0)

    # Development only: create an admin on seed
    SEED_ADMIN_EMAIL: str | None = None
    SEED_ADMIN_PASSWORD: SecretStr | None = None

    @field_validator("CORS_ALLOWED_ORIGINS", "WORKING_DAYS", "CATALOG_REQUIRED_TEMPLATES", mode="before")
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator(
        "EMAIL_HOST",
        "EMAIL_PORT",
        "EMAIL_USERNAME",
        "SEED_ADMIN_EMAIL",
        "API_PUBLIC_URL",
        "CAD_ONDEMAND_URL",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("S3_ENDPOINT", "S3_BUCKET", "S3_REGION", "TEMP_PDF_S3_BUCKET", mode="before")
    @classmethod
    def _empty_s3_to_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator(
        "EMAIL_PASSWORD",
        "EMAIL_API_KEY",
        "SEED_ADMIN_PASSWORD",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
        "TRUSTED_PROXY_SECRET",
        "CAD_ONDEMAND_API_KEY",
        mode="before",
    )
    @classmethod
    def _empty_secret_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("APP_SECRET_KEY", "CAD_WORKER_API_KEY")
    @classmethod
    def _production_secrets_are_strong(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        """In production a secret may not be the placeholder and needs at least 32 characters."""
        if info.data.get("APP_ENV") == "production":
            secret = value.get_secret_value()
            if secret.strip().lower() == PLACEHOLDER_SECRET:
                raise ValueError("must not be the placeholder value in production")
            if len(secret) < MIN_PRODUCTION_SECRET_LENGTH:
                raise ValueError(
                    f"must have at least {MIN_PRODUCTION_SECRET_LENGTH} characters in production"
                )
        return value

    @field_validator("TRUSTED_PROXY_SECRET")
    @classmethod
    def _trusted_proxy_secret_is_strong(
        cls, value: SecretStr | None, info: ValidationInfo
    ) -> SecretStr | None:
        """When set: at least 16 characters; in production at least 32 and not the placeholder."""
        if value is None:
            return None
        secret = value.get_secret_value()
        production = info.data.get("APP_ENV") == "production"
        if production and secret.strip().lower() == PLACEHOLDER_SECRET:
            raise ValueError("must not be the placeholder value in production")
        minimum = MIN_PRODUCTION_SECRET_LENGTH if production else MIN_PROXY_SECRET_LENGTH
        if len(secret) < minimum:
            raise ValueError(
                f"must have at least {minimum} characters{' in production' if production else ''}"
            )
        return value

    @field_validator("DATABASE_URL")
    @classmethod
    def _database_url_is_postgres_psycopg(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("must start with 'postgresql+psycopg://' (PostgreSQL via psycopg 3)")
        return value

    @field_validator("CATALOG_REQUIRED_TEMPLATES")
    @classmethod
    def _required_templates_valid(cls, value: list[str]) -> list[str]:
        invalid = [name for name in value if not TEMPLATE_NAME.fullmatch(name)]
        if invalid:
            raise ValueError(
                f"invalid template name(s) {invalid}; expected lowercase letters, digits, '-' or '_'"
            )
        return list(dict.fromkeys(value))

    @field_validator("TEMP_PDF_S3_PREFIX")
    @classmethod
    def _temp_pdf_prefix_valid(cls, value: str) -> str:
        """A prefix that ends with ``/``, stays out of ``catalog/`` and cannot climb out of itself."""
        if not TEMP_PDF_PREFIX.fullmatch(value) or ".." in value.split("/"):
            raise ValueError(
                "must be a key prefix such as 'tmp/' (letters, digits, '.', '_', '-', '/'; ends with '/')"
            )
        if value.startswith("catalog/"):
            raise ValueError("must not be inside 'catalog/' (that prefix belongs to the model catalog)")
        return value

    @field_validator("TEMP_PDF_S3_BUCKET")
    @classmethod
    def _temp_pdf_bucket_valid(cls, value: str | None) -> str | None:
        if value is not None and not BUCKET_NAME.fullmatch(value):
            raise ValueError("is not a valid bucket name (3 to 63 lowercase letters, digits, '.' or '-')")
        return value

    @field_validator("WORKING_DAYS")
    @classmethod
    def _working_days_valid(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("must contain at least one weekday")
        unknown = [day for day in value if day not in WEEKDAY_CODES]
        if unknown:
            raise ValueError(f"unknown weekday code(s) {unknown}; expected a subset of {WEEKDAY_CODES}")
        return value

    @model_validator(mode="after")
    def _email_provider_settings(self) -> "Settings":
        """Each provider needs its own values; the message names them, never their values."""
        if self.EMAIL_PROVIDER == "smtp":
            missing = [
                name
                for name, value in (("EMAIL_HOST", self.EMAIL_HOST), ("EMAIL_PORT", self.EMAIL_PORT))
                if value is None
            ]
            if missing:
                raise ValueError(f"{' and '.join(missing)} must be set when EMAIL_PROVIDER is smtp")
        elif self.EMAIL_API_KEY is None or not self.EMAIL_API_KEY.get_secret_value().strip():
            raise ValueError(f"EMAIL_API_KEY must be set when EMAIL_PROVIDER is {self.EMAIL_PROVIDER}")
        return self

    @model_validator(mode="after")
    def _catalog_settings(self) -> "Settings":
        """With the catalog on every S3 value is needed. The message names the variables, never values."""
        if not self.CATALOG_ENABLED:
            if self.CATALOG_REQUIRED_TEMPLATES:
                raise ValueError("CATALOG_REQUIRED_TEMPLATES needs CATALOG_ENABLED to be true")
            return self
        values: tuple[tuple[str, object], ...] = (
            ("S3_ENDPOINT", self.S3_ENDPOINT),
            ("S3_BUCKET", self.S3_BUCKET),
            ("S3_ACCESS_KEY_ID", self.S3_ACCESS_KEY_ID),
            ("S3_SECRET_ACCESS_KEY", self.S3_SECRET_ACCESS_KEY),
            ("S3_REGION", self.S3_REGION),
        )
        missing = [name for name, value in values if value is None]
        if missing:
            raise ValueError(f"{', '.join(missing)} must be set when CATALOG_ENABLED is true")
        return self

    @model_validator(mode="after")
    def _ondemand_settings(self) -> "Settings":
        """On-demand needs its URL and key, and the catalog bucket it caches into. Names only, no values."""
        if not self.CAD_ONDEMAND_ENABLED:
            return self
        if not self.CATALOG_ENABLED:
            raise ValueError("CAD_ONDEMAND_ENABLED needs CATALOG_ENABLED to be true (it caches into S3)")
        values: tuple[tuple[str, object], ...] = (
            ("CAD_ONDEMAND_URL", self.CAD_ONDEMAND_URL),
            ("CAD_ONDEMAND_API_KEY", self.CAD_ONDEMAND_API_KEY),
        )
        missing = [name for name, value in values if value is None]
        if missing:
            raise ValueError(f"{', '.join(missing)} must be set when CAD_ONDEMAND_ENABLED is true")
        return self

    @model_validator(mode="after")
    def _temp_pdf_store_settings(self) -> "Settings":
        """With ``s3`` every S3 value is needed. The message names the variables, never values."""
        if self.TEMP_PDF_STORE != "s3":
            return self
        values: tuple[tuple[str, object], ...] = (
            ("S3_ENDPOINT", self.S3_ENDPOINT),
            ("S3_BUCKET", self.S3_BUCKET),
            ("S3_ACCESS_KEY_ID", self.S3_ACCESS_KEY_ID),
            ("S3_SECRET_ACCESS_KEY", self.S3_SECRET_ACCESS_KEY),
            ("S3_REGION", self.S3_REGION),
        )
        missing = [name for name, value in values if value is None]
        if missing:
            raise ValueError(f"{', '.join(missing)} must be set when TEMP_PDF_STORE is s3")
        return self

    @property
    def temp_pdf_s3_bucket(self) -> str:
        """The bucket of the temporary PDFs: ``TEMP_PDF_S3_BUCKET`` when set, otherwise ``S3_BUCKET``."""
        bucket = self.TEMP_PDF_S3_BUCKET or self.S3_BUCKET
        if bucket is None:
            raise ValueError("S3_BUCKET is not set")
        return bucket

    @property
    def database_url(self) -> str:
        return self.DATABASE_URL.get_secret_value()

    @property
    def email_attachment_limit_bytes(self) -> int:
        """Largest PDF that is attached. Above it the email carries a signed download link.

        Brevo rejects a transactional attachment of 4 MB or more with HTTP 400 (a permanent failure), so
        with ``EMAIL_PROVIDER=brevo`` the configured limit is capped at ``BREVO_MAX_ATTACHMENT_BYTES``.
        """
        if self.EMAIL_PROVIDER == "brevo":
            return min(self.EMAIL_MAX_ATTACHMENT_BYTES, BREVO_MAX_ATTACHMENT_BYTES)
        return self.EMAIL_MAX_ATTACHMENT_BYTES


def format_validation_error(exc: ValidationError) -> str:
    """Readable message naming each offending variable. Never includes the supplied values."""
    lines = ["Invalid or missing configuration. Fix the following environment variables:"]
    for err in exc.errors(include_input=False):
        name = ".".join(str(part) for part in err["loc"]) or "(settings)"
        problem = "is required but not set" if err["type"] == "missing" else err["msg"]
        lines.append(f"  - {name}: {problem}")
    lines.append("See .env.example for the full list of variables.")
    return "\n".join(lines)


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        raise SettingsError(format_validation_error(exc)) from None


def load_settings_or_exit() -> Settings:
    """Load settings for process entry points: print the message and exit with status 1."""
    try:
        return get_settings()
    except SettingsError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
