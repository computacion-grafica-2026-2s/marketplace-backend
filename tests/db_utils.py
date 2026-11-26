"""Helpers for tests that need real PostgreSQL databases (created and dropped per session)."""

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

REPO_ROOT = Path(__file__).resolve().parent.parent
REFERENCE_SCHEMA = REPO_ROOT / "tests" / "reference" / "schema.sql"

ADMIN_URL_ENV = "TEST_DATABASE_URL"


def admin_url() -> URL:
    value = os.environ.get(ADMIN_URL_ENV)
    if not value:
        raise RuntimeError(
            f"{ADMIN_URL_ENV} is not set. Point it at a throwaway PostgreSQL 16 server, for example "
            "postgresql+psycopg://postgres:pw@127.0.0.1:55433/postgres (see README, Tests)."
        )
    return make_url(value)


def create_database(prefix: str, template: URL | None = None) -> URL:
    """A new database, optionally cloned from ``template`` (which must have no open connections)."""
    name = f"{prefix}_{uuid.uuid4().hex[:10]}"
    engine = create_engine(admin_url(), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        suffix = f' TEMPLATE "{template.database}"' if template is not None else ""
        conn.execute(text(f'CREATE DATABASE "{name}"{suffix}'))
    engine.dispose()
    return admin_url().set(database=name)


def drop_database(url: URL) -> None:
    engine = create_engine(admin_url(), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
    engine.dispose()


@contextmanager
def temporary_database(prefix: str, template: URL | None = None) -> Iterator[URL]:
    url = create_database(prefix, template)
    try:
        yield url
    finally:
        drop_database(url)


def render(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def alembic_config() -> Config:
    return Config(str(REPO_ROOT / "alembic.ini"))


@contextmanager
def database_url_env(url: URL) -> Iterator[None]:
    """Alembic's env.py reads DATABASE_URL. Set it for the duration of a command."""
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = render(url)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


def alembic_upgrade(url: URL, revision: str = "head") -> None:
    with database_url_env(url):
        command.upgrade(alembic_config(), revision)


def alembic_downgrade(url: URL, revision: str = "base") -> None:
    with database_url_env(url):
        command.downgrade(alembic_config(), revision)


def alembic_check(url: URL) -> None:
    """Raises ``CommandError`` when the models and the migrated database differ."""
    with database_url_env(url):
        command.check(alembic_config())


def apply_reference_schema(url: URL) -> None:
    """Apply the reference docs/phase1/schema.sql (a copy lives in tests/reference)."""
    sql = REFERENCE_SCHEMA.read_text(encoding="utf-8")
    raw = url.render_as_string(hide_password=False).replace("postgresql+psycopg://", "postgresql://")
    import psycopg

    with psycopg.connect(raw, autocommit=True) as conn:
        conn.execute(sql)
