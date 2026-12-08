"""Pure configuration domain code: validate and normalize a configuration, map it to CAD parameters.

No database, no HTTP. Every rule comes from the ``ParameterDefinition`` objects built from
``product_parameters`` rows (docs/phase1/01-erd-core.md, "Parameter type system"). Nothing here
knows a product or a parameter by name.

Normalized values (``NormalizedConfiguration``):
* NUMBER and INTEGER: ``Decimal`` (never float). ``"1200"``, ``1200`` and ``1200.0`` give the same value.
* ENUM: ``str`` (the option value). BOOLEAN: ``bool``.

JSON form (``configuration_to_json``): numeric parameters become **canonical decimal strings**
(plain notation, no exponent, no trailing zeros, ``"1200"``, ``"12.5"``, ``"0"``), ENUM stays a
string and BOOLEAN a JSON boolean. Keys are sorted, so the same configuration always serializes to
the same bytes (stable for snapshots and hashes).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

# Defined in products (configuration depends on products, not the other way round). Re-exported here
# because they are part of this module's public vocabulary.
from app.modules.products.constants import DATA_BOOLEAN as DATA_BOOLEAN
from app.modules.products.constants import DATA_ENUM as DATA_ENUM
from app.modules.products.constants import DATA_INTEGER as DATA_INTEGER
from app.modules.products.constants import DATA_NUMBER as DATA_NUMBER
from app.modules.products.constants import canonical_decimal as canonical_decimal

# Error codes (stable, part of the API).
REQUIRED = "REQUIRED"
OUT_OF_RANGE = "OUT_OF_RANGE"
NOT_IN_STEP = "NOT_IN_STEP"
NOT_INTEGER = "NOT_INTEGER"
INVALID_OPTION = "INVALID_OPTION"
WRONG_TYPE = "WRONG_TYPE"
UNKNOWN_PARAMETER = "UNKNOWN_PARAMETER"

# Columns are NUMERIC(18,4): anything at or above 10**14 cannot be a legal value and is rejected
# before any arithmetic (avoids huge exponents such as "1e999999").
_MAX_ABS_NUMBER = Decimal(10) ** 14
_MAX_NUMBER_TEXT_LENGTH = 64

NormalizedValue = Decimal | str | bool
NormalizedConfiguration = dict[str, NormalizedValue]


@dataclass(frozen=True)
class ParameterDefinition:
    """One ``product_parameters`` row, as plain data."""

    name: str
    data_type: str
    display_order: int = 0
    is_required: bool = True
    default_value: Any = None
    min_value: Decimal | None = None
    max_value: Decimal | None = None
    step_value: Decimal | None = None
    unit: str | None = None
    options: tuple[str, ...] | None = None  # allowed ENUM values
    inventor_parameter_name: str | None = None


@dataclass(frozen=True)
class ParameterError:
    parameter: str
    code: str
    message: str


@dataclass(frozen=True)
class ValidationResult:
    normalized: NormalizedConfiguration
    errors: tuple[ParameterError, ...]

    @property
    def valid(self) -> bool:
        return not self.errors


class _Invalid(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _to_decimal(raw: Any) -> Decimal:
    if isinstance(raw, bool):
        raise _Invalid(WRONG_TYPE, "A number is required.")
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        # repr is the shortest text that round-trips: 0.1 gives Decimal("0.1"), not the binary expansion.
        text = repr(raw)
    elif isinstance(raw, Decimal):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > _MAX_NUMBER_TEXT_LENGTH:
            raise _Invalid(WRONG_TYPE, "A number is required.")
    else:
        raise _Invalid(WRONG_TYPE, "A number is required.")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise _Invalid(WRONG_TYPE, "A number is required.") from None
    if not value.is_finite():
        raise _Invalid(WRONG_TYPE, "A finite number is required.")
    return value


def _normalize_number(definition: ParameterDefinition, raw: Any) -> Decimal:
    value = _to_decimal(raw)
    if abs(value) >= _MAX_ABS_NUMBER:
        raise _Invalid(OUT_OF_RANGE, "The value is outside the supported range.")
    if definition.data_type == DATA_INTEGER and value != value.to_integral_value():
        raise _Invalid(NOT_INTEGER, "An integer is required.")
    low, high = definition.min_value, definition.max_value
    if (low is not None and value < low) or (high is not None and value > high):
        raise _Invalid(OUT_OF_RANGE, _range_message(low, high, definition.unit))
    step = definition.step_value
    if step is not None:
        base = low if low is not None else Decimal(0)
        if (value - base) % step != 0:
            raise _Invalid(
                NOT_IN_STEP,
                f"The value must be {canonical_decimal(base)} plus a multiple of {canonical_decimal(step)}.",
            )
    return Decimal(canonical_decimal(value))


def _range_message(low: Decimal | None, high: Decimal | None, unit: str | None) -> str:
    suffix = f" {unit}" if unit else ""
    if low is not None and high is not None:
        return f"The value must be between {canonical_decimal(low)} and {canonical_decimal(high)}{suffix}."
    if low is not None:
        return f"The value must be at least {canonical_decimal(low)}{suffix}."
    return f"The value must be at most {canonical_decimal(high) if high is not None else ''}{suffix}."


def _normalize_value(definition: ParameterDefinition, raw: Any) -> NormalizedValue:
    kind = definition.data_type
    if kind in (DATA_NUMBER, DATA_INTEGER):
        return _normalize_number(definition, raw)
    if kind == DATA_ENUM:
        if not isinstance(raw, str):
            raise _Invalid(WRONG_TYPE, "A text value is required.")
        if definition.options is None or raw not in definition.options:
            raise _Invalid(INVALID_OPTION, "The value is not one of the allowed options.")
        return raw
    if kind == DATA_BOOLEAN:
        if not isinstance(raw, bool):
            raise _Invalid(WRONG_TYPE, "true or false is required.")
        return raw
    raise ValueError(f"Unsupported data_type {kind!r} for parameter {definition.name!r}")


def validate_configuration(
    definitions: Sequence[ParameterDefinition], configuration: Mapping[str, Any]
) -> ValidationResult:
    """Validate ``configuration`` against ``definitions``.

    Reports at most one error per parameter (type, then range, then step) and one
    ``UNKNOWN_PARAMETER`` per extra key. A required parameter that is missing is ``REQUIRED`` even
    when it has a default. An optional one falls back to its default, which is validated like a
    submitted value; without a default it is left out.
    """
    errors: list[ParameterError] = []
    normalized: NormalizedConfiguration = {}
    known = {d.name for d in definitions}
    for key in sorted(configuration):
        if key not in known:
            errors.append(ParameterError(key, UNKNOWN_PARAMETER, "This parameter does not exist."))
    for definition in sorted(definitions, key=lambda d: (d.display_order, d.name)):
        if definition.name in configuration:
            raw = configuration[definition.name]
        elif definition.is_required:
            errors.append(ParameterError(definition.name, REQUIRED, "This parameter is required."))
            continue
        elif definition.default_value is None:
            continue
        else:
            raw = definition.default_value
        try:
            normalized[definition.name] = _normalize_value(definition, raw)
        except _Invalid as exc:
            errors.append(ParameterError(definition.name, exc.code, exc.message))
    return ValidationResult(normalized=normalized if not errors else {}, errors=tuple(errors))


def value_to_json(value: NormalizedValue) -> str | bool:
    if isinstance(value, Decimal):
        return canonical_decimal(value)
    return value


def configuration_to_json(normalized: Mapping[str, NormalizedValue]) -> dict[str, str | bool]:
    """Deterministic JSON-ready form: numbers as canonical decimal strings, keys sorted."""
    return {name: value_to_json(normalized[name]) for name in sorted(normalized)}


def catalog_parameters(normalized: Mapping[str, NormalizedValue]) -> dict[str, str]:
    """The configuration as the 3D catalog manifest spells it: every value a string.

    ENUM values stay as they are, numbers are canonical decimal strings (``"1200"``), booleans are
    ``"true"`` and ``"false"``. Used for the exact lookup by ``(template_id, parameters)``.
    """
    result: dict[str, str] = {}
    for name, value in configuration_to_json(normalized).items():
        result[name] = ("true" if value else "false") if isinstance(value, bool) else value
    return result


def configuration_from_json(
    data: Mapping[str, Any], definitions: Sequence[ParameterDefinition]
) -> NormalizedConfiguration:
    """Inverse of ``configuration_to_json`` (uses the definitions to know which values are numbers)."""
    kinds = {d.name: d.data_type for d in definitions}
    result: NormalizedConfiguration = {}
    for name, value in data.items():
        if kinds.get(name) in (DATA_NUMBER, DATA_INTEGER):
            result[name] = Decimal(str(value))
        else:
            result[name] = value
    return result


# ---------------------------------------------------------------- CAD mapping


class CadMappingError(ValueError):
    """The configuration cannot be turned into a CAD job (missing template info or parameter data)."""


@dataclass(frozen=True)
class TemplateInfo:
    """Product fields that go into the cad-job ``product`` object."""

    code: str
    template_id: str | None
    template_version: str | None


def _json_number(value: Decimal) -> int | float:
    """JSON number for the CAD payload: an int when the value is integral, otherwise a float."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def map_to_cad_parts(
    template: TemplateInfo,
    definitions: Sequence[ParameterDefinition],
    normalized: Mapping[str, NormalizedValue],
) -> dict[str, Any]:
    """The ``product`` and ``parameters`` parts of the cad-job payload (cad-job.schema.json).

    Parameters follow ``display_order`` then ``name``. A definition without an
    ``inventor_parameter_name``, or without a value in ``normalized``, is not sent. NUMBER and
    INTEGER values are JSON numbers (int when integral, else float). Raises ``CadMappingError`` when
    the template id or version is missing, a value has no definition, or nothing would be sent.
    """
    if not template.template_id or not template.template_version:
        raise CadMappingError(f"Product {template.code} has no CAD template id and version.")
    by_name = {d.name: d for d in definitions}
    unknown = sorted(set(normalized) - set(by_name))
    if unknown:
        raise CadMappingError(f"Configuration has values without a parameter definition: {unknown}.")
    parameters: list[dict[str, Any]] = []
    for definition in sorted(definitions, key=lambda d: (d.display_order, d.name)):
        if definition.name not in normalized or not definition.inventor_parameter_name:
            continue
        value = normalized[definition.name]
        item: dict[str, Any] = {
            "name": definition.name,
            "inventor_parameter_name": definition.inventor_parameter_name,
            "value": _json_number(value) if isinstance(value, Decimal) else value,
        }
        if definition.unit:
            item["unit"] = definition.unit
        parameters.append(item)
    if not parameters:
        raise CadMappingError(f"Product {template.code} has no parameter to send to CAD.")
    return {
        "product": {
            "code": template.code,
            "template_id": template.template_id,
            "template_version": template.template_version,
        },
        "parameters": parameters,
    }
