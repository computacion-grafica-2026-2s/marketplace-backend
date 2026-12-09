"""Prints, as JSON, the domain of every template that has 3D models.

Run with ``uv run python -m scripts.catalog_domain``. The output is computed from the seed definitions
(``scripts.seed.CATALOG``), without a database::

    {"<template_id>": {"group": "<group>", "parameters": {"<name>": ["value", ...]}, "combinations": N}}

Values are the ENUM option values (strings) in the order of the seed. ``combinations`` is the product of the
number of values of each parameter. ``group`` is the bucket group of the models (CONTRATO_CATALOGO_3D.md,
section 2). A copy of this output lives in ``tests/fixtures/catalog_domains.json``, and the cad-worker repo
keeps
the same file (``tools/catalog-builder/tests/fixtures/catalog_domains.json``): see the README, "3D catalog
domain", for the checklist that keeps both copies equal.
"""

import json
import math
import sys

from scripts.seed import CATALOG

# Templates whose models are generated per combination, with the group of their models in the bucket
# (CONTRATO_CATALOGO_3D.md sections 2 and 4). ``drone-chassis`` has no models yet.
MODELED_TEMPLATES: dict[str, str] = {
    "music-box": "cajas_musicales",
    "exterior-study": "muebles_exterior",
    "interior-study": "muebles_interior",
}


class DomainError(ValueError):
    pass


def catalog_domain() -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for template_id, group in MODELED_TEMPLATES.items():
        products = [
            spec for spec in CATALOG if spec.template_id == template_id and spec.product_type == "SELLABLE"
        ]
        if len(products) != 1:
            raise DomainError(f"template {template_id} must have exactly one product, found {len(products)}")
        parameters: dict[str, list[str]] = {}
        for param in products[0].parameters:
            if param.data_type != "ENUM" or param.options is None:
                raise DomainError(f"{template_id}.{param.name} is not an ENUM: it has no finite domain")
            parameters[param.name] = [option["value"] for option in param.options]
        result[template_id] = {
            "group": group,
            "parameters": parameters,
            "combinations": math.prod(len(values) for values in parameters.values()),
        }
    return result


def main() -> int:
    json.dump(catalog_domain(), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
