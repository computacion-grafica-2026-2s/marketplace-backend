"""Decimal helpers shared by the API layers: canonical text for responses, typed request numbers."""

from decimal import Decimal
from typing import Annotated

from pydantic import Field


def canonical_decimal(value: Decimal) -> str:
    """Plain-notation text without exponent or trailing zeros (``Decimal('1.20E+3')`` gives ``'1200'``)."""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else canonical_decimal(value)


# Request numbers: decimal strings or JSON numbers, finite. Digits and scale follow the NUMERIC columns.
Quantity = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=4)]
Days = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=8, decimal_places=2)]
