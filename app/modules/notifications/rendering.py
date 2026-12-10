"""Email content: pure functions that turn quotation data into view models and render the templates.

Nothing here touches the database or the network. The inputs are the quotation SNAPSHOT columns and rows
(configuration, destination, pricing snapshot, stage durations, delivery date, expiry), plus display names of
the product and its parameter definitions (a display aid only: the stored values are what is shown).

Templates live in ``templates/`` (Jinja2). HTML templates are auto-escaped (every ``{{ value }}`` is escaped,
so a configuration value, destination or product name cannot inject markup), text templates are not. Values
that reach the Subject header have control characters removed (no header injection).

Which price lines a customer may see is a business decision that is still open: ``customer_visible_lines``
is the one place that decides. Today it shows every line of the pricing snapshot.

Customer-facing text is Spanish (es-CO): amounts use "." for thousands and "," for decimals, dates are
written out ("8 de diciembre de 2026") and moments are shown in Colombia time (UTC-5, no daylight saving).
The HTML bodies share ``_layout.html.j2``: a table-based, inline-styled layout that email clients render
consistently (Gmail, Outlook, Apple Mail), with a hidden preheader, a header band and a footer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

TEMPLATE_DIRECTORY = Path(__file__).resolve().parent / "templates"

ATTACHMENT = "ATTACHMENT"
DOWNLOAD_LINK = "DOWNLOAD_LINK"

BRAND_NAME = "Nexora"
BRAND_TAGLINE = "Productos a tu medida, fabricados con calidad."

DISCLAIMER = (
    "La fecha de entrega es una estimación en días hábiles. El tiempo de transporte es aproximado y no "
    "es un compromiso de la transportadora."
)
# Disclaimers stored in quotation snapshots before the emails were translated, shown in Spanish.
_KNOWN_DISCLAIMERS = {
    "The delivery date is an estimate in working days. Transport time is an approximation and not a "
    "carrier commitment.",
    "Planning estimate in working days, not a carrier commitment. Transportation time is counted in "
    "working days as an approximation.",
}

STAGE_LABELS: tuple[tuple[str, str], ...] = (
    ("procurement_duration", "Compra de materiales"),
    ("fabrication_duration", "Fabricación"),
    ("assembly_duration", "Ensamble"),
    ("packaging_duration", "Empaque"),
    ("transportation_duration", "Transporte"),
)

# Spanish labels of the pricing snapshot line codes (quotations/pricing.py). Unknown codes keep their label.
PRICE_LINE_LABELS = {
    "MATERIALS": "Materiales",
    "MANUFACTURING": "Fabricación",
    "ASSEMBLY": "Ensamble",
    "PACKAGING": "Empaque",
    "TRANSPORT": "Transporte",
    "OVERHEAD": "Costos indirectos",
    "MARGIN": "Margen",
    "TAX": "Impuestos",
}

# Colombia has no daylight saving time, so a fixed offset is exact (and needs no tz database).
DISPLAY_TIMEZONE = timezone(timedelta(hours=-5), "COT")
DISPLAY_TIMEZONE_LABEL = "hora de Colombia"
MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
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
    customer_name: str | None = None
    # Web 3D viewer page (requires login). Empty: the browser alternative is left out of the email.
    viewer_url: str = ""
    # Absolute URL of the logo PNG served by the frontend (``logo_link``). Empty: the header shows the name.
    logo_url: str = ""


# --------------------------------------------------------------------------------------- formatting


def clean_line(value: str) -> str:
    """One line of printable text: control characters (CR, LF, tabs, NUL...) become spaces."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())


def logo_link(app_base_url: str) -> str:
    """Absolute URL of the email logo, a static file of the frontend (``public/brand/logo-email.png``)."""
    return f"{app_base_url.rstrip('/')}/brand/logo-email.png"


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


def money_es(value: str | Decimal | None) -> str:
    """``money`` with Spanish separators: ``1234.5`` becomes ``1.234,50``."""
    text = money(value)
    if text == "-":
        return text
    sign = "-" if text.startswith("-") else ""
    integer, _, fraction = text.lstrip("-").partition(".")
    grouped = f"{int(integer):,}".replace(",", ".")
    return f"{sign}{grouped},{fraction}"


def days_text(value: Decimal) -> str:
    """``5`` -> ``5 días hábiles``, ``1`` -> ``1 día hábil``, ``3.5`` -> ``3,5 días hábiles``."""
    number = canonical(value)
    unit = "día hábil" if number == "1" else "días hábiles"
    return f"{number.replace('.', ',')} {unit}"


def format_date(day: date) -> str:
    """``8 de diciembre de 2026``."""
    return f"{day.day} de {MONTHS[day.month - 1]} de {day.year}"


def format_moment(moment: datetime) -> str:
    """``2 de diciembre de 2026, 04:30 (hora de Colombia)`` (the time zone is always named)."""
    local = moment.astimezone(UTC).astimezone(DISPLAY_TIMEZONE)
    return f"{format_date(local.date())}, {local:%H:%M} ({DISPLAY_TIMEZONE_LABEL})"


def localized_disclaimer(text: str | None) -> str:
    if not text or text in _KNOWN_DISCLAIMERS:
        return DISCLAIMER
    return text


def greeting(name: str | None) -> str:
    cleaned = clean_line(name or "")
    return f"Hola, {cleaned}:" if cleaned else "Hola:"


def customer_visible_lines(lines: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The price breakdown lines a customer sees. Business decision pending: all lines are shown for now."""
    return list(lines)


# --------------------------------------------------------------------------------------- view models


def _format_configuration_value(definition: ParameterDefinition | None, value: Any) -> str:
    if isinstance(value, bool):
        text = "Sí" if value else "No"
    else:
        text = str(value)  # numbers are canonical decimal strings in the snapshot: shown exactly as stored
        if definition is not None and definition.data_type == "ENUM":
            text = dict(definition.options).get(text, text)
        elif definition is not None and definition.data_type in ("NUMBER", "INTEGER"):
            text = text.replace(".", ",")  # same digits, Spanish decimal comma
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
    result: list[LabelValue] = []
    for line in customer_visible_lines(raw):
        code = str(line.get("code", ""))
        label = PRICE_LINE_LABELS.get(code) or str(line.get("label", code))
        result.append(LabelValue(clean_line(label), money_es(line.get("amount"))))
    return result


def _stages(durations: Mapping[str, Decimal | None]) -> list[LabelValue]:
    result: list[LabelValue] = []
    for key, label in STAGE_LABELS:
        days = durations.get(key)
        if days is not None and days != 0:  # a stage that takes no time (e.g. stock on hand) is noise
            result.append(LabelValue(label, days_text(days)))
    return result


# --------------------------------------------------------------------------------------- rendering


def _render(name: str, context: Mapping[str, Any]) -> str:
    return _ENVIRONMENT.get_template(name).render(c=context)


def quotation_subject(identifier: str, product_name: str) -> str:
    return f"Tu cotización {short_id(identifier)}: {clean_line(product_name)}"


def order_subject(identifier: str) -> str:
    return f"Pedido {short_id(identifier)} confirmado"


def render_quotation_email(data: QuotationEmailInput) -> RenderedEmail:
    estimate_available = data.estimate_status == "AVAILABLE" and data.estimated_delivery_date is not None
    context: dict[str, Any] = {
        "brand": BRAND_NAME,
        "tagline": BRAND_TAGLINE,
        "logo_url": data.logo_url,
        "greeting": greeting(data.customer_name),
        "short_id": short_id(data.quotation_id),
        "product_name": clean_line(data.product_name),
        "configuration": configuration_lines(data.configuration, data.definitions),
        "destination": destination_text(data.destination),
        "price_lines": _price_lines(data.pricing_snapshot),
        "total": money_es(data.total_price),
        "currency": data.currency,
        "stages": _stages(data.stage_durations),
        "estimate_available": estimate_available,
        "delivery_date": format_date(data.estimated_delivery_date) if data.estimated_delivery_date else None,
        "disclaimer": localized_disclaimer(data.disclaimer),
        "expires_text": format_moment(data.expires_at),
        "confirm_url": data.confirm_url,
        "delivery_mode": data.delivery_mode,
        "download_url": data.download_url,
        "viewer_url": data.viewer_url,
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
    customer_name: str | None = None
    total_price: Decimal | None = None
    currency: str | None = None
    logo_url: str = ""


def render_order_confirmation_email(data: OrderEmailInput) -> RenderedEmail:
    estimate_available = data.estimate_status == "AVAILABLE" and data.estimated_delivery_date is not None
    context: dict[str, Any] = {
        "brand": BRAND_NAME,
        "tagline": BRAND_TAGLINE,
        "logo_url": data.logo_url,
        "greeting": greeting(data.customer_name),
        "short_id": short_id(data.order_id),
        "order_id": data.order_id,
        "product_name": clean_line(data.product_name),
        "confirmed_text": format_moment(data.confirmed_at),
        "estimate_available": estimate_available,
        "delivery_date": format_date(data.estimated_delivery_date) if data.estimated_delivery_date else None,
        "disclaimer": localized_disclaimer(data.disclaimer),
        "order_url": data.order_url,
        "viewer_url": data.order_url,
        "total": money_es(data.total_price) if data.total_price is not None else None,
        "currency": data.currency or "",
    }
    return RenderedEmail(
        subject=order_subject(data.order_id),
        text_body=_render("order_confirmation.txt.j2", context),
        html_body=_render("order_confirmation.html.j2", context),
    )
