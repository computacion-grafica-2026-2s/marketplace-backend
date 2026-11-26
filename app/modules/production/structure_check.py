"""Validation of stored production data after an admin write, and the parameter-reference scan.

``validate_products`` is called by every admin write in the SAME transaction as the write (after a flush), so
a failure rolls the write back. It reuses the planning domain validators (``validate_product``: V1 to V8,
``expand_product``, ``validate_expanded``) and does not reimplement any rule.

For each affected product and every product that reaches it through components (a change to a component
product also changes the products built from it) the check runs:

1. ``validate_product`` (V1 to V8: self edges, orphan and cross-product edges, component cycles V7, formula
   syntax and unknown parameters V8 for SELLABLE products, operation cycles V2 and the terminal rule V5).
2. For SELLABLE products, a TEST EVALUATION: the product is expanded with a test configuration (the default
   value of each parameter, else its minimum, else 1; false for a boolean without default) and a transport
   duration of 1 day, every material quantity formula is evaluated, and the expanded graph is validated.
   Nothing from the test is stored.

The terminal rule V5 (exactly one TRANSPORTATION terminal after PACKAGING) is enforced for ACTIVE SELLABLE
products only. An inactive SELLABLE product is a draft: it can be built up one operation at a time and is
checked completely when it is activated. COMPONENT products have no terminal rule.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import AppError, ErrorDetail
from app.modules.production.domain.errors import (
    DagValidationError,
    FormulaError,
    IssueCode,
    PlanningDataError,
    ValidationIssue,
)
from app.modules.production.domain.expansion import expand_product, validate_expanded, validate_product
from app.modules.production.domain.formula import parse_condition, parse_quantity
from app.modules.production.models import OperationMaterial, ProductComponent, ProductionOperation
from app.modules.production.repository import ProductionRepository
from app.modules.products.models import Product, ProductParameter

SELLABLE = "SELLABLE"
_TERMINAL_CODES = {IssueCode.NO_TERMINAL, IssueCode.BAD_TERMINAL}
TEST_TRANSPORT_DAYS = Decimal(1)
ERROR_CODE = "INVALID_PRODUCT_STRUCTURE"


class InvalidProductStructureError(AppError):
    """422. One detail per finding: ``field`` is the validator code (CYCLE, ORPHAN_EDGE, ...)."""

    status_code = 422
    code = ERROR_CODE

    def __init__(self, details: list[ErrorDetail]) -> None:
        super().__init__("The change would make the production structure invalid.", details=details)


def products_reaching(session: Session, product_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """The products and every product that contains them through components (any depth, active or not)."""
    result = set(product_ids)
    frontier = set(result)
    while frontier:
        parents = set(
            session.scalars(
                select(ProductComponent.parent_product_id).where(
                    ProductComponent.component_product_id.in_(frontier)
                )
            )
        )
        frontier = parents - result
        result |= frontier
    return result


def evaluation_parameters(rows: Iterable[ProductParameter]) -> dict[str, Decimal | bool]:
    """The parameter values used by the test evaluation (see the module docstring). ENUM values are not
    formula inputs, exactly as in the real calculation."""
    params: dict[str, Decimal | bool] = {}
    for row in rows:
        if row.data_type == "BOOLEAN":
            params[row.name] = row.default_value if isinstance(row.default_value, bool) else False
        elif row.data_type in ("NUMBER", "INTEGER"):
            value: Decimal | None = None
            if row.default_value is not None and not isinstance(row.default_value, bool):
                try:
                    value = Decimal(str(row.default_value))
                except InvalidOperation:
                    value = None
            if value is None:
                value = row.min_value if row.min_value is not None else Decimal(1)
            params[row.name] = value
    return params


def _issue_detail(product_code: str, issue: ValidationIssue) -> ErrorDetail:
    return ErrorDetail(field=issue.code.value, issue=f"{product_code}: {issue.message}")


def check_root(session: Session, product: Product) -> list[ErrorDetail]:
    """Findings for one root product (errors only, warnings are not findings)."""
    repository = ProductionRepository(session)
    catalog = repository.load_catalog(product.id)
    root_id = str(product.id)
    rows = list(session.scalars(select(ProductParameter).where(ProductParameter.product_id == product.id)))
    sellable = product.product_type == SELLABLE
    names = frozenset(row.name for row in rows) if sellable else None
    issues = [i for i in validate_product(catalog, root_id, names) if not i.is_warning]
    if sellable and not product.is_active:
        issues = [i for i in issues if i.code not in _TERMINAL_CODES]
    if issues or not sellable:
        return [_issue_detail(product.code, i) for i in issues]

    params = evaluation_parameters(rows)
    try:
        graph = expand_product(catalog, root_id, params, TEST_TRANSPORT_DAYS)
        for node in graph.nodes:
            for item in node.materials:
                parse_quantity(item.quantity_formula).evaluate_quantity(params)
        if product.is_active:
            findings = [i for i in validate_expanded(graph) if not i.is_warning]
        else:
            findings = [
                i for i in validate_expanded(graph) if not i.is_warning and i.code not in _TERMINAL_CODES
            ]
    except DagValidationError as exc:
        findings = [i for i in exc.issues if not i.is_warning]
    except FormulaError as exc:
        return [
            ErrorDetail(field=IssueCode.BAD_FORMULA.value, issue=f"{product.code}: {exc.code}: {exc.message}")
        ]
    except PlanningDataError as exc:
        return [ErrorDetail(field=exc.code, issue=f"{product.code}: {exc.message}")]
    return [_issue_detail(product.code, i) for i in findings]


def validate_products(session: Session, product_ids: Iterable[uuid.UUID]) -> None:
    """Flush, then validate the products and what is built from them (``InvalidProductStructureError``)."""
    session.flush()
    roots = products_reaching(session, product_ids)
    products = sorted(session.scalars(select(Product).where(Product.id.in_(roots))), key=lambda p: p.code)
    details: list[ErrorDetail] = []
    for product in products:
        details.extend(check_root(session, product))
    if details:
        raise InvalidProductStructureError(details)


# ------------------------------------------------------------------ parameter references
def formula_parameters(source: str, *, is_condition: bool) -> frozenset[str]:
    """The ``p.<name>`` references of a formula, found by the real parser (no regular expression)."""
    try:
        parsed = parse_condition(source) if is_condition else parse_quantity(source)
    except FormulaError:
        return frozenset()
    return frozenset(parsed.parameters)


def parameter_references(session: Session, product_id: uuid.UUID, name: str) -> list[str]:
    """Where an ACTIVE formula or condition reads ``p.<name>`` for a configuration of ``product_id``.

    Formulas that see the parameters of the product are those of its own operations and components and of
    every product reachable through active components (their formulas are evaluated with the root's
    parameters). Returns short human-readable locations, empty when nothing references the name.
    """
    seen: set[uuid.UUID] = set()
    frontier = [product_id]
    found: list[str] = []
    while frontier:
        current = frontier.pop()
        if current in seen:
            continue
        seen.add(current)
        code = session.scalar(select(Product.code).where(Product.id == current)) or str(current)
        for component in session.scalars(
            select(ProductComponent).where(ProductComponent.parent_product_id == current)
        ):
            if not component.is_active:
                continue
            if name in formula_parameters(component.quantity_formula, is_condition=False):
                found.append(f"{code}: quantity formula of component {component.name}")
            if component.component_product_id is not None:
                frontier.append(component.component_product_id)
        for operation in session.scalars(
            select(ProductionOperation).where(ProductionOperation.product_id == current)
        ):
            if not operation.is_active:
                continue
            if operation.condition_expr and name in formula_parameters(
                operation.condition_expr, is_condition=True
            ):
                found.append(f"{code}: condition of operation {operation.name}")
            for material in _operation_materials(session, operation.id):
                if name in formula_parameters(material, is_condition=False):
                    found.append(f"{code}: material formula of operation {operation.name}")
    return sorted(set(found))


def _operation_materials(session: Session, operation_id: uuid.UUID) -> list[str]:
    return list(
        session.scalars(
            select(OperationMaterial.quantity_formula).where(OperationMaterial.operation_id == operation_id)
        )
    )
