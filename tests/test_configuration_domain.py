"""Pure configuration domain: validation, normalization, canonical JSON and the CAD mapping.

No database. The definitions below are built by hand, which also shows that no rule is hardcoded.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from app.modules.configuration import domain
from app.modules.configuration.domain import (
    CadMappingError,
    ParameterDefinition,
    TemplateInfo,
    canonical_decimal,
    configuration_to_json,
    map_to_cad_parts,
    validate_configuration,
)

D = Decimal

WIDTH = ParameterDefinition(
    name="width",
    data_type="NUMBER",
    display_order=10,
    default_value=1200,
    min_value=D("800"),
    max_value=D("2000"),
    step_value=D("10"),
    unit="mm",
    inventor_parameter_name="Table_Width",
)
COUNT = ParameterDefinition(
    name="count",
    data_type="INTEGER",
    display_order=20,
    is_required=False,
    default_value=4,
    min_value=D("4"),
    max_value=D("8"),
    step_value=D("2"),
    inventor_parameter_name="Count",
)
FINISH = ParameterDefinition(
    name="finish",
    data_type="ENUM",
    display_order=30,
    options=("oak", "walnut"),
    inventor_parameter_name="Finish",
)
DRAWER = ParameterDefinition(
    name="drawer",
    data_type="BOOLEAN",
    display_order=40,
    is_required=False,
    inventor_parameter_name="Has_Drawer",
)
NO_INVENTOR = ParameterDefinition(name="note", data_type="ENUM", options=("a",), is_required=False)
DEFINITIONS = [WIDTH, COUNT, FINISH, DRAWER]
VALID: dict[str, Any] = {"width": 1200, "finish": "oak"}


def codes(result: domain.ValidationResult) -> dict[str, str]:
    return {e.parameter: e.code for e in result.errors}


def test_valid_configuration_applies_defaults_and_omits_optional_without_default() -> None:
    result = validate_configuration(DEFINITIONS, VALID)
    assert result.valid
    assert result.normalized == {"width": D("1200"), "count": D("4"), "finish": "oak"}
    assert "drawer" not in result.normalized  # optional, no default: left out


def test_missing_required_parameter() -> None:
    result = validate_configuration(DEFINITIONS, {"width": 1200})
    assert codes(result) == {"finish": "REQUIRED"}
    assert not result.valid
    assert result.normalized == {}


def test_required_parameter_with_default_is_still_required_when_missing() -> None:
    result = validate_configuration(DEFINITIONS, {"finish": "oak"})  # width has a default but is required
    assert codes(result) == {"width": "REQUIRED"}


def test_unknown_keys_rejected() -> None:
    result = validate_configuration(DEFINITIONS, {**VALID, "color": "red", "Width": 1})
    assert codes(result) == {"Width": "UNKNOWN_PARAMETER", "color": "UNKNOWN_PARAMETER"}


@pytest.mark.parametrize("raw", ["1200", 1200, 1200.0, " 1200 ", "1200.00", "1.2e3", D("1200.000")])
def test_decimal_inputs_normalize_to_the_same_value(raw: Any) -> None:
    result = validate_configuration(DEFINITIONS, {**VALID, "width": raw})
    assert result.valid, result.errors
    assert result.normalized["width"] == D("1200")
    assert configuration_to_json(result.normalized)["width"] == "1200"


def test_float_is_not_used_with_binary_noise() -> None:
    definition = ParameterDefinition(name="x", data_type="NUMBER", min_value=D("0"), step_value=D("0.1"))
    result = validate_configuration([definition], {"x": 0.3})
    assert result.valid, result.errors  # 0.3 is Decimal("0.3"), a multiple of 0.1
    assert result.normalized["x"] == D("0.3")


@pytest.mark.parametrize("raw", [799, "799.99", -5, 2001, "1e3000", 10**15])
def test_out_of_range(raw: Any) -> None:
    assert codes(validate_configuration(DEFINITIONS, {**VALID, "width": raw})) == {"width": "OUT_OF_RANGE"}


@pytest.mark.parametrize("raw", [800, 2000, "800", "2000.0"])
def test_range_limits_are_inclusive(raw: Any) -> None:
    assert validate_configuration(DEFINITIONS, {**VALID, "width": raw}).valid


@pytest.mark.parametrize("raw", [805, "1200.5", 1201])
def test_not_in_step(raw: Any) -> None:
    assert codes(validate_configuration(DEFINITIONS, {**VALID, "width": raw})) == {"width": "NOT_IN_STEP"}


def test_step_counts_from_the_minimum() -> None:
    definition = ParameterDefinition(
        name="x", data_type="NUMBER", min_value=D("5"), max_value=D("50"), step_value=D("10")
    )
    assert validate_configuration([definition], {"x": 15}).valid
    assert codes(validate_configuration([definition], {"x": 10})) == {"x": "NOT_IN_STEP"}


def test_number_without_limits_or_step() -> None:
    definition = ParameterDefinition(name="x", data_type="NUMBER")
    assert validate_configuration([definition], {"x": "-3.25"}).normalized == {"x": D("-3.25")}


@pytest.mark.parametrize("raw", ["5.5", 5.5, "1.0001"])
def test_not_integer(raw: Any) -> None:
    definition = ParameterDefinition(name="n", data_type="INTEGER", min_value=D("1"), max_value=D("10"))
    assert codes(validate_configuration([definition], {"n": raw})) == {"n": "NOT_INTEGER"}
    assert validate_configuration([definition], {"n": 5}).valid


def test_integer_accepts_whole_valued_decimal_text() -> None:
    result = validate_configuration(DEFINITIONS, {**VALID, "count": "6.0"})
    assert result.normalized["count"] == D("6")


def test_invalid_option() -> None:
    assert codes(validate_configuration(DEFINITIONS, {**VALID, "finish": "pine"})) == {
        "finish": "INVALID_OPTION"
    }
    assert codes(validate_configuration(DEFINITIONS, {**VALID, "finish": "OAK"})) == {
        "finish": "INVALID_OPTION"
    }


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("width", True),
        ("width", "wide"),
        ("width", None),
        ("width", [1200]),
        ("width", "NaN"),
        ("width", "Infinity"),
        ("width", ""),
        ("count", False),
        ("finish", 5),
        ("finish", True),
        ("drawer", "true"),
        ("drawer", 1),
        ("drawer", None),
    ],
)
def test_wrong_type(name: str, raw: Any) -> None:
    result = validate_configuration(DEFINITIONS, {**VALID, name: raw})
    assert codes(result) == {name: "WRONG_TYPE"}


def test_boolean_values() -> None:
    result = validate_configuration(DEFINITIONS, {**VALID, "drawer": True})
    assert result.normalized["drawer"] is True
    assert configuration_to_json(result.normalized)["drawer"] is True


def test_one_error_per_parameter_and_all_parameters_reported() -> None:
    result = validate_configuration(DEFINITIONS, {"width": 805.5, "finish": "pine", "count": 3, "extra": 1})
    assert codes(result) == {
        "width": "NOT_IN_STEP",
        "finish": "INVALID_OPTION",
        "count": "OUT_OF_RANGE",
        "extra": "UNKNOWN_PARAMETER",
    }
    assert len(result.errors) == 4


def test_rules_come_only_from_definitions() -> None:
    narrow = ParameterDefinition(name="width", data_type="NUMBER", min_value=D("1"), max_value=D("2"))
    assert validate_configuration([narrow], {"width": 1200}).errors[0].code == "OUT_OF_RANGE"
    assert validate_configuration([WIDTH], {"width": 1200}).valid


def test_unsupported_data_type_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="Unsupported data_type"):
        validate_configuration([ParameterDefinition(name="x", data_type="DATE")], {"x": 1})


# ---------------------------------------------------------------- canonical JSON


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (D("1200"), "1200"),
        (D("1.2E+3"), "1200"),
        (D("1200.000"), "1200"),
        (D("12.50"), "12.5"),
        (D("0.0"), "0"),
        (D("-0"), "0"),
        (D("-3.250"), "-3.25"),
        (D("0.0001"), "0.0001"),
    ],
)
def test_canonical_decimal(value: Decimal, text: str) -> None:
    assert canonical_decimal(value) == text


def test_json_form_is_deterministic_and_sorted() -> None:
    a = validate_configuration(DEFINITIONS, {"finish": "oak", "width": "1200.0", "drawer": False})
    b = validate_configuration(DEFINITIONS, {"width": 1200, "drawer": False, "finish": "oak"})
    dump_a = json.dumps(configuration_to_json(a.normalized))
    assert dump_a == json.dumps(configuration_to_json(b.normalized))
    assert dump_a == '{"count": "4", "drawer": false, "finish": "oak", "width": "1200"}'


def test_json_round_trip() -> None:
    result = validate_configuration(DEFINITIONS, {**VALID, "drawer": True})
    data = configuration_to_json(result.normalized)
    assert domain.configuration_from_json(data, DEFINITIONS) == result.normalized


# ---------------------------------------------------------------- CAD mapping

SCHEMA_PATH = Path(__file__).parent / "contract" / "cad-job.schema.json"
TEMPLATE = TemplateInfo(code="INTERIOR_STUDY", template_id="interior-study", template_version="PLACEHOLDER-1")


def cad_job(parts: dict[str, Any]) -> dict[str, Any]:
    """A full cad-job payload around the mapped ``product`` and ``parameters``."""
    return {
        "contract_version": "1.0",
        "job_id": "7c1a1f0e-7c0b-4d7e-9a53-1d2a3b4c5d6e",
        "quotation_id": "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d",
        "idempotency_key": "cad:test:1",
        "product": parts["product"],
        "parameters": parts["parameters"],
        "output": {"format": "PDF"},
    }


def schema_errors(payload: dict[str, Any]) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    return [e.message for e in validator.iter_errors(payload)]


def test_cad_mapping_validates_against_the_contract_schema() -> None:
    normalized = validate_configuration(DEFINITIONS, {**VALID, "drawer": True}).normalized
    parts = map_to_cad_parts(TEMPLATE, DEFINITIONS, normalized)
    assert schema_errors(cad_job(parts)) == []
    json.dumps(parts)  # JSON-serializable: no Decimal left
    assert parts["product"] == {
        "code": "INTERIOR_STUDY",
        "template_id": "interior-study",
        "template_version": "PLACEHOLDER-1",
    }
    assert parts["parameters"] == [
        {"name": "width", "inventor_parameter_name": "Table_Width", "value": 1200, "unit": "mm"},
        {"name": "count", "inventor_parameter_name": "Count", "value": 4},
        {"name": "finish", "inventor_parameter_name": "Finish", "value": "oak"},
        {"name": "drawer", "inventor_parameter_name": "Has_Drawer", "value": True},
    ]


def test_cad_mapping_uses_json_numbers_for_numeric_values() -> None:
    definition = ParameterDefinition(name="x", data_type="NUMBER", inventor_parameter_name="X", unit="mm")
    parts = map_to_cad_parts(TEMPLATE, [definition], {"x": D("12.5")})
    value = parts["parameters"][0]["value"]
    assert value == 12.5
    assert isinstance(value, float)
    assert schema_errors(cad_job(parts)) == []
    whole = map_to_cad_parts(TEMPLATE, [definition], {"x": D("12")})["parameters"][0]["value"]
    assert isinstance(whole, int)
    assert not isinstance(whole, bool)


def test_cad_mapping_skips_parameters_without_inventor_name_or_value() -> None:
    definitions = [WIDTH, NO_INVENTOR, DRAWER]
    parts = map_to_cad_parts(TEMPLATE, definitions, {"width": D("1000"), "note": "a"})
    assert [p["name"] for p in parts["parameters"]] == ["width"]  # note: no inventor name; drawer: no value


def test_cad_mapping_orders_by_display_order() -> None:
    normalized = validate_configuration(DEFINITIONS, VALID).normalized
    parts = map_to_cad_parts(TEMPLATE, list(reversed(DEFINITIONS)), normalized)
    assert [p["name"] for p in parts["parameters"]] == ["width", "count", "finish"]


@pytest.mark.parametrize(
    "template",
    [
        TemplateInfo("P", None, "v1"),
        TemplateInfo("P", "t", None),
        TemplateInfo("P", "", "v1"),
    ],
)
def test_cad_mapping_requires_template_info(template: TemplateInfo) -> None:
    with pytest.raises(CadMappingError, match="template"):
        map_to_cad_parts(template, DEFINITIONS, {"width": D("1000")})


def test_cad_mapping_rejects_values_without_definition_and_empty_output() -> None:
    with pytest.raises(CadMappingError, match="without a parameter definition"):
        map_to_cad_parts(TEMPLATE, DEFINITIONS, {"ghost": D("1")})
    with pytest.raises(CadMappingError, match="no parameter to send"):
        map_to_cad_parts(TEMPLATE, DEFINITIONS, {})


def test_schema_check_detects_a_bad_payload() -> None:
    """Guards the guard: the schema validation in these tests fails for an invalid payload."""
    parts = map_to_cad_parts(TEMPLATE, DEFINITIONS, {"width": D("1000")})
    bad = cad_job(parts)
    bad["parameters"][0]["value"] = None
    assert schema_errors(bad)
    bad = cad_job({**parts, "product": {**parts["product"], "template_id": "Bad Template"}})
    assert schema_errors(bad)
