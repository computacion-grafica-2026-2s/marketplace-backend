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
    assert rendered.subject == "Tu cotización 0f8fad5b: Interior study"
    text = rendered.text_body
    assert "Hola:" in text  # no customer name given
    assert "Table width: 1200,50 mm" in text  # stored digits, decimal comma, display name, unit
    assert "Finish: Natural oak" in text and "Lamp: Sí" in text
    assert "Dirección de entrega: Calle 1 # 2-3, Bogota, CO" in text
    assert "Materiales: 123,46 USD" in text and "Impuestos: 0,00 USD" in text  # labels by line code
    assert "Total: 123,46 USD" in text
    assert "Fabricación: 5 días hábiles" in text and "Transporte: 3,5 días hábiles" in text
    assert "Ensamble: 1 día hábil" in text
    assert "Compra de materiales" not in text  # a 0-day stage is not listed
    assert "Fecha estimada de entrega: 8 de diciembre de 2026" in text
    assert "no es un compromiso de la transportadora" in text
    # 09:30 UTC is 04:30 in Colombia (UTC-5).
    assert "Válida hasta el 2 de diciembre de 2026, 04:30 (hora de Colombia)" in text
    assert "Confirmar pedido: http://localhost:3000/confirm/abc_DEF-123" in text
    assert "va adjunto" in text
    html = rendered.html_body
    assert '<html lang="es">' in html and rendering.BRAND_NAME in html
    assert rendering.BRAND_NAME == "Nexora" and html.count("Nexora") >= 2  # cabecera y pie
    assert text.startswith("Nexora") and "paramétric" not in text.lower() + html.lower()
    assert 'href="http://localhost:3000/confirm/abc_DEF-123"' in html and "Confirmar pedido" in html
    assert "2 de diciembre de 2026, 04:30 (hora de Colombia)" in html and "8 de diciembre de 2026" in html


def test_the_customer_is_greeted_by_name_without_markup() -> None:
    rendered = rendering.render_quotation_email(make_input(customer_name="Ana <b>María</b>\r\n"))
    assert "Hola, Ana <b>María</b>:" in rendered.text_body
    assert "Hola, Ana &lt;b&gt;María&lt;/b&gt;:" in rendered.html_body


def test_english_disclaimers_of_older_snapshots_are_shown_in_spanish() -> None:
    old = (
        "Planning estimate in working days, not a carrier commitment. Transportation time is counted in "
        "working days as an approximation."
    )
    rendered = rendering.render_quotation_email(make_input(disclaimer=old))
    assert old not in rendered.text_body and rendering.DISCLAIMER in rendered.text_body
    custom = rendering.render_quotation_email(make_input(disclaimer="Texto propio."))
    assert "Texto propio." in custom.text_body


def test_an_unavailable_estimate_has_no_date_and_says_so() -> None:
    rendered = rendering.render_quotation_email(
        make_input(estimate_status="UNAVAILABLE", estimated_delivery_date=None)
    )
    assert "estimación no disponible" in rendered.text_body
    assert "estimación no disponible" in rendered.html_body
    assert "8 de diciembre" not in rendered.text_body
    assert "no es un compromiso de la transportadora" in rendered.html_body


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
    assert subject == "Tu cotización 0f8fad5b: Chair Bcc: attacker@example.invalid"


def test_money_and_number_formatting() -> None:
    assert rendering.money("2.675") == "2.68"  # half up
    assert rendering.money("0") == "0.00" and rendering.money(Decimal("1234.5")) == "1234.50"
    assert rendering.money(None) == "-" and rendering.money("not a number") == "-"
    assert rendering.canonical(Decimal("5.00")) == "5" and rendering.canonical(Decimal("0.00")) == "0"
    assert rendering.canonical(Decimal("10")) == "10" and rendering.canonical(Decimal("2.50")) == "2.5"
    assert rendering.money_es("1234567.891") == "1.234.567,89" and rendering.money_es("0") == "0,00"
    assert rendering.money_es("-1234.5") == "-1.234,50" and rendering.money_es(None) == "-"
    assert rendering.days_text(Decimal("1.00")) == "1 día hábil"
    assert rendering.days_text(Decimal("2.50")) == "2,5 días hábiles"
    assert rendering.format_date(date(2026, 1, 5)) == "5 de enero de 2026"
    # Midnight UTC is still the previous day in Colombia.
    assert rendering.format_moment(datetime(2026, 3, 1, 2, 0, tzinfo=UTC)) == (
        "28 de febrero de 2026, 21:00 (hora de Colombia)"
    )


def test_order_confirmation_content_and_escaping() -> None:
    data = OrderEmailInput(
        order_id="b1b2c3d4-0000-4000-8000-000000000001",
        product_name=HOSTILE,
        confirmed_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
        estimate_status="AVAILABLE",
        estimated_delivery_date=date(2026, 12, 8),
        order_url="http://localhost:3000/orders/b1b2c3d4-0000-4000-8000-000000000001",
        customer_name="Ana",
        total_price=Decimal("1234.5"),
        currency="USD",
    )
    rendered = rendering.render_order_confirmation_email(data)
    assert rendered.subject == "Pedido b1b2c3d4 confirmado"
    assert "Hola, Ana:" in rendered.text_body
    assert "Tu pedido N.º b1b2c3d4 quedó confirmado" in rendered.text_body
    assert "Referencia completa del pedido: b1b2c3d4-0000-4000-8000-000000000001" in rendered.text_body
    assert "Total: 1.234,50 USD" in rendered.text_body
    assert "Confirmado el: 25 de noviembre de 2026, 04:00 (hora de Colombia)" in rendered.text_body
    assert "Entrega estimada: 8 de diciembre de 2026" in rendered.text_body
    assert "no es un compromiso de la transportadora" in rendered.text_body
    assert "Ver mi pedido: http://localhost:3000/orders/b1b2c3d4" in rendered.text_body
    assert "¿Qué sigue?" in rendered.html_body and "Ver mi pedido" in rendered.html_body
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
    assert "estimación no disponible" in unavailable.text_body
    assert "estimación no disponible" in unavailable.html_body
    assert "Total:" not in unavailable.text_body  # no total given


VIEWER_URL = "http://localhost:3000/quotations/0f8fad5b-d9cb-469f-a165-70867728950e"


def _assert_viewer_block(rendered: rendering.RenderedEmail, url: str) -> None:
    text, html = rendered.text_body, rendered.html_body
    for body in (text, html):
        assert "Adobe Acrobat Reader" in body
        assert "barra amarilla" in body
        assert "Confiar en este documento una vez" in body
        assert "iniciar sesión" in body
    assert "CÓMO VER EL MODELO 3D" in text and "Cómo ver el modelo 3D" in html
    assert f"en el navegador (requiere iniciar sesión con tu cuenta): {url}" in text
    assert f'href="{url}"' in html and "Ver el modelo en el navegador" in html


def test_viewer_block_with_attachment() -> None:
    rendered = rendering.render_quotation_email(make_input(viewer_url=VIEWER_URL))
    _assert_viewer_block(rendered, VIEWER_URL)
    assert "/confirm/" not in rendered.html_body.split("Cómo ver el modelo 3D")[1]  # no token in the link


def test_viewer_block_with_download_link() -> None:
    rendered = rendering.render_quotation_email(
        make_input(
            viewer_url=VIEWER_URL,
            delivery_mode="DOWNLOAD_LINK",
            download_url="http://localhost:8000/dl/x",
            download_expires_at=datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
        )
    )
    assert "demasiado grande" in rendered.text_body
    _assert_viewer_block(rendered, VIEWER_URL)


def test_viewer_block_without_url_omits_the_browser_alternative() -> None:
    rendered = rendering.render_quotation_email(make_input())
    assert "Adobe Acrobat Reader" in rendered.text_body and "Adobe Acrobat Reader" in rendered.html_body
    assert "Ver el modelo en el navegador" not in rendered.html_body
    assert "Ver el modelo en el navegador" not in rendered.text_body
    assert "/quotations/" not in rendered.text_body


def test_viewer_url_is_escaped_in_html() -> None:
    hostile = 'http://localhost:3000/quotations/"onmouseover="alert(1)'
    rendered = rendering.render_quotation_email(make_input(viewer_url=hostile))
    assert 'href="http://localhost:3000/quotations/"onmouseover' not in rendered.html_body
    assert "&#34;onmouseover" in rendered.html_body


def test_order_email_has_the_short_viewer_hint_with_the_order_link() -> None:
    order_url = "http://localhost:3000/orders/b1b2c3d4-0000-4000-8000-000000000001"
    rendered = rendering.render_order_confirmation_email(
        OrderEmailInput(
            order_id="b1b2c3d4-0000-4000-8000-000000000001",
            product_name="X",
            confirmed_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
            estimate_status="UNAVAILABLE",
            estimated_delivery_date=None,
            order_url=order_url,
        )
    )
    assert "Adobe Acrobat Reader" in rendered.text_body and "Adobe Acrobat Reader" in rendered.html_body
    assert f"con tu sesión iniciada: {order_url}" in rendered.text_body
    assert (
        f'href="{order_url}"' in rendered.html_body and "ver el modelo en el navegador" in rendered.html_body
    )


def _order_input(**overrides: object) -> OrderEmailInput:
    values: dict[str, object] = {
        "order_id": "b1b2c3d4-0000-4000-8000-000000000001",
        "product_name": "Interior study",
        "confirmed_at": datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
        "estimate_status": "AVAILABLE",
        "estimated_delivery_date": date(2026, 12, 8),
        "order_url": "http://localhost:3000/orders/b1b2c3d4-0000-4000-8000-000000000001",
    }
    values.update(overrides)
    return OrderEmailInput(**values)  # type: ignore[arg-type]


def _logo_tag(html: str) -> str:
    start = html.index("<img ")
    return html[start : html.index(">", start) + 1]


def test_logo_link_uses_the_app_base_url() -> None:
    assert rendering.logo_link("http://localhost:3000") == "http://localhost:3000/brand/logo-email.png"
    assert rendering.logo_link("https://nexora.example/") == "https://nexora.example/brand/logo-email.png"


def test_both_emails_carry_the_logo_with_alt_and_fixed_size() -> None:
    url = rendering.logo_link("https://nexora.example")
    quotation = rendering.render_quotation_email(make_input(logo_url=url))
    order = rendering.render_order_confirmation_email(_order_input(logo_url=url))
    for html in (quotation.html_body, order.html_body):
        assert html.count("<img ") == 1
        tag = _logo_tag(html)
        assert f'src="{url}"' in tag and 'alt="Nexora"' in tag
        assert 'width="120"' in tag and 'height="32"' in tag and "display: block" in tag
        assert (
            "color: #ffffff" in tag
        )  # the alt text stays readable on the dark header when images are blocked


def test_logo_url_changes_with_the_base_url_and_is_escaped() -> None:
    other = rendering.render_quotation_email(make_input(logo_url=rendering.logo_link("https://otra.example")))
    assert 'src="https://otra.example/brand/logo-email.png"' in other.html_body
    hostile = rendering.render_quotation_email(make_input(logo_url='http://x/"onerror="alert(1)'))
    assert 'src="http://x/"onerror' not in hostile.html_body


def test_text_bodies_have_no_logo_and_without_url_the_header_keeps_the_name() -> None:
    url = rendering.logo_link("http://localhost:3000")
    with_logo = rendering.render_quotation_email(make_input(logo_url=url))
    assert "logo-email.png" not in with_logo.text_body and "<img" not in with_logo.text_body
    order = rendering.render_order_confirmation_email(_order_input(logo_url=url))
    assert "logo-email.png" not in order.text_body
    plain = rendering.render_quotation_email(make_input())
    assert "<img" not in plain.html_body and ">Nexora</div>" in plain.html_body
