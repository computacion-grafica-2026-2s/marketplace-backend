"""Email content: pure functions that turn quotation data into view models and render the templates.

Nothing here touches the database or the network. The inputs are the quotation SNAPSHOT columns and rows
(configuration, destination, pricing snapshot, stage durations, delivery date, expiry), plus display names of
the product and its parameter definitions (a display aid only: the stored values are what is shown).

Templates live in ``templates/`` (Jinja2). HTML templates are auto-escaped (every ``{{ value }}`` is escaped,
so a configuration value, destination or product name cannot inject markup), text templates are not. Values
that reach the Subject header have control characters removed (no header injection).

Which price lines a customer may see is a business decision that is still open: ``customer_visible_lines``
is the one place that decides. Today it shows every line of the pricing snapshot.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

TEMPLATE_DIRECTORY = Path(__file__).resolve().parent / "templates"

ATTACHMENT = "ATTACHMENT"
DOWNLOAD_LINK = "DOWNLOAD_LINK"

DISCLAIMER = (
    "The delivery date is an estimate in working days. Transport time is an approximation and not a "
    "carrier commitment."
)

STAGE_LABELS: tuple[tuple[str, str], ...] = (
    ("procurement_duration", "Procurement"),
    ("fabrication_duration", "Fabrication"),
    ("assembly_duration", "Assembly"),
    ("packaging_duration", "Packaging"),
    ("transportation_duration", "Transportation"),
)

_ENVIRONMENT = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIRECTORY)),
    autoescape=select_autoescape(enabled_extensions=("html.j2",), default=False),
    undefined=StrictUndefined,
    trim_blocks=False,
    keep_trailing_newline=True,
)


@dataclass(frozen=True)
class ParameterDefinition:
    """Display information of one product parameter (from the product parameter definitions)."""

    name: str
    display_name: str
    data_type: str
    unit: str | None = None
    options: tuple[tuple[str, str], ...] = ()  # (value, label) of an ENUM


@dataclass(frozen=True)
class LabelValue:
    label: str
    value: str


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text_body: str
    html_body: str


@dataclass(frozen=True)
class QuotationEmailInput:
    quotation_id: str
    product_name: str
    configuration: Mapping[str, Any]
    destination: Mapping[str, Any]
    definitions: Sequence[ParameterDefinition]
    pricing_snapshot: Mapping[str, Any]
    currency: str
    total_price: Decimal | None
    stage_durations: Mapping[str, Decimal | None]  # keys of STAGE_LABELS
    estimate_status: str
    estimated_delivery_date: date | None
    expires_at: datetime
    confirm_url: str
    delivery_mode: str
    download_url: str | None = None
    download_expires_at: datetime | None = None
    disclaimer: str = DISCLAIMER


# --------------------------------------------------------------------------------------- formatting


def clean_line(value: str) -> str:
    """One line of printable text: control characters (CR, LF, tabs, NUL...) become spaces."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())


def short_id(identifier: str) -> str:
    return identifier[:8]


def money(value: str | Decimal | None) -> str:
    """Two decimals, half up, for DISPLAY. The stored (unrounded) line values are not changed."""
    if value is None:
        return "-"
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        return "-"
    return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def canonical(value: Decimal) -> str:
    """Plain notation without trailing zeros (``5.00`` becomes ``5``)."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_moment(moment: datetime) -> str:
    """``2026-12-02 09:00 UTC`` (the time zone is always shown)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def customer_visible_lines(lines: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The price breakdown lines a customer sees. Business decision pending: all lines are shown for now."""
    return list(lines)


# --------------------------------------------------------------------------------------- view models


def _format_configuration_value(definition: ParameterDefinition | None, value: Any) -> str:
    if isinstance(value, bool):
        text = "Yes" if value else "No"
    else:
        text = str(value)  # numbers are canonical decimal strings in the snapshot: shown exactly as stored
        if definition is not None and definition.data_type == "ENUM":
            text = dict(definition.options).get(text, text)
    if (
        definition is not None
        and definition.unit
        and not isinstance(value, bool)
        and definition.data_type != "ENUM"
    ):
        text = f"{text} {definition.unit}"
    return text


def configuration_lines(
    configuration: Mapping[str, Any], definitions: Sequence[ParameterDefinition]
) -> list[LabelValue]:
    """Defined parameters in their display order first, then any other stored key (raw name as label)."""
    by_name = {definition.name: definition for definition in definitions}
    ordered = [d.name for d in definitions if d.name in configuration]
    ordered += sorted(name for name in configuration if name not in by_name)
    result: list[LabelValue] = []
    for name in ordered:
        definition = by_name.get(name)
        label = definition.display_name if definition is not None else name
        result.append(
            LabelValue(clean_line(label), _format_configuration_value(definition, configuration[name]))
        )
    return result


def destination_text(destination: Mapping[str, Any]) -> str:
    parts = [
        destination.get(key) for key in ("address_line", "city", "postal_code", "region_code", "country_code")
    ]
    return ", ".join(clean_line(str(part)) for part in parts if part)


def _price_lines(snapshot: Mapping[str, Any]) -> list[LabelValue]:
    raw = snapshot.get("lines") or []
    return [
        LabelValue(clean_line(str(line.get("label", line.get("code", "")))), money(line.get("amount")))
        for line in customer_visible_lines(raw)
    ]


def _stages(durations: Mapping[str, Decimal | None]) -> list[LabelValue]:
    result: list[LabelValue] = []
    for key, label in STAGE_LABELS:
        days = durations.get(key)
        if days is not None:
            result.append(LabelValue(label, canonical(days)))
    return result


# --------------------------------------------------------------------------------------- rendering


def _render(name: str, context: Mapping[str, Any]) -> str:
    return _ENVIRONMENT.get_template(name).render(c=context)


def quotation_subject(identifier: str, product_name: str) -> str:
    return f"Your quotation {short_id(identifier)} for {clean_line(product_name)}"


def render_quotation_email(data: QuotationEmailInput) -> RenderedEmail:
    estimate_available = data.estimate_status == "AVAILABLE" and data.estimated_delivery_date is not None
    context: dict[str, Any] = {
        "short_id": short_id(data.quotation_id),
        "product_name": clean_line(data.product_name),
        "configuration": configuration_lines(data.configuration, data.definitions),
        "destination": destination_text(data.destination),
        "price_lines": _price_lines(data.pricing_snapshot),
        "total": money(data.total_price),
        "currency": data.currency,
        "stages": _stages(data.stage_durations),
        "estimate_available": estimate_available,
        "delivery_date": data.estimated_delivery_date.isoformat() if data.estimated_delivery_date else None,
        "disclaimer": data.disclaimer,
        "expires_text": format_moment(data.expires_at),
        "confirm_url": data.confirm_url,
        "delivery_mode": data.delivery_mode,
        "download_url": data.download_url,
        "download_expires_text": (
            format_moment(data.download_expires_at) if data.download_expires_at else None
        ),
    }
    return RenderedEmail(
        subject=quotation_subject(data.quotation_id, data.product_name),
        text_body=_render("quotation.txt.j2", context),
        html_body=_render("quotation.html.j2", context),
    )


@dataclass(frozen=True)
class OrderEmailInput:
    order_id: str
    product_name: str
    confirmed_at: datetime
    estimate_status: str
    estimated_delivery_date: date | None
    order_url: str
    disclaimer: str = DISCLAIMER


def render_order_confirmation_email(data: OrderEmailInput) -> RenderedEmail:
    estimate_available = data.estimate_status == "AVAILABLE" and data.estimated_delivery_date is not None
    context: dict[str, Any] = {
        "short_id": short_id(data.order_id),
        "order_id": data.order_id,
        "product_name": clean_line(data.product_name),
        "confirmed_text": format_moment(data.confirmed_at),
        "estimate_available": estimate_available,
        "delivery_date": data.estimated_delivery_date.isoformat() if data.estimated_delivery_date else None,
        "disclaimer": data.disclaimer,
        "order_url": data.order_url,
    }
    return RenderedEmail(
        subject=f"Your order {short_id(data.order_id)} is confirmed",
        text_body=_render("order_confirmation.txt.j2", context),
        html_body=_render("order_confirmation.html.j2", context),
    )
