"""The Alembic migration must produce the same schema as docs/phase1/schema.sql.

``tests/reference/schema.sql`` is a verbatim copy of the platform repository file. It is applied
to a second empty database and compared with the migrated database. The SQLAlchemy models are
also compared with the reference (``schema.sql`` wins when they disagree).
"""

from collections.abc import Iterator
from typing import Any

import pytest
from alembic.util.exc import CommandError
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL

from app.infrastructure.persistence.registry import Base
from tests import db_utils

EXPECTED_TABLES = 21
EXPECTED_TRIGGERS = 9
EXPECTED_INDEXES = 67

TABLES_SQL = """
    SELECT tablename FROM pg_tables
    WHERE schemaname = 'public' AND tablename <> 'alembic_version'
"""
CONSTRAINTS_SQL = """
    SELECT conrelid::regclass::text, conname, contype::text, pg_get_constraintdef(oid)
    FROM pg_constraint
    WHERE connamespace = 'public'::regnamespace AND conrelid::regclass::text <> 'alembic_version'
"""
INDEXES_SQL = """
    SELECT tablename, indexname, indexdef FROM pg_indexes
    WHERE schemaname = 'public' AND tablename <> 'alembic_version'
"""
TRIGGERS_SQL = """
    SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid)
    FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
    WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace
"""
FUNCTIONS_SQL = """
    SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace
"""
COLUMNS_SQL = """
    SELECT table_name, column_name, data_type, character_maximum_length, numeric_precision,
           numeric_scale, is_nullable, column_default
    FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name <> 'alembic_version'
"""


def fetch(engine: Engine, sql: str) -> set[tuple[Any, ...]]:
    with engine.connect() as conn:
        return {tuple(row) for row in conn.execute(text(sql))}


def names(rows: set[tuple[Any, ...]], *columns: int) -> set[tuple[Any, ...]]:
    return {tuple(row[i] for i in columns) for row in rows}


@pytest.fixture(scope="module")
def reference_engine() -> Iterator[Engine]:
    with db_utils.temporary_database("mp_reference") as url:
        db_utils.apply_reference_schema(url)
        engine = create_engine(url)
        yield engine
        engine.dispose()


@pytest.fixture(scope="module")
def models_engine() -> Iterator[Engine]:
    """A database created from the SQLAlchemy models only (no triggers or functions)."""
    with db_utils.temporary_database("mp_models") as url:
        engine = create_engine(url)
        Base.metadata.create_all(engine)
        yield engine
        engine.dispose()


def test_reference_schema_has_expected_counts(reference_engine: Engine) -> None:
    assert len(fetch(reference_engine, TABLES_SQL)) == EXPECTED_TABLES
    assert len(fetch(reference_engine, TRIGGERS_SQL)) == EXPECTED_TRIGGERS
    assert len(fetch(reference_engine, INDEXES_SQL)) == EXPECTED_INDEXES


def test_migration_creates_21_tables_9_triggers_67_indexes(migrated_engine: Engine) -> None:
    assert len(fetch(migrated_engine, TABLES_SQL)) == EXPECTED_TABLES
    assert len(fetch(migrated_engine, TRIGGERS_SQL)) == EXPECTED_TRIGGERS
    assert len(fetch(migrated_engine, INDEXES_SQL)) == EXPECTED_INDEXES


def test_table_names_match_schema_sql(migrated_engine: Engine, reference_engine: Engine) -> None:
    assert fetch(migrated_engine, TABLES_SQL) == fetch(reference_engine, TABLES_SQL)


def test_constraint_names_and_definitions_match_schema_sql(
    migrated_engine: Engine, reference_engine: Engine
) -> None:
    migrated = fetch(migrated_engine, CONSTRAINTS_SQL)
    reference = fetch(reference_engine, CONSTRAINTS_SQL)
    assert names(migrated, 0, 1, 2) == names(reference, 0, 1, 2)
    assert migrated == reference


def test_index_names_and_definitions_match_schema_sql(
    migrated_engine: Engine, reference_engine: Engine
) -> None:
    migrated = fetch(migrated_engine, INDEXES_SQL)
    reference = fetch(reference_engine, INDEXES_SQL)
    assert names(migrated, 0, 1) == names(reference, 0, 1)
    assert migrated == reference


def test_trigger_names_and_definitions_match_schema_sql(
    migrated_engine: Engine, reference_engine: Engine
) -> None:
    migrated = fetch(migrated_engine, TRIGGERS_SQL)
    reference = fetch(reference_engine, TRIGGERS_SQL)
    assert names(migrated, 0, 1) == names(reference, 0, 1)
    assert migrated == reference


def test_functions_match_schema_sql(migrated_engine: Engine, reference_engine: Engine) -> None:
    migrated = fetch(migrated_engine, FUNCTIONS_SQL)
    assert names(migrated, 0) == {
        ("set_updated_at",),
        ("quotation_snapshot_guard",),
        ("quotation_materials_guard",),
    }
    assert migrated == fetch(reference_engine, FUNCTIONS_SQL)


def test_columns_match_schema_sql(migrated_engine: Engine, reference_engine: Engine) -> None:
    assert fetch(migrated_engine, COLUMNS_SQL) == fetch(reference_engine, COLUMNS_SQL)


def test_models_match_schema_sql_tables_columns_constraints_indexes(
    models_engine: Engine, reference_engine: Engine
) -> None:
    """If the models and schema.sql disagree, schema.sql wins and the models must be fixed."""
    assert fetch(models_engine, TABLES_SQL) == fetch(reference_engine, TABLES_SQL)
    assert fetch(models_engine, CONSTRAINTS_SQL) == fetch(reference_engine, CONSTRAINTS_SQL)
    assert fetch(models_engine, INDEXES_SQL) == fetch(reference_engine, INDEXES_SQL)
    assert fetch(models_engine, COLUMNS_SQL) == fetch(reference_engine, COLUMNS_SQL)


def test_alembic_check_reports_no_drift(migrated_db_url: URL) -> None:
    db_utils.alembic_check(migrated_db_url)


def test_alembic_check_detects_drift() -> None:
    """Guards the check itself: a schema change that is not in a migration must be reported."""
    with db_utils.temporary_database("mp_drift") as url:
        db_utils.alembic_upgrade(url)
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX ix_quotations_status"))
        engine.dispose()
        with pytest.raises(CommandError):
            db_utils.alembic_check(url)


def test_downgrade_then_upgrade_round_trip() -> None:
    with db_utils.temporary_database("mp_roundtrip") as url:
        db_utils.alembic_upgrade(url)
        db_utils.alembic_downgrade(url)
        engine = create_engine(url)
        assert fetch(engine, TABLES_SQL) == set()
        assert fetch(engine, FUNCTIONS_SQL) == set()
        engine.dispose()
        db_utils.alembic_upgrade(url)
        engine = create_engine(url)
        assert len(fetch(engine, TABLES_SQL)) == EXPECTED_TABLES
        engine.dispose()
