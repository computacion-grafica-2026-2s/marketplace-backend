"""Prints, as JSON, the domain of every template that has 3D models.

Run with ``uv run python -m scripts.catalog_domain``. The output is computed from the seed definitions
(``scripts.seed.CATALOG``), without a database::

    {"<template_id>": {"group": "<group>", "parameters": {"<name>": ["value", ...]},
                       "numeric": {"<name>": {"min": N, "max": N, "step": N, "unit": "cm"}},
                       "combinations": N}}

ENUM parameters go in ``parameters`` (the option values, strings, in the order of the seed). NUMBER and
INTEGER parameters go in ``numeric`` with their ``min``/``max``/``step``/``unit`` (continuous ranges, never
enumerated), or ``{}`` when the template has none. ``combinations`` is the product of the number of ENUM
values only: numbers are continuous and never counted. ``group`` is the bucket group of the models
(CONTRATO_CATALOGO_3D.md, section 2). A copy of this output lives in ``tests/fixtures/catalog_domains.json``,
and the cad-worker repo keeps the same file
(``tools/catalog-builder/tests/fixtures/catalog_domains.json``): see the README, "3D catalog domain", for
the checklist that keeps both copies equal.
"""

import json
import math
import sys
from decimal import Decimal

from scripts.seed import CATALOG, ParamSpec

# Templates whose models are generated per combination, with the group of their models in the bucket
# (CONTRATO_CATALOGO_3D.md sections 2 and 4). ``drone-chassis`` has no models yet.
MODELED_TEMPLATES: dict[str, str] = {
    "music-box": "cajas_musicales",
    "exterior-study": "muebles_exterior",
    "interior-study": "muebles_interior",
}


class DomainError(ValueError):
    pass


def _number(value: Decimal) -> int | float:
    """A JSON number: an int when the value is integral (``1`` not ``1.0``), otherwise a float."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def _numeric_entry(template_id: str, param: ParamSpec) -> dict[str, object]:
    """The ``numeric`` entry (min/max/step/unit) of a NUMBER or INTEGER parameter."""
    missing = [
        name
        for name, value in (
            ("min_value", param.min_value),
            ("max_value", param.max_value),
            ("step_value", param.step_value),
            ("unit", param.unit),
        )
        if value is None
    ]
    if missing:
        raise DomainError(f"{template_id}.{param.name} is missing {', '.join(missing)} for a numeric domain")
    assert param.min_value is not None and param.max_value is not None and param.step_value is not None
    return {
        "min": _number(param.min_value),
        "max": _number(param.max_value),
        "step": _number(param.step_value),
        "unit": param.unit,
    }


def catalog_domain() -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for template_id, group in MODELED_TEMPLATES.items():
        products = [
            spec for spec in CATALOG if spec.template_id == template_id and spec.product_type == "SELLABLE"
        ]
        if len(products) != 1:
            raise DomainError(f"template {template_id} must have exactly one product, found {len(products)}")
        parameters: dict[str, list[str]] = {}
        numeric: dict[str, dict[str, object]] = {}
        for param in products[0].parameters:
            if param.data_type == "ENUM":
                if param.options is None:
                    raise DomainError(f"{template_id}.{param.name} is an ENUM without options")
                parameters[param.name] = [option["value"] for option in param.options]
            elif param.data_type in ("NUMBER", "INTEGER"):
                numeric[param.name] = _numeric_entry(template_id, param)
            else:
                raise DomainError(f"{template_id}.{param.name} has an unsupported data_type for the domain")
        result[template_id] = {
            "group": group,
            "parameters": parameters,
            "numeric": numeric,
            "combinations": math.prod(len(values) for values in parameters.values()),
        }
    # Sort the template ids so this output matches the cad-worker's `list --json` order (which sorts
    # too). Keeping the top-level order identical lets the two committed fixtures be compared byte-for-byte.
    return dict(sorted(result.items()))


def main() -> int:
    json.dump(catalog_domain(), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
