"""Quotation pricing: pure code, ``Decimal`` only, no database and no HTTP.

Structure of docs/phase2/01-requirements-and-pricing.md ("Pricing model"). Every rate comes from
the caller (``pricing_parameters``, ``material_prices``, ``transport_rates``). Nothing is hardcoded.

Lines, in the order they appear in the snapshot::

    MATERIALS      sum of required_quantity x unit_price (required quantity, regardless of stock)
    MANUFACTURING  sum of FABRICATION operation durations x labor_rate_per_day.FABRICATION
    ASSEMBLY       sum of ASSEMBLY operation durations x labor_rate_per_day.ASSEMBLY
    PACKAGING      sum of PACKAGING operation durations x labor_rate_per_day.PACKAGING
    TRANSPORT      transport_rates.price
    OVERHEAD       subtotal x overhead_percent / 100
    MARGIN         subtotal x margin_percent / 100
    TAX            (subtotal + overhead + margin) x tax_percent / 100

``subtotal`` is the sum of the five cost lines above. Overhead and margin are both taken on the
subtotal and added (they do not compound on each other). Tax applies to the result.

    total = round_half_up_2dp(subtotal + overhead + margin + tax)

This order is a PROPOSAL pending business confirmation (A-03). If the business decides otherwise,
only this module changes. Intermediate values keep full precision and rounding happens once, on the
final total. A missing or zero pricing parameter counts as 0 and sets ``pricing_configured`` to
false. A missing material price raises ``MaterialPriceMissingError`` (never treated as zero).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

RULE_VERSION = "pricing-v1-proposal"
ROUNDING_RULE = "HALF_UP to 2 decimals, once, on the final total"
ORDER_OF_APPLICATION = (
    "overhead and margin are each a percentage of the subtotal of all cost lines and are added; "
    "tax is a percentage of subtotal + overhead + margin"
)

LABOR_KEY_PREFIX = "labor_rate_per_day."
KEY_FABRICATION = "labor_rate_per_day.FABRICATION"
KEY_ASSEMBLY = "labor_rate_per_day.ASSEMBLY"
KEY_PACKAGING = "labor_rate_per_day.PACKAGING"
KEY_OVERHEAD = "overhead_percent"
KEY_MARGIN = "margin_percent"
KEY_TAX = "tax_percent"
PRICING_KEYS: tuple[str, ...] = (
    KEY_FABRICATION,
    KEY_ASSEMBLY,
    KEY_PACKAGING,
    KEY_OVERHEAD,
    KEY_MARGIN,
    KEY_TAX,
)

LINE_MATERIALS = "MATERIALS"
LINE_MANUFACTURING = "MANUFACTURING"
LINE_ASSEMBLY = "ASSEMBLY"
LINE_PACKAGING = "PACKAGING"
LINE_TRANSPORT = "TRANSPORT"
LINE_OVERHEAD = "OVERHEAD"
LINE_MARGIN = "MARGIN"
LINE_TAX = "TAX"

LABELS = {
    LINE_MATERIALS: "Materials",
    LINE_MANUFACTURING: "Manufacturing",
    LINE_ASSEMBLY: "Assembly",
    LINE_PACKAGING: "Packaging",
    LINE_TRANSPORT: "Transport",
    LINE_OVERHEAD: "Overhead",
    LINE_MARGIN: "Margin",
    LINE_TAX: "Tax",
}

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_CENT = Decimal("0.01")


class PricingError(Exception):
    """A calculation input is unusable. ``code`` is stable and safe to store as a failure reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class MaterialPriceMissingError(PricingError):
    def __init__(self, material_code: str) -> None:
        super().__init__("MATERIAL_PRICE_MISSING", f"no price for material {material_code}")
        self.material_code = material_code


@dataclass(frozen=True)
class MaterialPriceInput:
    """One required material. ``unit_price`` is ``None`` when no price row applies."""

    material_id: str
    material_code: str
    required_quantity: Decimal
    unit_price: Decimal | None
    price_effective_from: datetime | None = None


@dataclass(frozen=True)
class PricedOperation:
    """An active operation of the schedule (``operation_type`` is the OperationType value)."""

    operation_type: str
    name: str
    duration_days: Decimal | None


@dataclass(frozen=True)
class ParameterValue:
    value: Decimal
    effective_from: datetime | None = None


@dataclass(frozen=True)
class PricingInput:
    currency: str
    materials: Sequence[MaterialPriceInput]
    operations: Sequence[PricedOperation]
    transport_price: Decimal | None
    parameters: Mapping[str, ParameterValue]


@dataclass(frozen=True)
class PriceLine:
    code: str
    label: str
    amount: Decimal  # full precision


@dataclass(frozen=True)
class PricingResult:
    currency: str
    lines: tuple[PriceLine, ...]
    subtotal: Decimal
    total: Decimal  # rounded once, half up, 2 decimals
    pricing_configured: bool
    unconfigured: tuple[str, ...]  # missing or zero pricing parameters and a missing transport price
    snapshot: dict[str, Any]

    def line(self, code: str) -> Decimal:
        return next(line.amount for line in self.lines if line.code == code)


def _text(value: Decimal) -> str:
    """Plain notation without trailing zeros ("20", "43.6"), so the text does not depend on column scale."""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def round_money(value: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 60
        return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _labor_days(operations: Sequence[PricedOperation], operation_type: str) -> Decimal:
    days = _ZERO
    for op in operations:
        if op.operation_type != operation_type:
            continue
        if op.duration_days is None:
            raise PricingError("DURATION_UNKNOWN", f"operation {op.name} has no duration")
        days += op.duration_days
    return days


def compute_price(data: PricingInput) -> PricingResult:
    with localcontext() as ctx:
        ctx.prec = 60
        return _compute(data)


def _compute(data: PricingInput) -> PricingResult:
    unconfigured: list[str] = []

    def parameter(key: str) -> Decimal:
        found = data.parameters.get(key)
        if found is None or found.value == 0:
            unconfigured.append(key)
        return _ZERO if found is None else found.value

    # Materials (required quantity x unit price; stock does not matter).
    material_rows: list[dict[str, Any]] = []
    materials_total = _ZERO
    for item in sorted(data.materials, key=lambda m: (m.material_code, m.material_id)):
        if item.unit_price is None:
            raise MaterialPriceMissingError(item.material_code)
        subtotal = item.required_quantity * item.unit_price
        materials_total += subtotal
        material_rows.append(
            {
                "material_id": item.material_id,
                "material_code": item.material_code,
                "required_quantity": _text(item.required_quantity),
                "unit_price": _text(item.unit_price),
                "price_effective_from": _iso(item.price_effective_from),
                "subtotal": _text(subtotal),
            }
        )

    # Labor (duration x rate per operation type). Component multiplicity never changes durations.
    labor: dict[str, dict[str, str]] = {}
    amounts: dict[str, Decimal] = {LINE_MATERIALS: materials_total}
    for line_code, op_type, key in (
        (LINE_MANUFACTURING, "FABRICATION", KEY_FABRICATION),
        (LINE_ASSEMBLY, "ASSEMBLY", KEY_ASSEMBLY),
        (LINE_PACKAGING, "PACKAGING", KEY_PACKAGING),
    ):
        days = _labor_days(data.operations, op_type)
        rate = parameter(key)
        amounts[line_code] = days * rate
        labor[op_type] = {"days": _text(days), "rate_per_day": _text(rate)}

    if data.transport_price is None:
        unconfigured.append("transport_price")
    amounts[LINE_TRANSPORT] = data.transport_price if data.transport_price is not None else _ZERO

    subtotal = sum(amounts.values(), _ZERO)
    overhead_percent = parameter(KEY_OVERHEAD)
    margin_percent = parameter(KEY_MARGIN)
    tax_percent = parameter(KEY_TAX)
    amounts[LINE_OVERHEAD] = subtotal * overhead_percent / _HUNDRED
    amounts[LINE_MARGIN] = subtotal * margin_percent / _HUNDRED
    taxable = subtotal + amounts[LINE_OVERHEAD] + amounts[LINE_MARGIN]
    amounts[LINE_TAX] = taxable * tax_percent / _HUNDRED
    total = round_money(taxable + amounts[LINE_TAX])

    lines = tuple(
        PriceLine(code, LABELS[code], amounts[code])
        for code in (
            LINE_MATERIALS,
            LINE_MANUFACTURING,
            LINE_ASSEMBLY,
            LINE_PACKAGING,
            LINE_TRANSPORT,
            LINE_OVERHEAD,
            LINE_MARGIN,
            LINE_TAX,
        )
    )
    configured = not unconfigured
    snapshot: dict[str, Any] = {
        "rule_version": RULE_VERSION,
        "rounding": ROUNDING_RULE,
        "order_of_application": ORDER_OF_APPLICATION,
        "currency": data.currency,
        "pricing_configured": configured,
        "unconfigured": sorted(set(unconfigured)),
        "parameters": {
            key: {
                "value": None if key not in data.parameters else _text(data.parameters[key].value),
                "effective_from": None
                if key not in data.parameters
                else _iso(data.parameters[key].effective_from),
            }
            for key in PRICING_KEYS
        },
        "materials": material_rows,
        "labor": labor,
        "transport_price": None if data.transport_price is None else _text(data.transport_price),
        "lines": [{"code": line.code, "label": line.label, "amount": _text(line.amount)} for line in lines],
        "subtotal": _text(subtotal),
        "total": format(total, "f"),  # two decimals, e.g. "248.60"
    }
    return PricingResult(
        currency=data.currency,
        lines=lines,
        subtotal=subtotal,
        total=total,
        pricing_configured=configured,
        unconfigured=tuple(sorted(set(unconfigured))),
        snapshot=snapshot,
    )
