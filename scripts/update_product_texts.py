"""One-off, idempotent update of the customer-facing texts of the six active products.

Run with ``uv run python -m scripts.update_product_texts --dry-run`` to see the differences, then without
``--dry-run`` to write them. The seed never overwrites ``name`` or ``description`` of an existing product
(PR #25), so a database created before the business wording needs this script.

Only ``name`` and ``description`` change, matched by ``code``. The wanted values are those of
``scripts.seed.CATALOG`` (a single source of truth). A product that does not exist is reported and skipped,
never created. Running it twice changes nothing the second time. The database URL is read from the
environment like the seed does and is never printed.
"""

import argparse
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import load_settings_or_exit
from app.core.database import get_session_factory
from app.modules.products.models import Product
from scripts.seed import CATALOG

logger = logging.getLogger("scripts.update_product_texts")

ACTIVE_CODES = (
    "MUSIC_BOX_3D",
    "EXTERIOR_TABLE_3D",
    "INTERIOR_DESK_3D",
    "DRONE_CHASSIS",
    "DRONE_CHASSIS_LIGHT",
    "DRONE_CHASSIS_HEAVY",
)


@dataclass(frozen=True)
class TextChange:
    code: str
    field: str
    old: str | None
    new: str


def wanted_texts() -> dict[str, dict[str, str]]:
    by_code = {spec.code: spec for spec in CATALOG}
    return {
        code: {"name": by_code[code].name, "description": by_code[code].description} for code in ACTIVE_CODES
    }


def update_product_texts(session: Session, *, dry_run: bool) -> tuple[list[TextChange], list[str]]:
    """Returns the changes (applied unless ``dry_run``) and the codes that were not found.

    The caller commits. With ``dry_run`` nothing is modified in the session.
    """
    changes: list[TextChange] = []
    missing: list[str] = []
    for code, texts in wanted_texts().items():
        product = session.scalar(select(Product).where(Product.code == code))
        if product is None:
            missing.append(code)
            continue
        for field, new in texts.items():
            old = getattr(product, field)
            if old == new:
                continue
            changes.append(TextChange(code, field, old, new))
            if not dry_run:
                setattr(product, field, new)
    if not dry_run:
        session.flush()
    return changes, missing


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Updates name and description of the six active products.")
    parser.add_argument(
        "--dry-run", action="store_true", help="show the differences without writing anything"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    load_settings_or_exit()
    with get_session_factory()() as session:
        changes, missing = update_product_texts(session, dry_run=args.dry_run)
        for change in changes:
            print(f"[{change.code}] {change.field}:")
            print(f"  antes:   {change.old!r}")
            print(f"  despues: {change.new!r}")
        for code in missing:
            print(f"[{code}] no existe en la base: se omite")
        if args.dry_run:
            session.rollback()
            print(f"Simulacro: {len(changes)} cambio(s) pendientes, no se escribió nada.")
        else:
            session.commit()
            print(f"Listo: {len(changes)} cambio(s) aplicados.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
