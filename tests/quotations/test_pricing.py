"""Pure pricing tests (no database): the worked example of docs/phase2/01-requirements-and-pricing.md."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.modules.quotations import pricing
from app.modules.quotations.pricing import (
    MaterialPriceInput,
    MaterialPriceMissingError,
    ParameterValue,
    PricedOperation,
    PricingError,
    PricingInput,
    compute_price,
    round_money,
)

D = Decimal
EFFECTIVE = datetime(2000, 1, 1, tzinfo=UTC)


def materials(
    table: str | None = "2.50", chair: str | None = "3.00", fasteners: str | None = "0.10"
) -> list[MaterialPriceInput]:
    def price(value: str | None) -> Decimal | None:
        return None if value is None else D(value)

    return [
        MaterialPriceInput("m1", "WOOD_TABLE", D("12"), price(table), EFFECTIVE),
        MaterialPriceInput("m2", "WOOD_CHAIR", D("4"), price(chair), EFFECTIVE),
        MaterialPriceInput("m3", "FASTENERS", D("16"), price(fasteners), EFFECTIVE),
    ]


OPERATIONS = [
    PricedOperation("FABRICATION", "T1", D("5")),
    PricedOperation("FABRICATION", "C1", D("3")),
    PricedOperation("ASSEMBLY", "F1", D("1")),
    PricedOperation("PACKAGING", "F2", D("1")),
]


def parameters(**overrides: str) -> dict[str, ParameterValue]:
    values = {
        pricing.KEY_FABRICATION: "20",
        pricing.KEY_ASSEMBLY: "20",
        pricing.KEY_PACKAGING: "10",
        pricing.KEY_OVERHEAD: "0",
        pricing.KEY_MARGIN: "0",
        pricing.KEY_TAX: "0",
    }
    short = {"ovh": pricing.KEY_OVERHEAD, "mar": pricing.KEY_MARGIN, "tax": pricing.KEY_TAX}
    values.update({short[name]: value for name, value in overrides.items()})
    return {key: ParameterValue(D(value), EFFECTIVE) for key, value in values.items()}


def data(**kwargs: object) -> PricingInput:
    base: dict[str, object] = {
        "currency": "USD",
        "materials": materials(),
        "operations": OPERATIONS,
        "transport_price": D("15.00"),
        "parameters": parameters(),
    }
    base.update(kwargs)
    return PricingInput(**base)  # type: ignore[arg-type]


def test_worked_example_gives_248_60() -> None:
    result = compute_price(data())
    assert result.line(pricing.LINE_MATERIALS) == D("43.60")  # 30.00 + 12.00 + 1.60
    assert result.line(pricing.LINE_MANUFACTURING) == D("160")  # (5 + 3) x 20
    assert result.line(pricing.LINE_ASSEMBLY) == D("20")
    assert result.line(pricing.LINE_PACKAGING) == D("10")
    assert result.line(pricing.LINE_TRANSPORT) == D("15")
    assert result.subtotal == D("248.60")
    assert result.total == D("248.60")
    assert format(result.total, "f") == "248.60"
    assert result.snapshot["total"] == "248.60"


def test_margin_of_12_5_percent_gives_279_68() -> None:
    result = compute_price(data(parameters=parameters(mar="12.5")))
    assert result.line(pricing.LINE_MARGIN) == D("31.075")
    # 248.60 x 1.125 = 279.675, rounded half up once at the end.
    assert result.total == D("279.68")
    assert result.pricing_configured is False  # overhead and tax are still 0


def test_rounding_happens_once_on_the_total() -> None:
    result = compute_price(data(parameters=parameters(mar="12.5")))
    assert result.line(pricing.LINE_MARGIN) == D("31.075")  # a line keeps full precision
    assert round_money(D("0.125")) == D("0.13")  # half up, not half even
    assert round_money(D("2.675")) == D("2.68")
    assert round_money(D("0.124999")) == D("0.12")


def test_overhead_and_margin_are_on_the_subtotal_and_tax_on_the_result() -> None:
    result = compute_price(data(parameters=parameters(ovh="10", mar="20", tax="8")))
    subtotal = D("248.60")
    assert result.line(pricing.LINE_OVERHEAD) == subtotal * D("0.10")
    assert result.line(pricing.LINE_MARGIN) == subtotal * D("0.20")  # not compounded on the overhead
    taxable = subtotal * D("1.30")
    assert result.line(pricing.LINE_TAX) == taxable * D("0.08")
    assert result.total == round_money(taxable * D("1.08"))
    assert result.total == D("349.03")  # 248.60 x 1.30 = 323.18, x 1.08 = 349.0344
    assert result.pricing_configured is True


def test_missing_material_price_fails() -> None:
    with pytest.raises(MaterialPriceMissingError) as caught:
        compute_price(data(materials=materials(chair=None)))
    assert caught.value.code == "MATERIAL_PRICE_MISSING"
    assert caught.value.material_code == "WOOD_CHAIR"


def test_a_zero_material_price_is_a_price_not_a_missing_one() -> None:
    result = compute_price(data(materials=materials(fasteners="0")))
    assert result.line(pricing.LINE_MATERIALS) == D("42.00")


def test_zero_valued_parameters_flag_pricing_as_not_configured() -> None:
    result = compute_price(data())  # overhead, margin and tax are 0
    assert result.pricing_configured is False
    assert result.unconfigured == (pricing.KEY_MARGIN, pricing.KEY_OVERHEAD, pricing.KEY_TAX)
    assert result.snapshot["pricing_configured"] is False


def test_missing_parameters_count_as_zero_and_flag_pricing() -> None:
    result = compute_price(data(parameters={}))
    assert result.pricing_configured is False
    assert result.line(pricing.LINE_MANUFACTURING) == 0
    assert result.line(pricing.LINE_ASSEMBLY) == 0
    assert result.total == D("58.60")  # materials 43.60 + transport 15.00
    assert set(pricing.PRICING_KEYS) <= set(result.unconfigured)
    assert result.snapshot["parameters"][pricing.KEY_FABRICATION]["value"] is None


def test_fully_configured_pricing() -> None:
    result = compute_price(data(parameters=parameters(ovh="1", mar="2", tax="3")))
    assert result.pricing_configured is True
    assert result.unconfigured == ()


def test_missing_transport_price_counts_as_zero_and_is_flagged() -> None:
    result = compute_price(data(transport_price=None, parameters=parameters(ovh="1", mar="1", tax="1")))
    assert result.line(pricing.LINE_TRANSPORT) == 0
    assert result.pricing_configured is False
    assert "transport_price" in result.unconfigured


def test_unknown_operation_duration_is_an_error() -> None:
    operations = [*OPERATIONS, PricedOperation("ASSEMBLY", "F9", None)]
    with pytest.raises(PricingError) as caught:
        compute_price(data(operations=operations))
    assert caught.value.code == "DURATION_UNKNOWN"


def test_snapshot_records_inputs_and_rule_version() -> None:
    result = compute_price(data(parameters=parameters(mar="12.5")))
    snapshot = result.snapshot
    assert snapshot["rule_version"] == pricing.RULE_VERSION
    assert snapshot["currency"] == "USD"
    assert snapshot["rounding"].startswith("HALF_UP")
    assert snapshot["parameters"][pricing.KEY_MARGIN] == {
        "value": "12.5",
        "effective_from": EFFECTIVE.isoformat(),
    }
    assert [m["material_code"] for m in snapshot["materials"]] == ["FASTENERS", "WOOD_CHAIR", "WOOD_TABLE"]
    assert snapshot["materials"][0]["price_effective_from"] == EFFECTIVE.isoformat()
    assert [line["code"] for line in snapshot["lines"]][:5] == [
        "MATERIALS",
        "MANUFACTURING",
        "ASSEMBLY",
        "PACKAGING",
        "TRANSPORT",
    ]
    assert snapshot["labor"]["FABRICATION"] == {"days": "8", "rate_per_day": "20"}


def test_pricing_module_has_no_float() -> None:
    source = Path(pricing.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "float" not in names
    constants = [
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)
    ]
    assert constants == []
