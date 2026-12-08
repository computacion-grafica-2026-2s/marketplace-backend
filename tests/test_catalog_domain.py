"""scripts/catalog_domain.py: the domain of the templates that have 3D models (no database needed)."""

import json
import subprocess
import sys

import pytest

from scripts import catalog_domain, seed
from tests import db_utils


def test_combination_counts_match_the_contract() -> None:
    domain = catalog_domain.catalog_domain()
    assert set(domain) == {"music-box", "exterior-study"}
    assert domain["music-box"]["combinations"] == 15
    assert domain["exterior-study"]["combinations"] == 36


def test_parameter_values_are_the_contract_strings() -> None:
    domain = catalog_domain.catalog_domain()
    assert domain["music-box"]["parameters"] == {
        "diseno": ["abanico", "floral", "llamas", "mandala", "rombos"],
        "tamano": ["pequeno", "mediano", "grande"],
    }
    assert domain["exterior-study"]["parameters"] == {
        "forma": ["rectangular", "hexagonal"],
        "capacidad": ["4", "6", "8"],
        "sombrilla": ["ninguna", "abierta", "cerrada"],
        "acabado": ["madera", "acero"],
    }


def test_a_template_with_a_non_enum_parameter_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = [
        spec
        if spec.template_id != "music-box"
        else seed.ProductSpec(
            code=spec.code,
            name=spec.name,
            description=spec.description,
            product_type="SELLABLE",
            category=spec.category,
            template_id="music-box",
            parameters=[
                seed.ParamSpec("width", "Ancho", "NUMBER", "Width", default_value=1, unit="mm"),
            ],
        )
        for spec in seed.CATALOG
    ]
    monkeypatch.setattr(catalog_domain, "CATALOG", broken)
    with pytest.raises(catalog_domain.DomainError):
        catalog_domain.catalog_domain()


def test_cli_prints_the_json() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.catalog_domain"],
        cwd=db_utils.REPO_ROOT,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == catalog_domain.catalog_domain()
