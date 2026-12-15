"""scripts/catalog_domain.py: the domain of the templates that have 3D models (no database needed)."""

import itertools
import json
import math
import subprocess
import sys

import pytest

from scripts import catalog_domain, seed
from tests import db_utils


def test_combination_counts_match_the_contract() -> None:
    domain = catalog_domain.catalog_domain()
    assert set(domain) == {"music-box", "exterior-study", "interior-study"}
    # combinations counts ENUM values only; the NUMBER measurements (largo/ancho) are continuous.
    assert domain["music-box"]["combinations"] == 15
    assert domain["exterior-study"]["combinations"] == 36
    assert domain["interior-study"]["combinations"] == 6
    assert {t: d["group"] for t, d in domain.items()} == {
        "music-box": "cajas_musicales",
        "exterior-study": "muebles_exterior",
        "interior-study": "muebles_interior",
    }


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
    assert domain["interior-study"]["parameters"] == {
        "cajon": ["sin", "con"],
        "acabado": ["roble", "nogal", "blanco"],
    }


def test_numeric_parameters_are_emitted_with_min_max_step_and_unit() -> None:
    """NUMBER measurements go in a 'numeric' section, matching the cad-worker domain format."""
    domain = catalog_domain.catalog_domain()
    assert domain["music-box"]["numeric"] == {}
    assert domain["interior-study"]["numeric"] == {
        "largo": {"min": 80, "max": 200, "step": 1, "unit": "cm"},
        "ancho": {"min": 40, "max": 100, "step": 1, "unit": "cm"},
    }
    assert domain["exterior-study"]["numeric"] == {
        "largo": {"min": 120, "max": 300, "step": 1, "unit": "cm"},
        "ancho": {"min": 90, "max": 200, "step": 1, "unit": "cm"},
    }
    # Every template entry has exactly these keys (the shape the cad-worker check-domain compares).
    for entry in domain.values():
        assert set(entry) == {"group", "parameters", "numeric", "combinations"}


def test_a_numeric_parameter_without_a_full_range_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A NUMBER/INTEGER parameter needs min, max, step and unit to describe a finite measurement domain."""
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


FIXTURE = db_utils.REPO_ROOT / "tests" / "fixtures" / "catalog_domains.json"


def test_the_fixture_copy_equals_the_seed_domain() -> None:
    """``tests/fixtures/catalog_domains.json`` is the copy that the cad-worker repo also keeps.

    When this fails after a seed change, regenerate it with
    ``uv run python -m scripts.catalog_domain > tests/fixtures/catalog_domains.json`` and copy the file to the
    cad-worker repo (README, "3D catalog domain").
    """
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == catalog_domain.catalog_domain()


def test_the_fixture_is_byte_identical_to_the_script_output() -> None:
    """Same bytes, so the two repositories can compare the files with a plain diff."""
    result = subprocess.run(
        [sys.executable, "-m", "scripts.catalog_domain"],
        cwd=db_utils.REPO_ROOT,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert FIXTURE.read_bytes() == result.stdout


def test_every_combination_of_the_fixture_has_a_distinct_key() -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for template_id, entry in data.items():
        values = list(entry["parameters"].values())
        assert math.prod(len(v) for v in values) == entry["combinations"], template_id
        keys = {"-".join(c) for c in itertools.product(*values)}
        assert len(keys) == entry["combinations"], template_id
