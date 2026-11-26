"""Email rendering: content, escaping of hostile values, header safety. Pure tests, no database."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from app.modules.notifications import rendering
from app.modules.notifications.rendering import (
    OrderEmailInput,
    ParameterDefinition,
    QuotationEmailInput,
)

HOSTILE = "<script>alert(1)</script>"
QUOTATION_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def make_input(**overrides: object) -> QuotationEmailInput:
    values: dict[str, object] = {
        "quotation_id": QUOTATION_ID,
        "product_name": "Interior study",
        "configuration": {"table_width": "1200.50", "wood_finish": "oak", "with_lamp": True},
        "destination": {"country_code": "CO", "city": "Bogota", "address_line": "Calle 1 # 2-3"},
        "definitions": [
            ParameterDefinition("table_width", "Table width", "NUMBER", "mm"),
            ParameterDefinition("wood_finish", "Finish", "ENUM", None, (("oak", "Natural oak"),)),
            ParameterDefinition("with_lamp", "Lamp", "BOOLEAN"),
        ],
        "pricing_snapshot": {
            "lines": [
                {"code": "MATERIALS", "label": "Materials", "amount": "123.4567"},
                {"code": "TAX", "label": "Tax", "amount": "0"},
            ]
        },
        "currency": "USD",
        "total_price": Decimal("123.46"),
        "stage_durations": {
            "procurement_duration": Decimal("0.00"),
            "fabrication_duration": Decimal("5.00"),
            "assembly_duration": Decimal("1.00"),
            "packaging_duration": Decimal("1.00"),
            "transportation_duration": Decimal("3.50"),
        },
        "estimate_status": "AVAILABLE",
        "estimated_delivery_date": date(2026, 12, 8),
        "expires_at": datetime(2026, 12, 2, 9, 30, tzinfo=UTC),
        "confirm_url": "http://localhost:3000/confirm/abc_DEF-123",
        "delivery_mode": "ATTACHMENT",
    }
    values.update(overrides)
    return QuotationEmailInput(**values)  # type: ignore[arg-type]


def test_content_of_the_quotation_email() -> None:
    rendered = rendering.render_quotation_email(make_input())
    assert rendered.subject == "Your quotation 0f8fad5b for Interior study"
    text = rendered.text_body
    assert "Table width: 1200.50 mm" in text  # number exactly as stored, display name, unit
    assert "Finish: Natural oak" in text and "Lamp: Yes" in text
    assert "Destination: Calle 1 # 2-3, Bogota, CO" in text
    assert "Materials: 123.46 USD" in text and "Tax: 0.00 USD" in text
    assert "Total: 123.46 USD" in text
    assert "Fabrication: 5 working days" in text and "Transportation: 3.5 working days" in text
    assert "Estimated delivery date: 2026-12-08" in text
    assert "approximation and not a carrier commitment" in text
    assert "expires on 2026-12-02 09:30 UTC" in text
    assert "Confirm order: http://localhost:3000/confirm/abc_DEF-123" in text
    assert "attached" in text
    html = rendered.html_body
    assert 'href="http://localhost:3000/confirm/abc_DEF-123"' in html and "Confirm order" in html
    assert "2026-12-02 09:30 UTC" in html and "2026-12-08" in html


def test_an_unavailable_estimate_has_no_date_and_says_so() -> None:
    rendered = rendering.render_quotation_email(
        make_input(estimate_status="UNAVAILABLE", estimated_delivery_date=None)
    )
    assert "estimate unavailable" in rendered.text_body and "estimate unavailable" in rendered.html_body
    assert "2026-12-08" not in rendered.text_body
    assert "approximation and not a carrier commitment" in rendered.html_body


def test_raw_names_are_the_fallback_when_no_definition_exists() -> None:
    rendered = rendering.render_quotation_email(
        make_input(configuration={"mystery": "7", "table_width": "10"}, definitions=[])
    )
    assert "mystery: 7" in rendered.text_body and "table_width: 10" in rendered.text_body


def test_the_price_visibility_rule_is_one_function() -> None:
    lines = [{"code": "A", "label": "A", "amount": "1"}, {"code": "B", "label": "B", "amount": "2"}]
    assert rendering.customer_visible_lines(lines) == lines  # all lines for now (business decision pending)


def test_hostile_values_are_escaped_in_the_html_body() -> None:
    hostile = '"><img src=x onerror=alert(1)>'
    rendered = rendering.render_quotation_email(
        make_input(
            product_name=HOSTILE,
            configuration={"table_width": HOSTILE, "wood_finish": hostile, "extra<b>": "<i>x</i>"},
            destination={
                "country_code": "CO",
                "city": HOSTILE,
                "address_line": hostile,
                "postal_code": "<b>1</b>",
            },
            definitions=[ParameterDefinition("table_width", HOSTILE, "NUMBER", HOSTILE)],
            pricing_snapshot={"lines": [{"code": "X", "label": HOSTILE, "amount": "1"}]},
            confirm_url='http://localhost:3000/confirm/"onmouseover="alert(1)',
            delivery_mode="DOWNLOAD_LINK",
            download_url='http://localhost:3000/dl?a=1&b="><script>',
            download_expires_at=datetime(2026, 12, 2, tzinfo=UTC),
        )
    )
    html = rendered.html_body
    assert "<script" not in html and "<img" not in html and "<i>" not in html and "<b>" not in html
    assert 'onmouseover="alert' not in html  # the quote in the link is escaped
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&amp;b=" in html  # & in the link is escaped as an attribute value must be
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    # The text body is plain text: values appear literally and are not interpreted as markup anywhere.
    assert HOSTILE in rendered.text_body


def test_hostile_values_cannot_break_out_of_the_subject_header() -> None:
    subject = rendering.render_quotation_email(
        make_input(product_name="Chair\r\nBcc: attacker@example.invalid\x00")
    ).subject
    assert "\n" not in subject and "\r" not in subject and "\x00" not in subject
    assert subject == "Your quotation 0f8fad5b for Chair Bcc: attacker@example.invalid"


def test_money_and_number_formatting() -> None:
    assert rendering.money("2.675") == "2.68"  # half up
    assert rendering.money("0") == "0.00" and rendering.money(Decimal("1234.5")) == "1234.50"
    assert rendering.money(None) == "-" and rendering.money("not a number") == "-"
    assert rendering.canonical(Decimal("5.00")) == "5" and rendering.canonical(Decimal("0.00")) == "0"
    assert rendering.canonical(Decimal("10")) == "10" and rendering.canonical(Decimal("2.50")) == "2.5"


def test_order_confirmation_content_and_escaping() -> None:
    data = OrderEmailInput(
        order_id="b1b2c3d4-0000-4000-8000-000000000001",
        product_name=HOSTILE,
        confirmed_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
        estimate_status="AVAILABLE",
        estimated_delivery_date=date(2026, 12, 8),
        order_url="http://localhost:3000/orders/b1b2c3d4-0000-4000-8000-000000000001",
    )
    rendered = rendering.render_order_confirmation_email(data)
    assert rendered.subject == "Your order b1b2c3d4 is confirmed"
    assert "Order: b1b2c3d4-0000-4000-8000-000000000001" in rendered.text_body
    assert "Confirmed on: 2026-11-25 09:00 UTC" in rendered.text_body
    assert "Expected delivery: 2026-12-08" in rendered.text_body
    assert "not a carrier commitment" in rendered.text_body
    assert "View your order: http://localhost:3000/orders/b1b2c3d4" in rendered.text_body
    assert "<script" not in rendered.html_body and "&lt;script&gt;" in rendered.html_body
    unavailable = rendering.render_order_confirmation_email(
        OrderEmailInput(
            order_id=data.order_id,
            product_name="X",
            confirmed_at=data.confirmed_at,
            estimate_status="UNAVAILABLE",
            estimated_delivery_date=None,
            order_url=data.order_url,
        )
    )
    assert "estimate unavailable" in unavailable.text_body and "estimate unavailable" in unavailable.html_body
