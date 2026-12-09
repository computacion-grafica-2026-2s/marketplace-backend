"""ENUM options as booleans in the formula engine: names, evaluation, static check and collisions."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.production.domain.errors import FormulaError, FormulaErrorCode
from app.modules.production.domain.formula import (
    check_formula,
    enum_flag_name,
    enum_flags,
    evaluate_condition,
    evaluate_quantity,
    find_flag_collisions,
    option_identifier,
    parse_condition,
    parse_quantity,
)

D = Decimal

CAPACITIES = ("4", "6", "8")
SHADES = ("ninguna", "abierta", "cerrada")
PEOPLE = "(4 * p.capacidad_4 + 6 * p.capacidad_6 + 8 * p.capacidad_8)"


def params(**chosen: str) -> dict[str, Decimal | bool]:
    """Flags of the exterior table options; ``chosen`` maps a parameter to its selected option."""
    result: dict[str, Decimal | bool] = {}
    result.update(enum_flags("capacidad", CAPACITIES, chosen.get("capacidad", "6")))
    result.update(enum_flags("sombrilla", SHADES, chosen.get("sombrilla", "abierta")))
    return result


# ------------------------------------------------------------------------------------------ names


@pytest.mark.parametrize(
    ("value", "identifier"),
    [
        ("4", "4"),
        ("ninguna", "ninguna"),
        ("sin-cajon", "sin_cajon"),
        ("rojo claro", "rojo_claro"),
        ("a.b", "a_b"),
        ("Roble", "Roble"),  # case is kept
        ("sí", "s_"),  # outside ASCII: the tokenizer only reads ASCII identifiers
        ("a__b", "a__b"),
        ("", ""),
    ],
)
def test_option_identifier(value: str, identifier: str) -> None:
    assert option_identifier(value) == identifier


def test_flag_name_puts_the_parameter_first() -> None:
    assert enum_flag_name("capacidad", "8") == "capacidad_8"
    assert enum_flag_name("tamano", "grande") == "tamano_grande"
    assert enum_flag_name("tipo", "sin-cajon") == "tipo_sin_cajon"


@pytest.mark.parametrize("value", ["4", "sin-cajon", "rojo claro", "x.y", "ñandú", "and", "not", "or", "p"])
def test_every_option_gives_a_name_the_parser_reads_as_one_parameter(value: str) -> None:
    """Even keywords and digits as options: the parameter name in front makes a valid, plain identifier."""
    name = enum_flag_name("color", value)
    assert parse_quantity(f"p.{name}").parameters == frozenset({name})
    assert parse_condition(f"p.{name}").parameters == frozenset({name})
    assert parse_quantity(f"p.{name}").unknown_names == frozenset()


def test_flags_are_true_only_for_the_selected_option() -> None:
    assert enum_flags("sombrilla", SHADES, "abierta") == {
        "sombrilla_ninguna": False,
        "sombrilla_abierta": True,
        "sombrilla_cerrada": False,
    }
    assert not any(enum_flags("sombrilla", SHADES, None).values())  # an ENUM left out: all false
    assert not any(enum_flags("sombrilla", SHADES, "otra").values())


# ------------------------------------------------------------------------------------ evaluation


@pytest.mark.parametrize(("capacity", "people"), [("4", 4), ("6", 6), ("8", 8)])
def test_a_quantity_can_add_up_options(capacity: str, people: int) -> None:
    assert evaluate_quantity(PEOPLE, params(capacidad=capacity)) == D(people)


def test_a_flag_multiplies_like_one_or_zero() -> None:
    formula = "2 + 3 * (1 - p.sombrilla_ninguna)"
    assert evaluate_quantity(formula, params(sombrilla="ninguna")) == D(2)
    assert evaluate_quantity(formula, params(sombrilla="abierta")) == D(5)
    assert evaluate_quantity(formula, params(sombrilla="cerrada")) == D(5)


def test_conditions_read_options() -> None:
    assert evaluate_condition("not p.sombrilla_ninguna", params(sombrilla="abierta")) is True
    assert evaluate_condition("not p.sombrilla_ninguna", params(sombrilla="ninguna")) is False
    either = "p.capacidad_4 or p.capacidad_8"
    assert [evaluate_condition(either, params(capacidad=c)) for c in CAPACITIES] == [True, False, True]
    assert evaluate_condition("p.capacidad_6 and p.sombrilla_abierta", params()) is True
    assert evaluate_condition("p.capacidad_6 == 1", params()) is True  # a flag compares as 1 or 0


def test_an_option_next_to_numbers_and_booleans() -> None:
    values: dict[str, Decimal | bool] = {"width": D(10), "paint": True, **params(capacidad="8")}
    assert evaluate_quantity("p.width * p.capacidad_8 + p.paint", values) == D(11)


def test_an_option_that_is_not_supplied_is_an_unknown_parameter() -> None:
    with pytest.raises(FormulaError) as error:
        evaluate_quantity("p.sombrilla_nada", params())
    assert error.value.code == FormulaErrorCode.UNKNOWN_IDENTIFIER
    assert "p.sombrilla_nada" in error.value.message


def test_the_enum_parameter_itself_is_not_a_value() -> None:
    with pytest.raises(FormulaError) as error:
        evaluate_quantity("p.sombrilla", params())
    assert error.value.code == FormulaErrorCode.UNKNOWN_IDENTIFIER


# ------------------------------------------------------------------------------ static check (V8)


KNOWN = frozenset(
    {"width", *enum_flags("sombrilla", SHADES, None), *enum_flags("capacidad", CAPACITIES, None)}
)


def test_static_check_accepts_the_options_of_known_enums() -> None:
    assert check_formula("p.capacidad_8 * 2 + p.width", is_condition=False, known_parameters=KNOWN) is None
    assert check_formula("not p.sombrilla_ninguna", is_condition=True, known_parameters=KNOWN) is None


@pytest.mark.parametrize(
    "source", ["p.sombrilla_nada", "p.capacidad_5", "p.sombrilla", "p.Sombrilla_abierta"]
)
def test_static_check_refuses_an_option_that_does_not_exist_and_names_it(source: str) -> None:
    error = check_formula(source, is_condition=False, known_parameters=KNOWN)
    assert error is not None
    assert error.code == FormulaErrorCode.UNKNOWN_IDENTIFIER
    assert f"unknown parameter '{source}'" in error.message


# ---------------------------------------------------------------------------------- collisions


def test_no_collisions_in_the_seed_like_domains() -> None:
    options = {"capacidad": CAPACITIES, "sombrilla": SHADES, "acabado": ("madera", "acero")}
    assert find_flag_collisions(options, ["width"]) == {}


def test_two_options_of_one_parameter_with_the_same_text_collide() -> None:
    collisions = find_flag_collisions({"tipo": ("a-b", "a_b", "a b", "c")})
    assert collisions == {
        "tipo_a_b": ["option 'a-b' of 'tipo'", "option 'a_b' of 'tipo'", "option 'a b' of 'tipo'"]
    }


def test_options_of_two_parameters_can_collide() -> None:
    collisions = find_flag_collisions({"x": ("y_z",), "x_y": ("z", "w")})
    assert collisions == {"x_y_z": ["option 'y_z' of 'x'", "option 'z' of 'x_y'"]}


def test_an_option_can_collide_with_a_plain_parameter() -> None:
    collisions = find_flag_collisions({"capacidad": ("4", "6")}, ["capacidad_4", "width"])
    assert collisions == {"capacidad_4": ["parameter 'capacidad_4'", "option '4' of 'capacidad'"]}
