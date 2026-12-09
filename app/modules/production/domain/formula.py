"""Restricted formula language: custom tokenizer and recursive-descent parser.

Grammar (docs/phase1/02-bom-operations-dag.md)::

    expr     := term (('+' | '-') term)*
    term     := factor (('*' | '/') factor)*
    factor   := NUMBER | IDENT | 'p.' IDENT | '(' expr ')' | FUNC '(' expr (',' expr)* ')' | '-' factor
    FUNC     := 'min' | 'max' | 'ceil' | 'floor' | 'round'
    boolean  := expr (('<'|'<='|'>'|'>='|'=='|'!=') expr) | boolean ('and'|'or') boolean
              | 'not' boolean | 'p.' IDENT

Nothing here uses ``eval``, ``exec``, ``compile`` or the ``ast`` module on user text. Input is
turned into tokens by a hand-written scanner and into a small tree of frozen dataclasses by a
recursive-descent parser. Only the node types below exist, so there is no attribute access,
subscript, call of arbitrary names, string, or exponent operator.

Decisions where the document is silent (also listed in the README, "Planning engine"):

* Two entry points. ``parse_quantity`` accepts only the arithmetic grammar. ``parse_condition``
  accepts the boolean grammar (comparisons, ``and``, ``or``, ``not``, parentheses) and must
  produce a boolean.
* A bare ``IDENT`` (without ``p.``) is accepted by the grammar but no constants exist, so it
  always fails with ``UNKNOWN_IDENTIFIER`` at evaluation (and is reported by ``unknown_names``).
* Precedence in condition mode: ``not`` binds tighter than ``and``, which binds tighter than
  ``or``; comparisons bind tighter than ``not``. Comparisons do not chain.
* Boolean parameter values are ``bool``. In arithmetic they count as 1 and 0. ``and``, ``or`` and
  ``not`` accept only booleans (a number there is a ``TYPE_ERROR``). ``and`` and ``or`` short-circuit.
* Numbers are plain decimals (``12``, ``0.01``, ``.5``). No exponent notation, no thousands
  separators.
* ``round(x)`` and ``round(x, n)`` round half up (``n`` is an integer from 0 to 12). ``min`` and
  ``max`` take one or more arguments. ``ceil`` and ``floor`` take exactly one.
* A quantity result below zero is ``NEGATIVE_RESULT``. Intermediate negatives are allowed.
* ENUM options are booleans. Each option of an ENUM parameter is exposed as ``p.<parameter>_<option>`` (true
  for the chosen option, false for the others); the ENUM parameter itself (``p.<parameter>``) is not a
  value. The option text is turned into identifier text by ``option_identifier`` (every character outside
  ``A-Z a-z 0-9 _`` becomes ``_``). See ``enum_flags`` and ``find_flag_collisions``.
* Safety limits: formula length at most 1000 characters, nesting depth at most 50.
* Arithmetic runs in a local ``decimal`` context (28 digits, half-even), so results do not depend
  on global state. An overflow or invalid operation is ``NON_FINITE``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)
from enum import StrEnum

from app.modules.production.domain.errors import FormulaError, FormulaErrorCode

MAX_FORMULA_LENGTH = 1000
MAX_DEPTH = 50
FUNCTIONS = frozenset({"min", "max", "ceil", "floor", "round"})
KEYWORDS = frozenset({"and", "or", "not"})

type Value = Decimal | bool
type Parameters = Mapping[str, Decimal | bool]

_CONTEXT = Context(
    prec=28,
    rounding=ROUND_HALF_EVEN,
    Emin=-999999,
    Emax=999999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_ZERO = Decimal(0)
_ONE = Decimal(1)


# ---------------------------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------------------------


class _Kind(StrEnum):
    NUMBER = "NUMBER"
    IDENT = "IDENT"
    OP = "OP"  # + - * / ( ) , . < <= > >= == !=
    END = "END"


@dataclass(frozen=True)
class _Token:
    kind: _Kind
    text: str
    pos: int


_NUMBER_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TWO_CHAR_OPS = ("<=", ">=", "==", "!=")
_ONE_CHAR_OPS = "+-*/(),.<>"


def _tokenize(source: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch in " \t":
            i += 1
            continue
        if ch in "0123456789" or (ch == "." and i + 1 < n and source[i + 1] in "0123456789"):
            match = _NUMBER_RE.match(source, i)
            assert match is not None
            tokens.append(_Token(_Kind.NUMBER, match.group(), i))
            i = match.end()
            continue
        if ch.isascii() and (ch.isalpha() or ch == "_"):
            match = _IDENT_RE.match(source, i)
            assert match is not None
            tokens.append(_Token(_Kind.IDENT, match.group(), i))
            i = match.end()
            continue
        if source[i : i + 2] in _TWO_CHAR_OPS:
            tokens.append(_Token(_Kind.OP, source[i : i + 2], i))
            i += 2
            continue
        if ch in _ONE_CHAR_OPS:
            tokens.append(_Token(_Kind.OP, ch, i))
            i += 1
            continue
        raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, "unexpected character", i)
    tokens.append(_Token(_Kind.END, "", n))
    return tokens


# ---------------------------------------------------------------------------------------------
# Syntax tree
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Num:
    value: Decimal


@dataclass(frozen=True)
class _Param:
    name: str
    pos: int


@dataclass(frozen=True)
class _Name:
    name: str
    pos: int


@dataclass(frozen=True)
class _Neg:
    operand: _Node


@dataclass(frozen=True)
class _Bin:
    op: str
    left: _Node
    right: _Node
    pos: int


@dataclass(frozen=True)
class _Cmp:
    op: str
    left: _Node
    right: _Node


@dataclass(frozen=True)
class _Logic:
    op: str  # "and" | "or"
    left: _Node
    right: _Node
    pos: int


@dataclass(frozen=True)
class _Not:
    operand: _Node
    pos: int


@dataclass(frozen=True)
class _Call:
    func: str
    args: tuple[_Node, ...]
    pos: int


type _Node = _Num | _Param | _Name | _Neg | _Bin | _Cmp | _Logic | _Not | _Call


# ---------------------------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------------------------


class _Parser:
    def __init__(self, tokens: list[_Token], boolean_mode: bool) -> None:
        self._tokens = tokens
        self._i = 0
        self._boolean_mode = boolean_mode
        self._depth = 0

    def parse(self) -> _Node:
        node = self._or() if self._boolean_mode else self._sum()
        tok = self._peek()
        if tok.kind is not _Kind.END:
            raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, f"unexpected '{tok.text}'", tok.pos)
        return node

    def _peek(self) -> _Token:
        return self._tokens[self._i]

    def _next(self) -> _Token:
        tok = self._tokens[self._i]
        self._i += 1
        return tok

    def _is_op(self, *ops: str) -> bool:
        tok = self._peek()
        return tok.kind is _Kind.OP and tok.text in ops

    def _is_keyword(self, word: str) -> bool:
        tok = self._peek()
        return tok.kind is _Kind.IDENT and tok.text == word

    def _enter(self, tok: _Token) -> None:
        self._depth += 1
        if self._depth > MAX_DEPTH:
            raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, "formula is nested too deeply", tok.pos)

    def _leave(self) -> None:
        self._depth -= 1

    # boolean level ----------------------------------------------------------------------------
    def _or(self) -> _Node:
        self._enter(self._peek())
        node = self._and()
        while self._is_keyword("or"):
            tok = self._next()
            node = _Logic("or", node, self._and(), tok.pos)
        self._leave()
        return node

    def _and(self) -> _Node:
        node = self._not()
        while self._is_keyword("and"):
            tok = self._next()
            node = _Logic("and", node, self._not(), tok.pos)
        return node

    def _not(self) -> _Node:
        if self._is_keyword("not"):
            tok = self._next()
            self._enter(tok)
            operand = self._not()
            self._leave()
            return _Not(operand, tok.pos)
        return self._comparison()

    def _comparison(self) -> _Node:
        left = self._sum()
        if self._is_op("<", "<=", ">", ">=", "==", "!="):
            op = self._next().text
            right = self._sum()
            return _Cmp(op, left, right)
        return left

    # arithmetic level -------------------------------------------------------------------------
    def _sum(self) -> _Node:
        node = self._term()
        while self._is_op("+", "-"):
            tok = self._next()
            node = _Bin(tok.text, node, self._term(), tok.pos)
        return node

    def _term(self) -> _Node:
        node = self._factor()
        while self._is_op("*", "/"):
            tok = self._next()
            node = _Bin(tok.text, node, self._factor(), tok.pos)
        return node

    def _factor(self) -> _Node:
        tok = self._next()
        if tok.kind is _Kind.NUMBER:
            return _Num(Decimal(tok.text))
        if tok.kind is _Kind.OP and tok.text == "-":
            self._enter(tok)
            operand = self._factor()
            self._leave()
            return _Neg(operand)
        if tok.kind is _Kind.OP and tok.text == "(":
            self._enter(tok)
            inner = self._or() if self._boolean_mode else self._sum()
            self._expect(")")
            self._leave()
            return inner
        if tok.kind is _Kind.IDENT:
            return self._identifier(tok)
        raise FormulaError(
            FormulaErrorCode.SYNTAX_ERROR,
            "unexpected end of formula" if tok.kind is _Kind.END else f"unexpected '{tok.text}'",
            tok.pos,
        )

    def _identifier(self, tok: _Token) -> _Node:
        word = tok.text
        if word in KEYWORDS:
            raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, f"unexpected keyword '{word}'", tok.pos)
        if self._is_op("("):
            if word not in FUNCTIONS:
                raise FormulaError(FormulaErrorCode.UNKNOWN_FUNCTION, f"unknown function '{word}'", tok.pos)
            return self._call(tok)
        if word == "p" and self._is_op("."):
            self._next()
            name_tok = self._next()
            if name_tok.kind is not _Kind.IDENT or name_tok.text in KEYWORDS:
                raise FormulaError(
                    FormulaErrorCode.SYNTAX_ERROR, "parameter name expected after 'p.'", name_tok.pos
                )
            return _Param(name_tok.text, tok.pos)
        return _Name(word, tok.pos)

    def _call(self, name_tok: _Token) -> _Node:
        self._expect("(")
        self._enter(name_tok)
        args = [self._sum()]
        while self._is_op(","):
            self._next()
            args.append(self._sum())
        self._expect(")")
        self._leave()
        func = name_tok.text
        count = len(args)
        if (func in ("ceil", "floor") and count != 1) or (func == "round" and count not in (1, 2)):
            raise FormulaError(
                FormulaErrorCode.SYNTAX_ERROR, f"wrong number of arguments for {func}", name_tok.pos
            )
        return _Call(func, tuple(args), name_tok.pos)

    def _expect(self, op: str) -> None:
        tok = self._next()
        if tok.kind is not _Kind.OP or tok.text != op:
            raise FormulaError(
                FormulaErrorCode.SYNTAX_ERROR,
                "unexpected end of formula" if tok.kind is _Kind.END else f"expected '{op}'",
                tok.pos,
            )


# ---------------------------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------------------------


def _num(value: Value) -> Decimal:
    return Decimal(int(value)) if isinstance(value, bool) else value


def _finite(value: Decimal, pos: int | None = None) -> Decimal:
    if not value.is_finite():
        raise FormulaError(FormulaErrorCode.NON_FINITE, "value is not finite", pos)
    return value


def _evaluate(node: _Node, params: Parameters) -> Value:
    match node:
        case _Num(value):
            return value
        case _Param(name, pos):
            if name not in params:
                raise FormulaError(FormulaErrorCode.UNKNOWN_IDENTIFIER, f"unknown parameter 'p.{name}'", pos)
            supplied = params[name]
            return _finite(supplied) if isinstance(supplied, Decimal) else supplied
        case _Name(name, pos):
            raise FormulaError(FormulaErrorCode.UNKNOWN_IDENTIFIER, f"unknown identifier '{name}'", pos)
        case _Neg(operand):
            return _CONTEXT.minus(_num(_evaluate(operand, params)))
        case _Bin(op, left, right, pos):
            return _binary(op, _num(_evaluate(left, params)), _num(_evaluate(right, params)), pos)
        case _Cmp(op, left, right):
            return _compare(op, _num(_evaluate(left, params)), _num(_evaluate(right, params)))
        case _Logic(op, left, right, pos):
            first = _boolean(_evaluate(left, params), pos)
            if op == "and":
                return first and _boolean(_evaluate(right, params), pos)
            return first or _boolean(_evaluate(right, params), pos)
        case _Not(operand, pos):
            return not _boolean(_evaluate(operand, params), pos)
        case _Call(func, args, pos):
            return _call(func, [_num(_evaluate(a, params)) for a in args], pos)


def _boolean(value: Value, pos: int) -> bool:
    if isinstance(value, bool):
        return value
    raise FormulaError(FormulaErrorCode.TYPE_ERROR, "a boolean was expected", pos)


def _binary(op: str, a: Decimal, b: Decimal, pos: int) -> Decimal:
    try:
        match op:
            case "+":
                return _finite(_CONTEXT.add(a, b), pos)
            case "-":
                return _finite(_CONTEXT.subtract(a, b), pos)
            case "*":
                return _finite(_CONTEXT.multiply(a, b), pos)
            case _:
                if b == _ZERO:
                    raise FormulaError(FormulaErrorCode.DIVISION_BY_ZERO, "division by zero", pos)
                return _finite(_CONTEXT.divide(a, b), pos)
    except DecimalException as exc:
        raise FormulaError(FormulaErrorCode.NON_FINITE, "value is not finite", pos) from exc


def _compare(op: str, a: Decimal, b: Decimal) -> bool:
    match op:
        case "<":
            return a < b
        case "<=":
            return a <= b
        case ">":
            return a > b
        case ">=":
            return a >= b
        case "==":
            return a == b
        case _:
            return a != b


def _call(func: str, args: list[Decimal], pos: int) -> Decimal:
    try:
        match func:
            case "min":
                return min(args)
            case "max":
                return max(args)
            case "ceil":
                return args[0].to_integral_value(rounding=ROUND_CEILING, context=_CONTEXT)
            case "floor":
                return args[0].to_integral_value(rounding=ROUND_FLOOR, context=_CONTEXT)
            case _:  # round
                if len(args) == 1:
                    return args[0].to_integral_value(rounding=ROUND_HALF_UP, context=_CONTEXT)
                digits = args[1]
                if digits != digits.to_integral_value() or not _ZERO <= digits <= Decimal(12):
                    raise FormulaError(
                        FormulaErrorCode.TYPE_ERROR, "round digits must be an integer from 0 to 12", pos
                    )
                return _round_half_up(args[0], int(digits))
    except DecimalException as exc:
        raise FormulaError(FormulaErrorCode.NON_FINITE, "value is not finite", pos) from exc


def _round_half_up(value: Decimal, digits: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP, context=_CONTEXT)


# ---------------------------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------------------------


def _collect(node: _Node, params: set[str], names: set[str]) -> None:
    match node:
        case _Param(name, _):
            params.add(name)
        case _Name(name, _):
            names.add(name)
        case _Neg(operand) | _Not(operand, _):
            _collect(operand, params, names)
        case _Bin(_, left, right, _) | _Cmp(_, left, right) | _Logic(_, left, right, _):
            _collect(left, params, names)
            _collect(right, params, names)
        case _Call(_, args, _):
            for arg in args:
                _collect(arg, params, names)
        case _Num():
            pass


@dataclass(frozen=True)
class Formula:
    """A parsed formula. ``is_condition`` tells which entry point produced it."""

    source: str
    is_condition: bool
    root: _Node

    @property
    def parameters(self) -> frozenset[str]:
        """Names used as ``p.<name>``."""
        params: set[str] = set()
        _collect(self.root, params, set())
        return frozenset(params)

    @property
    def unknown_names(self) -> frozenset[str]:
        """Bare identifiers. There are no constants, so each of these fails at evaluation."""
        names: set[str] = set()
        _collect(self.root, set(), names)
        return frozenset(names)

    def evaluate_quantity(self, params: Parameters) -> Decimal:
        """Evaluate a quantity formula. A boolean result counts as 1 or 0."""
        if self.is_condition:
            raise FormulaError(FormulaErrorCode.TYPE_ERROR, "a condition cannot be used as a quantity")
        result = _num(_evaluate(self.root, params))
        _finite(result)
        if result < _ZERO:
            raise FormulaError(FormulaErrorCode.NEGATIVE_RESULT, "the result is negative")
        return result + _ZERO if result != _ZERO else _ZERO  # normalize -0

    def evaluate_condition(self, params: Parameters) -> bool:
        if not self.is_condition:
            raise FormulaError(FormulaErrorCode.TYPE_ERROR, "a quantity cannot be used as a condition")
        result = _evaluate(self.root, params)
        if not isinstance(result, bool):
            raise FormulaError(FormulaErrorCode.TYPE_ERROR, "a condition must produce a boolean")
        return result


def _parse(source: str, boolean_mode: bool) -> Formula:
    if not isinstance(source, str):  # defensive: data from the database is text
        raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, "formula must be text")
    if len(source) > MAX_FORMULA_LENGTH:
        raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, "formula is too long")
    if not source.strip():
        raise FormulaError(FormulaErrorCode.SYNTAX_ERROR, "formula is empty", 0)
    root = _Parser(_tokenize(source), boolean_mode).parse()
    return Formula(source, boolean_mode, root)


def parse_quantity(source: str) -> Formula:
    """Parse an arithmetic (quantity) formula. Raises ``FormulaError``."""
    return _parse(source, boolean_mode=False)


def parse_condition(source: str) -> Formula:
    """Parse a boolean condition. Raises ``FormulaError``."""
    return _parse(source, boolean_mode=True)


def evaluate_quantity(source: str, params: Parameters) -> Decimal:
    return parse_quantity(source).evaluate_quantity(params)


def evaluate_condition(source: str, params: Parameters) -> bool:
    return parse_condition(source).evaluate_condition(params)


def check_formula(
    source: str, *, is_condition: bool, known_parameters: frozenset[str] | None
) -> FormulaError | None:
    """Static check used by rule V8: the formula parses and references only known parameters.

    ``known_parameters=None`` checks the syntax and bare identifiers only."""
    try:
        formula = parse_condition(source) if is_condition else parse_quantity(source)
    except FormulaError as exc:
        return exc
    for name in sorted(formula.unknown_names):
        return FormulaError(FormulaErrorCode.UNKNOWN_IDENTIFIER, f"unknown identifier '{name}'")
    if known_parameters is not None:
        for name in sorted(formula.parameters - known_parameters):
            return FormulaError(FormulaErrorCode.UNKNOWN_IDENTIFIER, f"unknown parameter 'p.{name}'")
    return None


# ---------------------------------------------------------------------------------------------
# ENUM options as booleans
# ---------------------------------------------------------------------------------------------

_NOT_IDENTIFIER_CHARS = re.compile(r"[^A-Za-z0-9_]")


def option_identifier(value: str) -> str:
    """The option value as identifier text: every character outside ``A-Za-z0-9_`` becomes ``_``.

    ``"4"`` stays ``4``, ``"sin-cajon"`` becomes ``sin_cajon``, ``"rojo claro"`` becomes ``rojo_claro``.
    Case is kept. Two different values can give the same text (``"a-b"`` and ``"a_b"``):
    ``find_flag_collisions`` reports it.
    """
    return _NOT_IDENTIFIER_CHARS.sub("_", value)


def enum_flag_name(parameter: str, value: str) -> str:
    """Name (without ``p.``) of the boolean of one ENUM option: ``<parameter>_<option identifier>``.

    The parameter name always comes first, so the result is a valid identifier even when the option starts
    with a digit (``capacidad_4``) and it is never a keyword.
    """
    return f"{parameter}_{option_identifier(value)}"


def enum_flags(parameter: str, options: Iterable[str], selected: str | None) -> dict[str, bool]:
    """One boolean per option of an ENUM parameter: true only for ``selected`` (all false when ``None``)."""
    return {enum_flag_name(parameter, option): option == selected for option in options}


def find_flag_collisions(
    enum_options: Mapping[str, Sequence[str]], other_names: Iterable[str] = ()
) -> dict[str, list[str]]:
    """Names that more than one source would define, each with a text for every source.

    ``enum_options`` maps each ENUM parameter to its option values. ``other_names`` are the names of the
    non-ENUM parameters (numbers and booleans). Collisions come from: two options of the same parameter with
    the same identifier text (``"a-b"`` and ``"a_b"``), an option of ``x`` and an option of ``x_y`` (``x``
    with ``y_z`` and ``x_y`` with ``z``), and an option that equals a plain parameter name. An empty result
    means every name is unique, so no flag can hide another value.
    """
    sources: dict[str, list[str]] = {}
    for name in other_names:
        sources.setdefault(name, []).append(f"parameter '{name}'")
    for parameter, options in enum_options.items():
        for option in options:
            sources.setdefault(enum_flag_name(parameter, option), []).append(
                f"option '{option}' of '{parameter}'"
            )
    return {name: found for name, found in sources.items() if len(found) > 1}
