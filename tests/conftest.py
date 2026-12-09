"""Shared fixtures.

Database tests need a PostgreSQL 16 server. Set ``TEST_DATABASE_URL`` to an admin URL
(for example ``postgresql+psycopg://postgres:pw@127.0.0.1:55433/postgres``). Each fixture
creates its own throwaway database and drops it at the end of the session.
"""

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL

from app.core.config import Settings
from tests import db_utils

# Settings used by tests. Never real credentials.
TEST_ENV: dict[str, str] = {
    "APP_ENV": "test",
    "APP_SECRET_KEY": "test-secret-not-for-production-use-only",
    "APP_BASE_URL": "http://localhost:3000",
    "DATABASE_URL": "postgresql+psycopg://user:pw@127.0.0.1:1/none",
    "EMAIL_HOST": "localhost",
    "EMAIL_PORT": "1025",
    "EMAIL_FROM": "quotations@example.invalid",
    "CAD_WORKER_API_KEY": "test-worker-key",
}


@pytest.fixture
def test_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A complete valid environment, applied to ``os.environ``."""
    for key in list(os.environ):
        if (
            key in TEST_ENV
            or key == "CORS_ALLOWED_ORIGINS"
            or key.startswith(("EMAIL_", "CAD_", "SEED_", "S3_", "CATALOG_", "TEMP_PDF_"))
        ):
            monkeypatch.delenv(key, raising=False)
    for key, value in TEST_ENV.items():
        monkeypatch.setenv(key, value)
    return dict(TEST_ENV)


@pytest.fixture
def settings(test_env: dict[str, str]) -> Settings:
    return Settings(_env_file=None)


@pytest.fixture(scope="session")
def migrated_db_url() -> Iterator[URL]:
    """An empty database upgraded with ``alembic upgrade head``."""
    with db_utils.temporary_database("mp_migrated") as url:
        db_utils.alembic_upgrade(url)
        yield url


@pytest.fixture(scope="session")
def migrated_engine(migrated_db_url: URL) -> Iterator[Engine]:
    engine = create_engine(migrated_db_url)
    yield engine
    engine.dispose()
