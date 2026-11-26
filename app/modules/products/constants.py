"""Parameter type names and number formatting shared by the products and configuration modules.

This module has no dependencies. It lives in ``products`` because ``configuration`` depends on
``products`` (and not the other way round), see docs/phase3/01-backend-architecture.md.
"""

from decimal import Decimal

# Values of product_parameters.data_type.
DATA_NUMBER = "NUMBER"
DATA_INTEGER = "INTEGER"
DATA_ENUM = "ENUM"
DATA_BOOLEAN = "BOOLEAN"


def canonical_decimal(value: Decimal) -> str:
    """Plain-notation text without exponent or trailing zeros (``Decimal('1.20E+3')`` gives ``'1200'``)."""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")
