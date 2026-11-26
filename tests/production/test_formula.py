from decimal import Decimal

import pytest

from app.modules.production.domain.errors import FormulaError, FormulaErrorCode
from app.modules.production.domain.formula import (
    MAX_DEPTH,
    MAX_FORMULA_LENGTH,
    check_formula,
    evaluate_condition,
    evaluate_quantity,
    parse_condition,
    parse_quantity,
)

D = Decimal
P: dict[str, Decimal | bool] = {
    "table_width": D(1200),
    "legs": D(4),
    "paint": True,
    "matte": False,
    "ratio": D("0.5"),
}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("4", D(4)),
        ("p.table_width * 0.01", D(12)),
        ("1200 * 0.01", D(12)),
        (".5 + 0.25", D("0.75")),
        ("2 + 3 * 4", D(14)),
        ("(2 + 3) * 4", D(20)),
        ("10 - 4 - 3", D(3)),
        ("100 / 8 / 5", D("2.5")),
        ("-(-3) + 1", D(4)),
        ("--2", D(2)),
        ("p.legs * 4", D(16)),
        ("p.paint + p.paint", D(2)),  # True counts as 1
        ("p.matte * 10", D(0)),  # False counts as 0
        ("ceil(p.table_width / 700)", D(2)),
        ("floor(p.table_width / 700)", D(1)),
        ("round(2.5)", D(3)),  # half up
        ("round(1.005, 2)", D("1.01")),
        ("round(3.14159, 3)", D("3.142")),
        ("min(3, p.legs, 9)", D(3)),
        ("max(3, p.legs, 9)", D(9)),
        ("max(p.table_width - 2000, 0)", D(0)),
        ("p.ratio * 3", D("1.5")),
        ("  1 +\t2 ", D(3)),
        ("0.1 + 0.2", D("0.3")),  # Decimal, not binary float
    ],
)
def test_quantity_evaluation(source: str, expected: Decimal) -> None:
    assert evaluate_quantity(source, P) == expected


def test_quantity_result_is_exact_decimal() -> None:
    assert evaluate_quantity("1 / 3 * 3", P) == D("0.9999999999999999999999999999")
    assert isinstance(evaluate_quantity("1", P), Decimal)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("p.table_width > 1000", True),
        ("p.table_width >= 1200", True),
        ("p.table_width < 1200", False),
        ("p.table_width <= 1200", True),
        ("p.table_width == 1200", True),
        ("p.table_width != 1200", False),
        ("p.paint", True),
        ("p.matte", False),
        ("not p.matte", True),
        ("p.paint and p.matte", False),
        ("p.paint or p.matte", True),
        ("p.paint and not p.matte", True),
        ("not p.paint or p.legs > 3", True),
        ("p.matte or p.paint and p.matte", False),  # and binds tighter than or
        ("(p.matte or p.paint) and p.matte", False),
        ("(p.legs + 1) * 2 > 9", True),
        ("p.legs > 3 and p.table_width > 1000 and p.paint", True),
        ("not (p.legs > 3)", False),
    ],
)
def test_condition_evaluation(source: str, expected: bool) -> None:
    assert evaluate_condition(source, P) is expected


def test_and_or_short_circuit_avoids_division_by_zero() -> None:
    params: dict[str, Decimal | bool] = {"x": D(0)}
    assert evaluate_condition("p.x != 0 and 1 / p.x > 2", params) is False
    assert evaluate_condition("p.x == 0 or 1 / p.x > 2", params) is True


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("p.missing * 2", FormulaErrorCode.UNKNOWN_IDENTIFIER),
        ("width * 2", FormulaErrorCode.UNKNOWN_IDENTIFIER),
        ("p", FormulaErrorCode.UNKNOWN_IDENTIFIER),
        ("1 / 0", FormulaErrorCode.DIVISION_BY_ZERO),
        ("1 / (p.legs - 4)", FormulaErrorCode.DIVISION_BY_ZERO),
        ("0 / 0", FormulaErrorCode.DIVISION_BY_ZERO),
        ("-1", FormulaErrorCode.NEGATIVE_RESULT),
        ("p.legs - 5", FormulaErrorCode.NEGATIVE_RESULT),
        ("1 +", FormulaErrorCode.SYNTAX_ERROR),
        ("(1 + 2", FormulaErrorCode.SYNTAX_ERROR),
        ("1 + 2)", FormulaErrorCode.SYNTAX_ERROR),
        ("", FormulaErrorCode.SYNTAX_ERROR),
        ("   ", FormulaErrorCode.SYNTAX_ERROR),
        ("1 2", FormulaErrorCode.SYNTAX_ERROR),
        ("1e3", FormulaErrorCode.SYNTAX_ERROR),
        ("2 ** 3", FormulaErrorCode.SYNTAX_ERROR),
        ("1 < 2", FormulaErrorCode.SYNTAX_ERROR),  # comparisons are not arithmetic
        ("p.a and p.b", FormulaErrorCode.SYNTAX_ERROR),
        ("p.", FormulaErrorCode.SYNTAX_ERROR),
        ("p.and", FormulaErrorCode.SYNTAX_ERROR),
        ("ceil(1, 2)", FormulaErrorCode.SYNTAX_ERROR),
        ("round(1, 2, 3)", FormulaErrorCode.SYNTAX_ERROR),
        ("max()", FormulaErrorCode.SYNTAX_ERROR),
        ("round(1, 99)", FormulaErrorCode.TYPE_ERROR),
        ("round(1, 0.5)", FormulaErrorCode.TYPE_ERROR),
        ("sqrt(4)", FormulaErrorCode.UNKNOWN_FUNCTION),
    ],
)
def test_quantity_errors(source: str, code: FormulaErrorCode) -> None:
    with pytest.raises(FormulaError) as err:
        evaluate_quantity(source, P)
    assert err.value.formula_code is code
    assert err.value.code == code.value


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("p.legs", FormulaErrorCode.TYPE_ERROR),  # a number is not a boolean
        ("p.legs and p.paint", FormulaErrorCode.TYPE_ERROR),
        ("not p.legs", FormulaErrorCode.TYPE_ERROR),
        ("p.legs < 1 < 2", FormulaErrorCode.SYNTAX_ERROR),  # no chaining
        ("p.legs <", FormulaErrorCode.SYNTAX_ERROR),
        ("p.missing", FormulaErrorCode.UNKNOWN_IDENTIFIER),
        ("= 1", FormulaErrorCode.SYNTAX_ERROR),
        ("p.legs = 4", FormulaErrorCode.SYNTAX_ERROR),
        ("p.legs ! 4", FormulaErrorCode.SYNTAX_ERROR),
    ],
)
def test_condition_errors(source: str, code: FormulaErrorCode) -> None:
    with pytest.raises(FormulaError) as err:
        evaluate_condition(source, P)
    assert err.value.formula_code is code


def test_non_finite_values_are_rejected() -> None:
    with pytest.raises(FormulaError) as err:
        evaluate_quantity("p.x", {"x": D("Infinity")})
    assert err.value.formula_code is FormulaErrorCode.NON_FINITE
    with pytest.raises(FormulaError) as err:
        evaluate_quantity("p.x", {"x": D("NaN")})
    assert err.value.formula_code is FormulaErrorCode.NON_FINITE


def test_overflow_is_non_finite() -> None:
    value = D("9" * 28 + "E+999990")
    with pytest.raises(FormulaError) as err:
        evaluate_quantity("p.x * p.x", {"x": value})
    assert err.value.formula_code is FormulaErrorCode.NON_FINITE


def test_condition_and_quantity_entry_points_are_not_interchangeable() -> None:
    with pytest.raises(FormulaError) as err:
        parse_condition("p.legs > 1").evaluate_quantity(P)
    assert err.value.formula_code is FormulaErrorCode.TYPE_ERROR
    with pytest.raises(FormulaError):
        parse_quantity("p.legs").evaluate_condition(P)


def test_limits() -> None:
    with pytest.raises(FormulaError):
        parse_quantity("1" + " + 1" * MAX_FORMULA_LENGTH)
    deep = "(" * (MAX_DEPTH + 1) + "1" + ")" * (MAX_DEPTH + 1)
    with pytest.raises(FormulaError) as err:
        parse_quantity(deep)
    assert err.value.formula_code is FormulaErrorCode.SYNTAX_ERROR
    assert evaluate_quantity("(" * 10 + "1" + ")" * 10, P) == D(1)
    with pytest.raises(FormulaError):
        parse_quantity("-" * (MAX_DEPTH + 5) + "1")


@pytest.mark.parametrize(
    "source",
    [
        "__import__('os')",
        "__import__('os').system('id')",
        "p.a.__class__",
        "p.table_width.__class__.__mro__",
        "().__class__",
        "[].__class__",
        "[1][0]",
        "{}",
        "'a' + 'b'",
        '"x"',
        "lambda: 1",
        "eval('1')",
        "exec('x=1')",
        "open('/etc/passwd')",
        "getattr(p, 'x')",
        "p['table_width']",
        "p.table_width; 1",
        "1; import os",
        "1 if True else 2",
        "x := 1",
        "@",
        "$HOME",
        "`id`",
        "1 // 2",
        "1 % 2",
        "1 ^ 2",
        "1 & 2",
        "1 | 2",
        "~1",
        "ünï",
        "1\n+ 2",
        "True",
        "None",
        "0x10",
        "1_000",
    ],
)
def test_injection_attempts_are_rejected(source: str) -> None:
    with pytest.raises(FormulaError):
        evaluate_quantity(source, P)
    with pytest.raises(FormulaError):
        evaluate_condition(source, P)


def test_injection_error_codes() -> None:
    with pytest.raises(FormulaError) as err:
        parse_quantity("__import__('os')")
    assert err.value.formula_code is FormulaErrorCode.SYNTAX_ERROR  # the quote is not a token
    with pytest.raises(FormulaError) as err:
        parse_quantity("__import__(1)")
    assert err.value.formula_code is FormulaErrorCode.UNKNOWN_FUNCTION
    with pytest.raises(FormulaError) as err:
        parse_quantity("p.a.__class__")
    assert err.value.formula_code is FormulaErrorCode.SYNTAX_ERROR


def test_parameters_and_check_formula() -> None:
    formula = parse_quantity("p.a * max(p.b, 2) + p.a")
    assert formula.parameters == {"a", "b"}
    assert check_formula("p.a * 2", is_condition=False, known_parameters=frozenset({"a"})) is None
    err = check_formula("p.zz * 2", is_condition=False, known_parameters=frozenset({"a"}))
    assert err is not None and err.formula_code is FormulaErrorCode.UNKNOWN_IDENTIFIER
    assert check_formula("p.zz * 2", is_condition=False, known_parameters=None) is None
    assert check_formula("1 +", is_condition=False, known_parameters=None) is not None
    assert check_formula("width", is_condition=False, known_parameters=None) is not None
    assert check_formula("p.a > 1", is_condition=True, known_parameters=frozenset({"a"})) is None
