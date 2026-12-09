"""Settings loading and the startup failure when required values are missing."""

import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, SettingsError, format_validation_error, get_settings
from tests.conftest import TEST_ENV

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_valid_environment_loads(settings: Settings) -> None:
    assert settings.APP_ENV == "test"
    assert settings.CORS_ALLOWED_ORIGINS == []
    assert settings.WORKING_DAYS == ["MON", "TUE", "WED", "THU", "FRI"]
    assert settings.QUOTATION_VALIDITY_DAYS == 7
    assert settings.DEFAULT_CURRENCY == "USD"
    assert settings.CONFIRMATION_SHORTFALL_POLICY == "REJECT"
    assert settings.CONFIRMATION_REQUIRES_REVIEW is False
    assert settings.EMAIL_USERNAME is None


def test_env_example_declares_every_setting_and_loads(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    """.env.example must stay in sync with Settings."""
    example = REPO_ROOT / ".env.example"
    declared = {
        line.split("=", 1)[0]
        for line in example.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    }
    assert declared == set(Settings.model_fields)
    for key in test_env:
        monkeypatch.delenv(key)
    loaded = Settings(_env_file=example)
    assert loaded.APP_ENV == "development"


STRONG = "k" * 32


def _production_env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_SECRET_KEY", overrides.get("APP_SECRET_KEY", STRONG))
    monkeypatch.setenv("CAD_WORKER_API_KEY", overrides.get("CAD_WORKER_API_KEY", STRONG))


def test_production_accepts_strong_secrets(monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]) -> None:
    _production_env(monkeypatch)
    assert Settings(_env_file=None).APP_ENV == "production"


@pytest.mark.parametrize("name", ["APP_SECRET_KEY", "CAD_WORKER_API_KEY"])
@pytest.mark.parametrize("value", ["replace_me", "REPLACE_ME", "Replace_Me", "k" * 31, "short"])
def test_production_rejects_placeholder_or_short_secrets(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], name: str, value: str
) -> None:
    _production_env(monkeypatch, **{name: value})
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = format_validation_error(excinfo.value)
    assert name in message
    if len(value) > 11:
        assert value not in message


@pytest.mark.parametrize("env", ["development", "test", "staging"])
def test_placeholder_secrets_are_accepted_outside_production(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], env: str
) -> None:
    monkeypatch.setenv("APP_ENV", env)
    monkeypatch.setenv("APP_SECRET_KEY", "replace_me")
    monkeypatch.setenv("CAD_WORKER_API_KEY", "replace_me")
    assert env == Settings(_env_file=None).APP_ENV


def test_production_with_placeholder_stops_startup(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    _production_env(monkeypatch, APP_SECRET_KEY="replace_me")
    get_settings.cache_clear()
    try:
        with pytest.raises(SettingsError) as excinfo:
            get_settings()
    finally:
        get_settings.cache_clear()
    assert "APP_SECRET_KEY" in str(excinfo.value)
    assert "replace_me" not in str(excinfo.value)


def test_shortfall_policy_accepts_only_reject(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("CONFIRMATION_SHORTFALL_POLICY", "REJECT")
    assert Settings(_env_file=None).CONFIRMATION_SHORTFALL_POLICY == "REJECT"
    for value in ("PARTIAL", "reject", "ALLOW", "x"):
        monkeypatch.setenv("CONFIRMATION_SHORTFALL_POLICY", value)
        with pytest.raises(ValidationError) as excinfo:
            Settings(_env_file=None)
        assert "CONFIRMATION_SHORTFALL_POLICY" in format_validation_error(excinfo.value)


def test_csv_lists_are_split(monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://a.example, http://b.example")
    monkeypatch.setenv("WORKING_DAYS", "MON,WED")
    loaded = Settings(_env_file=None)
    assert loaded.CORS_ALLOWED_ORIGINS == ["http://a.example", "http://b.example"]
    assert loaded.WORKING_DAYS == ["MON", "WED"]


def test_cors_origins_are_optional_and_empty_by_default(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    assert "CORS_ALLOWED_ORIGINS" not in test_env
    assert Settings(_env_file=None).CORS_ALLOWED_ORIGINS == []
    for empty in ("", "  ", " , "):
        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", empty)
        assert Settings(_env_file=None).CORS_ALLOWED_ORIGINS == []


def test_an_empty_cors_list_allows_no_origin(test_env: dict[str, str]) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(Settings(_env_file=None))) as client:
        origin = {"Origin": "http://evil.example"}
        simple = client.get("/api/v1/health", headers=origin)
        assert simple.status_code == 200
        assert "access-control-allow-origin" not in simple.headers
        preflight = client.options(
            "/api/v1/health", headers={**origin, "Access-Control-Request-Method": "GET"}
        )
        assert "access-control-allow-origin" not in preflight.headers


def test_a_configured_origin_still_gets_cors_headers(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000")
    with TestClient(create_app(Settings(_env_file=None))) as client:
        allowed = client.get("/api/v1/health", headers={"Origin": "http://localhost:3000"})
        assert allowed.headers["access-control-allow-origin"] == "http://localhost:3000"
        other = client.get("/api/v1/health", headers={"Origin": "http://evil.example"})
        assert "access-control-allow-origin" not in other.headers


@pytest.mark.parametrize("module", ["app.workers.email_worker", "app.workers.quotation_worker"])
def test_workers_start_without_cors_origins(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], module: str
) -> None:
    """Both workers validate the same settings: with CORS_ALLOWED_ORIGINS unset they get past loading them."""
    import importlib

    class Reached(Exception):
        pass

    def stop(*_args: object, **_kwargs: object) -> None:
        raise Reached

    worker = importlib.import_module(module)
    get_settings.cache_clear()
    monkeypatch.setattr(worker, "configure_logging", stop)
    with pytest.raises(Reached):
        worker.main()
    get_settings.cache_clear()


@pytest.mark.parametrize("name", sorted(set(TEST_ENV)))
def test_each_required_variable_is_enforced(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], name: str
) -> None:
    monkeypatch.delenv(name)
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)
    assert name in format_validation_error(info.value)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DATABASE_URL", "mysql://x"),
        ("APP_ENV", "qa"),
        ("EMAIL_PORT", "0"),
        ("DEFAULT_CURRENCY", "usd"),
        ("WORKING_DAYS", "MON,FUNDAY"),
        ("QUOTATION_VALIDITY_DAYS", "0"),
    ],
)
def test_invalid_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_smtp_is_the_default_email_provider(settings: Settings) -> None:
    assert settings.EMAIL_PROVIDER == "smtp"
    assert settings.EMAIL_API_KEY is None


def test_brevo_needs_an_api_key_and_no_smtp_host(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("EMAIL_PROVIDER", "brevo")
    monkeypatch.delenv("EMAIL_HOST")
    monkeypatch.delenv("EMAIL_PORT")
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)
    assert "EMAIL_API_KEY" in format_validation_error(info.value)

    monkeypatch.setenv("EMAIL_API_KEY", "xkeysib-test-key-never-logged")
    loaded = Settings(_env_file=None)
    assert loaded.EMAIL_PROVIDER == "brevo"
    assert loaded.EMAIL_HOST is None
    assert str(loaded.EMAIL_API_BASE_URL).startswith("https://api.brevo.com/v3")


def test_brevo_api_key_never_appears_in_error_messages(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("EMAIL_PROVIDER", "brevo")
    monkeypatch.setenv("EMAIL_API_KEY", "xkeysib-secret-value-123")
    monkeypatch.setenv("DATABASE_URL", "mysql://x")
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)
    assert "xkeysib-secret-value-123" not in format_validation_error(info.value)


def test_unknown_email_provider_is_rejected(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("EMAIL_PROVIDER", "carrier-pigeon")
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)
    assert "EMAIL_PROVIDER" in format_validation_error(info.value)


def test_error_message_does_not_contain_secret_values(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "mysql://user:supersecretpw@host/db")
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)
    assert "supersecretpw" not in format_validation_error(info.value)


def test_get_settings_raises_settings_error(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("DATABASE_URL")
    get_settings.cache_clear()
    try:
        with pytest.raises(SettingsError, match="DATABASE_URL"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_starting_the_app_without_database_url_fails_with_a_clear_message(
    tmp_path: Path, test_env: dict[str, str]
) -> None:
    env = {k: v for k, v in test_env.items() if k != "DATABASE_URL"}
    code = "from app.main import create_app; create_app()"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,  # no .env file in this directory
        env={**env, "PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 1
    assert "DATABASE_URL: is required but not set" in result.stderr
    assert "Traceback" not in result.stderr


S3_ENV = {
    "S3_ENDPOINT": "https://storage.example.invalid",
    "S3_BUCKET": "bucket-name",
    "S3_ACCESS_KEY_ID": "AKIAEXAMPLEONLY",
    "S3_SECRET_ACCESS_KEY": "secret-example-only",
    "S3_REGION": "us-east-1",
}


def test_the_catalog_is_off_by_default_and_needs_no_s3_values(settings: Settings) -> None:
    assert settings.CATALOG_ENABLED is False
    assert settings.S3_BUCKET is None and settings.S3_SECRET_ACCESS_KEY is None
    assert settings.CATALOG_MANIFEST_TTL_SECONDS == 60
    assert settings.CATALOG_URL_TTL_SECONDS == 900


def test_empty_s3_values_count_as_not_set(monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]) -> None:
    for name in S3_ENV:
        monkeypatch.setenv(name, "")
    assert Settings(_env_file=None).S3_BUCKET is None
    monkeypatch.setenv("CATALOG_ENABLED", "true")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_an_enabled_catalog_with_every_s3_value_loads_and_hides_the_secrets(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("CATALOG_ENABLED", "true")
    for name, value in S3_ENV.items():
        monkeypatch.setenv(name, value)
    loaded = Settings(_env_file=None)
    assert loaded.CATALOG_ENABLED is True
    assert loaded.S3_SECRET_ACCESS_KEY is not None
    assert loaded.S3_SECRET_ACCESS_KEY.get_secret_value() == "secret-example-only"
    assert "secret-example-only" not in repr(loaded) and "AKIAEXAMPLEONLY" not in repr(loaded)


@pytest.mark.parametrize("missing", sorted(S3_ENV))
def test_an_enabled_catalog_names_the_missing_variable_never_a_value(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], missing: str
) -> None:
    monkeypatch.setenv("CATALOG_ENABLED", "true")
    for name, value in S3_ENV.items():
        if name != missing:
            monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    message = format_validation_error(raised.value)
    assert missing in message
    for value in S3_ENV.values():
        assert value not in message


def test_the_catalog_ttl_values_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("CATALOG_URL_TTL_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_required_templates_and_addressing_style_defaults(settings: Settings) -> None:
    assert settings.CATALOG_REQUIRED_TEMPLATES == []
    assert settings.S3_ADDRESSING_STYLE == "auto"


def test_required_templates_are_a_comma_separated_list(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("CATALOG_ENABLED", "true")
    for name, value in S3_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CATALOG_REQUIRED_TEMPLATES", " music-box, exterior-study ,interior-study,music-box,")
    loaded = Settings(_env_file=None)
    assert loaded.CATALOG_REQUIRED_TEMPLATES == ["music-box", "exterior-study", "interior-study"]
    monkeypatch.setenv("CATALOG_REQUIRED_TEMPLATES", "")
    assert Settings(_env_file=None).CATALOG_REQUIRED_TEMPLATES == []


@pytest.mark.parametrize("bad", ["Music Box", "music/box", "music-box;x", "-box", "MUSIC"])
def test_a_required_template_with_an_invalid_name_stops_startup(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], bad: str
) -> None:
    monkeypatch.setenv("CATALOG_ENABLED", "true")
    for name, value in S3_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CATALOG_REQUIRED_TEMPLATES", f"music-box,{bad}")
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    assert "CATALOG_REQUIRED_TEMPLATES" in format_validation_error(raised.value)


def test_required_templates_need_the_catalog_enabled(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("CATALOG_REQUIRED_TEMPLATES", "music-box")
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    assert "CATALOG_ENABLED" in format_validation_error(raised.value)


@pytest.mark.parametrize("style", ["auto", "virtual", "path"])
def test_the_addressing_style_accepts_its_three_values(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], style: str
) -> None:
    monkeypatch.setenv("S3_ADDRESSING_STYLE", style)
    assert style == Settings(_env_file=None).S3_ADDRESSING_STYLE


def test_an_unknown_addressing_style_stops_startup(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("S3_ADDRESSING_STYLE", "dns")
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None)
    assert "S3_ADDRESSING_STYLE" in format_validation_error(raised.value)
