"""Update of the business texts of the active products: only name and description, idempotent, dry run."""

import os
import subprocess
import sys
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.modules.products.models import Product
from scripts import seed, update_product_texts
from tests import db_utils

OLD_TEXT = "Chasis de dron ligero para carreras. PLACEHOLDER data, not a real product."


@pytest.fixture
def seeded_db() -> Iterator[URL]:
    with db_utils.temporary_database("mp_texts") as url:
        db_utils.alembic_upgrade(url)
        engine = create_engine(url)
        with Session(engine) as session:
            seed.seed_reference_data(session)
            session.commit()
        engine.dispose()
        yield url


def _make_old(url: URL) -> None:
    """Leaves the products as production has them: old texts, another category, one custom name."""
    engine = create_engine(url)
    with Session(engine) as session:
        for product in session.scalars(select(Product)):
            product.description = OLD_TEXT
        light = session.scalars(select(Product).where(Product.code == "DRONE_CHASSIS_LIGHT")).one()
        light.name = "Nombre viejo"
        light.category = "OTRA_CATEGORIA"
        light.is_active = False
        session.commit()
    engine.dispose()


def test_updates_only_name_and_description(seeded_db: URL) -> None:
    _make_old(seeded_db)
    engine = create_engine(seeded_db)
    with Session(engine) as session:
        changes, missing = update_product_texts.update_product_texts(session, dry_run=False)
        session.commit()
        assert missing == []
        assert {c.field for c in changes} == {"name", "description"}
        wanted = update_product_texts.wanted_texts()
        for product in session.scalars(select(Product)):
            assert product.name == wanted[product.code]["name"]
            assert product.description == wanted[product.code]["description"]
            assert "PLACEHOLDER" not in (product.description or "")
        light = session.scalars(select(Product).where(Product.code == "DRONE_CHASSIS_LIGHT")).one()
        assert (light.category, light.is_active) == ("OTRA_CATEGORIA", False)
    engine.dispose()


def test_is_idempotent(seeded_db: URL) -> None:
    _make_old(seeded_db)
    engine = create_engine(seeded_db)
    with Session(engine) as session:
        first, _ = update_product_texts.update_product_texts(session, dry_run=False)
        session.commit()
        second, _ = update_product_texts.update_product_texts(session, dry_run=False)
        assert len(first) > 0
        assert second == []
    engine.dispose()


def test_dry_run_reports_without_writing(seeded_db: URL) -> None:
    _make_old(seeded_db)
    engine = create_engine(seeded_db)
    with Session(engine) as session:
        changes, _ = update_product_texts.update_product_texts(session, dry_run=True)
        session.commit()
        assert len(changes) > 0
    with Session(engine) as session:
        assert all(p.description == OLD_TEXT for p in session.scalars(select(Product)))
    engine.dispose()


def test_missing_product_is_reported_not_created(seeded_db: URL) -> None:
    engine = create_engine(seeded_db)
    with Session(engine) as session:
        session.delete(session.scalars(select(Product).where(Product.code == "MUSIC_BOX_3D")).one())
        session.commit()
        _, missing = update_product_texts.update_product_texts(session, dry_run=False)
        session.commit()
        assert missing == ["MUSIC_BOX_3D"]
        assert session.scalars(select(Product).where(Product.code == "MUSIC_BOX_3D")).first() is None
    engine.dispose()


def test_cli_dry_run_prints_differences_and_no_secret(seeded_db: URL) -> None:
    _make_old(seeded_db)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SEED_", "APP_", "DATABASE_"))}
    env.update(
        {
            "APP_ENV": "test",
            "APP_SECRET_KEY": "test-secret-not-for-production-use-only",
            "APP_BASE_URL": "http://localhost:3000",
            "CORS_ALLOWED_ORIGINS": "http://localhost:3000",
            "DATABASE_URL": db_utils.render(seeded_db),
            "EMAIL_HOST": "localhost",
            "EMAIL_PORT": "1025",
            "EMAIL_FROM": "quotations@example.invalid",
            "CAD_WORKER_API_KEY": "test-worker-key",
        }
    )
    result = subprocess.run(
        [sys.executable, "-m", "scripts.update_product_texts", "--dry-run"],
        cwd=db_utils.REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Simulacro" in result.stdout
    assert "antes:" in result.stdout and "despues:" in result.stdout
    for secret in ("test-secret-not-for-production-use-only", "test-worker-key", db_utils.render(seeded_db)):
        assert secret not in result.stdout + result.stderr
    engine = create_engine(seeded_db)
    with Session(engine) as session:
        assert all(p.description == OLD_TEXT for p in session.scalars(select(Product)))
    engine.dispose()
