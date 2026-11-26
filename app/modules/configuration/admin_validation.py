"""Pure validation of ONE parameter definition as an admin writes it (docs/phase1/01-erd-core.md).

The database only has a few CHECK constraints for this (``min <= max``, ``step > 0``, an ENUM needs an options
array, limits only for numbers). This module reports every problem with a field name and a short reason, and
also checks that the default value is valid against the definition's own rules, using the same code that
validates customer configurations.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from app.modules.configuration import domain
from app.modules.configuration.domain import ParameterDefinition

NUMERIC_TYPES = (domain.DATA_NUMBER, domain.DATA_INTEGER)
MAX_OPTIONS = 200


@dataclass(frozen=True)
class SpecIssue:
    field: str
    message: str


def check_definition(definition: ParameterDefinition) -> list[SpecIssue]:
    """Every problem of the definition. The default is checked only when the rest is consistent."""
    issues: list[SpecIssue] = []
    kind = definition.data_type
    if kind not in (*NUMERIC_TYPES, domain.DATA_ENUM, domain.DATA_BOOLEAN):
        return [SpecIssue("data_type", "must be NUMBER, INTEGER, ENUM or BOOLEAN")]
    if kind in NUMERIC_TYPES:
        low, high, step = definition.min_value, definition.max_value, definition.step_value
        if low is not None and high is not None and low > high:
            issues.append(SpecIssue("min_value", "must not be greater than max_value"))
        if step is not None and step <= 0:
            issues.append(SpecIssue("step_value", "must be greater than 0"))
        if kind == domain.DATA_INTEGER:
            for name, value in (("min_value", low), ("max_value", high), ("step_value", step)):
                if value is not None and value != value.to_integral_value():
                    issues.append(SpecIssue(name, "must be a whole number for an INTEGER parameter"))
    else:
        for name, value in (
            ("min_value", definition.min_value),
            ("max_value", definition.max_value),
            ("step_value", definition.step_value),
        ):
            if value is not None:
                issues.append(SpecIssue(name, f"is only allowed for NUMBER and INTEGER, not {kind}"))
    if kind == domain.DATA_ENUM:
        options = definition.options
        if not options:
            issues.append(SpecIssue("options", "an ENUM parameter needs at least one option"))
        elif len(set(options)) != len(options):
            issues.append(SpecIssue("options", "option values must be unique"))
        elif len(options) > MAX_OPTIONS:
            issues.append(SpecIssue("options", f"at most {MAX_OPTIONS} options"))
    elif definition.options is not None:
        issues.append(SpecIssue("options", "is only allowed for ENUM"))
    if issues:
        return issues
    if definition.default_value is None:
        return issues  # a default is optional, whether or not the parameter is required
    # Validate the default exactly like a customer value (type, integer, range, step, option).
    probe = replace(definition, is_required=True)
    result = domain.validate_configuration([probe], {definition.name: definition.default_value})
    for error in result.errors:
        issues.append(SpecIssue("default_value", f"{error.code}: {error.message}"))
    return issues


def normalized_default(definition: ParameterDefinition) -> int | str | bool | None:
    """The default as stored: an int for integral numbers, a canonical decimal string for other numbers."""
    value = definition.default_value
    if value is None or definition.data_type not in NUMERIC_TYPES:
        return value  # type: ignore[no-any-return]
    result = domain.validate_configuration([replace(definition, is_required=True)], {definition.name: value})
    number = result.normalized[definition.name]
    assert isinstance(number, Decimal)
    if number == number.to_integral_value():
        return int(number)
    return domain.canonical_decimal(number)
